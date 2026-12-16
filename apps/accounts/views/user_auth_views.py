import random
import string
import time
import logging
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.db import IntegrityError, transaction
from rest_framework.views import APIView
from apps.accounts.models import (
    User, UserProfile
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.tokens import RefreshToken, TokenError
from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken, BlacklistedToken,
)
from apps.accounts.serializers.user_serializers import UserSerializer
from apps.accounts.services.age_service import (
    AgeGateError,
    parse_birthdate,
    resolve_country,
    validate_signup_age,
)
from apps.accounts.constants import normalize_country
from apps.accounts.services.login_service import on_successful_login
from apps.guardians.services.consent_service import ensure_pending_for_minor
from apps.organization.services.organization_member_service import (
    OrganizationMemberService,
)
from apps.legal.constants import REQUIRED_DOCUMENTS
from apps.legal.services.acceptance_service import record_acceptance
from apps.usernames.services.username_service import UsernameService
from utils.response import response_data
from utils.validations import is_valid_email, is_valid_password
from utils.otp_validation import (
    OTP_UNAVAILABLE_MESSAGE,
    OTPStorageError,
    generate_otp,
    verify_otp,
)
from utils.transactional_emails import (
    send_signup_otp_email,
    send_login_otp_email,
    send_password_reset_otp_email,
    send_welcome_email,
    send_password_changed_email,
)
from apps.accounts.throttles import (
    SignupThrottle, SignupEmailThrottle, LoginThrottle, LoginEmailThrottle,
    OTPThrottle, OTPEmailThrottle, ResendOTPThrottle, ForgotPasswordThrottle,
    ChangePasswordThrottle, TokenRefreshThrottle, TokenRefreshAnonThrottle,
)
from utils.cache import cache_get, cache_set
from utils.cache_keys import CacheKeys
from utils.cookies import (
    delete_refresh_key_cookie, set_refresh_key_cookie, unverified_refresh_jti,
)
from utils.request_meta import client_ip, client_user_agent
from apps.guardians.permissions import HasGuardianConsentIfMinor
from apps.legal.permissions import HasAcceptedCurrentTerms

logger = logging.getLogger(__name__)


def _send_email_safely(send, **kwargs):
    """Fire-and-forget wrapper around the transactional email senders.

    They already swallow their own failures, so this is the second line rather
    than the first. It matters because every call site below sits AFTER the
    state change it announces — a verified account, a changed password, other
    sessions already blacklisted — so an exception escaping here would answer
    500 for something that in fact succeeded, and the client would tell the
    user to try again.
    """
    try:
        send(**kwargs)
    except Exception as exc:
        logger.warning(f"Email send failed after a completed action: {exc}")

GRACE_TTL_SECONDS = 60
GRACE_CACHE_KEY = "auth:refresh-grace:{jti}"


# Views here 
class UserSignupAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [SignupThrottle, SignupEmailThrottle]

    def post(self, request):
        email = request.data.get("email")
        password = request.data.get("password")
        name = request.data.get("name")
        role = request.data.get("role")
        accepted_terms = request.data.get("accepted_terms")
        birthdate_input = request.data.get("birthdate")
        country_input = request.data.get("country_code")
        # Not a signup field today — the email form has no phone box — but read
        # anyway so that the day one is added, the dialling-code cross-check in
        # resolve_country starts working without anybody having to remember it.
        phone_input = request.data.get("phone")

        if not email or not password:
            return response_data(False, "Email and password are required", status_code=400)

        if not is_valid_email(email):
            return response_data(False, "Invalid email", status_code=400)

        if not is_valid_password(password):
            return response_data(False, "Password must be at least 6 characters", status_code=400)

        if role not in User.Role.values:
            return response_data(False, "Invalid role", status_code=400)

        # CONSENT IS A PRECONDITION OF THE ACCOUNT, not a step after it. The
        # user is anonymous until they verify the OTP, so there is no window in
        # which the client could call legal/accept for them — if this were
        # optional here, an account could exist with nothing on file at all.
        # Strictly True: a missing key, "", "false" and 0 are all not-consent.
        if accepted_terms is not True:
            return response_data(
                False,
                "You must accept the terms and privacy policy",
                status_code=400
            )

        # AGE AND JURISDICTION, on the same footing as consent above and for
        # the same reason: they are preconditions of the account, not a step
        # after it. The user is anonymous until they verify the OTP, so there
        # is no window in which the client could supply them later — if these
        # were optional here, an account could exist whose age nobody ever
        # asked for, and the only correct reading of an unknown age is "child"
        # (accounts/constants.is_minor), which would be applied to adults
        # forever.
        #
        # Presence is checked before validity so a missing field is never
        # answered with the neutral under-age message, which would be a lie.
        if not birthdate_input:
            return response_data(
                False, "Date of birth is required", status_code=400
            )

        if not normalize_country(country_input):
            return response_data(
                False, "A valid country is required", status_code=400
            )

        try:
            birthdate = parse_birthdate(birthdate_input)

            # The country the account is HELD TO, which is not necessarily the
            # one the dropdown said — see age_service.resolve_country. Resolved
            # before validating so that if the floor ever becomes per-country,
            # it is the resolved country the floor is read from.
            country_code = resolve_country(country_input, phone_input)

            validate_signup_age(birthdate, country_code)
        except AgeGateError as age_error:
            # Deliberately outside the transaction block below, so a refusal
            # answers 400 with its own message instead of being swallowed by
            # that block's `except Exception` and returned as a 500 "Server
            # error". Nothing has been written at this point.
            return response_data(
                False,
                age_error.detail[0] if age_error.detail else "",
                {"code": age_error.error_code},
                status_code=400,
            )

        if not name:
            name = email.split("@")[0]

        try:
            with transaction.atomic():
                # Created WITHOUT a handle, then claimed: the handle only
                # exists once UsernameRegistry says it does, and the registry
                # needs the user row to point at. Same transaction, so a
                # failure leaves neither behind.
                user = User.objects.create_user(
                    email=email,
                    password=password,
                    role=role,
                    # The RESOLVED jurisdiction, not the raw declaration.
                    # Stored on the user, not the profile: this is the legal
                    # country, and UserProfile.country_code is the derived
                    # location one (see the field comment on the model).
                    country_code=country_code,
                    is_active=False
                )

                UsernameService.generate_and_claim(name, user=user)

                # Same transaction as the user row, so the two halves of
                # `User.is_minor` — country here, birthdate there — can never
                # be written apart. A rollback leaves neither.
                UserProfile.objects.create(
                    user=user, name=name, birthdate=birthdate
                )

                # Same transaction as the user row, so the two can never
                # disagree: no account exists without its acceptance on file,
                # and no acceptance exists for an account that was rolled back.
                # Version comes from the registry, never from the client.
                record_acceptance(
                    user=user,
                    documents=list(REQUIRED_DOCUMENTS),
                    ip_address=client_ip(request),
                    user_agent=client_user_agent(request),
                )

                otp = generate_otp(email)

                send_signup_otp_email(name=name, email=email, otp=otp)

                logger.info(f"User signup initiated: {email}")

                return response_data(
                    True,
                    "OTP sent to email",
                    {
                        "email": email,
                        "verification_required": True
                    }
                )

        except OTPStorageError:
            # Raised INSIDE the atomic block, so the half-created account rolls
            # back with it — which is what we want: an account whose code was
            # never stored can never verify, and leaving the row behind would
            # answer "User already exists" to every retry.
            # Already logged at ERROR by generate_otp.
            return response_data(
                False, OTP_UNAVAILABLE_MESSAGE, status_code=503
            )

        except IntegrityError:
            logger.warning(f"Duplicate signup attempt: {email}")
            return response_data(False, "User already exists", status_code=400)

        except Exception as e:
            logger.error(f"Signup error: {str(e)}")
            return response_data(False, "Server error", status_code=500)
        

class VerifySignupOTPAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [OTPThrottle, OTPEmailThrottle]

    def post(self, request):
        email = request.data.get("email")
        otp_input = request.data.get("otp")

        if not email or not otp_input:
            return response_data(False, "Email and OTP required", status_code=400)

        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return response_data(False, "User not found", status_code=404)

        if not verify_otp(email, otp_input):
            logger.warning(f"Invalid OTP for {email}")
            return response_data(False, "Invalid or expired OTP", status_code=400)

        user.is_email_verified = True
        user.is_active = True
        user.save()

        # THE MINOR LOCK, at the moment the account becomes real.
        #
        # Sited here and not in the signup POST above for one reason: this is
        # where a session is handed over. Before this the row exists but nobody
        # can act as it, and after it the client needs to know — on this
        # response — whether to open the app or the parent screen. Adults get
        # False and nothing is written.
        guardian_required = ensure_pending_for_minor(user)

        # The address is proved, so invites sent to it before there was an
        # account can find their person. Never raises.
        OrganizationMemberService.claim_email_invites(user)

        # The one moment an account becomes real. Fire-and-forget: the sender
        # swallows its own failures, so a welcome mail that never leaves must
        # not cost the user the session they just earned.
        _send_email_safely(
            send_welcome_email, name=user.profile_name, email=user.email
        )

        refresh = RefreshToken.for_user(user)

        # A successful OTP verification IS a login — it is the first one a new
        # account gets. Stamps last_login and tops up the profile city's
        # coordinates; never raises.
        on_successful_login(user)

        logger.info(f"User verified: {email}")

        response = response_data(
            True,
            "verification successful",
            {
                "access": str(refresh.access_token),
                "user": UserSerializer(user).data,
                # True means the client opens the parent screen instead of the
                # app. Its own key rather than something read off the user
                # payload: "is this account a minor" and "does it still need a
                # guardian" are different questions, and an approved minor
                # answers True to the first and False to this.
                "guardian_required": guardian_required,
            }
        )
        # Set refresh token in cookie
        set_refresh_key_cookie(response, refresh_token=refresh)
        return response 


RESEND_OTP_COOLDOWN_SECONDS = 30

# The one answer POST /user/resend/otp gives to every address it is handed —
# no account, an account already verified, or a code genuinely on its way. A
# module constant because the test asserts the three cases are indistinguishable
# and would otherwise be asserting against three copies of a sentence.
RESEND_OTP_GENERIC_MESSAGE = "If the account exists, a new OTP was sent"


class ResendSignupOTPAPIView(APIView):
    """
    Send the signup verification code again.

    THE RESPONSE NEVER SAYS WHETHER THE ADDRESS HAS AN ACCOUNT. Unknown,
    already verified and code-on-its-way all answer the same 200 with
    RESEND_OTP_GENERIC_MESSAGE. This endpoint takes an address and no proof of
    anything, so any difference between those answers — the message, the status,
    the timing of a cooldown — is an oracle for whether someone has signed up
    with a given email, which is exactly what the signup flow itself is careful
    not to leak.

    The code goes out under the SAME no-purpose key the signup flow uses
    (generate_otp with no purpose — CacheKeys.email_otp), so a resent code is
    spendable at /user/verify/otp like any other and the newest one issued wins.

    Two independent limits, because they stop different things: the throttle is
    per CALLER (ResendOTPThrottle, 3/min) and the 30s cooldown below is per
    ADDRESS. Neither would do the other's job.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ResendOTPThrottle]

    def post(self, request):
        email = request.data.get("email")

        if not email:
            return response_data(False, "Email is required", status_code=400)

        if not is_valid_email(email):
            return response_data(False, "Invalid email", status_code=400)

        # Lowercased for the cache key only. The lookup below stays exact, to
        # match every other view here; a case variant therefore shares one
        # cooldown but finds no user, which is the safe direction — the key
        # covers more addresses than it needs to, never fewer.
        cooldown_key = CacheKeys.otp_resend_cooldown(email.strip().lower())

        lifts_at = cache_get(cooldown_key)
        if lifts_at:
            remaining = max(1, int(lifts_at - time.time()))
            return response_data(
                False,
                "Please wait before requesting another OTP",
                {"code": "rate_limited", "retry_after": remaining},
                status_code=429,
            )

        # Set BEFORE the branch that decides whether anything is sent, and set
        # on every accepted request. A cooldown written only on the real sends
        # would give back in one extra call everything the generic message
        # above withholds: 200 then 200 means no account here, 200 then 429
        # means there is one.
        cache_set(
            cooldown_key,
            time.time() + RESEND_OTP_COOLDOWN_SECONDS,
            timeout=RESEND_OTP_COOLDOWN_SECONDS,
        )

        user = User.objects.filter(email=email).first()

        # Only an account that has not finished signing up gets a new code.
        # Both columns are checked, not either: they are written together when
        # the OTP is verified, and a resend for an account that is already in
        # is at best pointless and at worst a way to mail somebody a code they
        # did not ask for.
        if (
            user is not None
            and not user.is_email_verified
            and not user.is_active
        ):
            try:
                otp = generate_otp(email)
            except OTPStorageError:
                # Says nothing about the address, exactly like the success
                # path: only that the code could not be sent right now.
                return response_data(
                    False, OTP_UNAVAILABLE_MESSAGE, status_code=503
                )

            # Fire-and-forget for the usual reason (see _send_email_safely):
            # the cooldown above is already written, so an exception escaping
            # here would answer 500 for a caller who must not be told anything
            # about this address either way.
            _send_email_safely(
                send_signup_otp_email,
                name=user.profile_name,
                email=email,
                otp=otp,
            )

            logger.info(f"Signup OTP resent: {email}")

        return response_data(
            True,
            RESEND_OTP_GENERIC_MESSAGE,
            {"email": email},
        )


class UserLoginAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [LoginThrottle, LoginEmailThrottle]

    def post(self, request):
        email = request.data.get("email")
        password = request.data.get("password")

        if not email or not password:
            return response_data(
                success=False,
                message="Email and password are required",
                status_code=400
            )

        # Authenticate user
        user = authenticate(request, email=email, password=password)
        if user is None:
            # authenticate() returns None for a DEACTIVATED user exactly as it
            # does for a wrong password (ModelBackend.user_can_authenticate),
            # so somebody who deleted their account would be told their own
            # password is wrong. Say what actually happened instead.
            #
            # Gated on the password matching, deliberately. Answering on the
            # email alone would turn this endpoint into an account-existence
            # oracle for anyone typing addresses at it; requiring the correct
            # password means only the owner ever sees the difference.
            deactivated = User.objects.filter(
                email=email, is_active=False
            ).first()

            if deactivated is not None and deactivated.check_password(password):
                return response_data(
                    success=False,
                    message="This account has been deactivated",
                    data={"code": "account_deactivated"},
                    status_code=403
                )

            return response_data(
                success=False,
                message="Invalid email or password",
                status_code=401
            )
        
        if not user.is_email_verified:
            # Generate OTP
            try:
                otp = generate_otp(email)
            except OTPStorageError:
                # The password was correct, so this is not an auth failure and
                # must not read as one — 503, not 401.
                return response_data(
                    False, OTP_UNAVAILABLE_MESSAGE, status_code=503
                )

            # Send email
            send_login_otp_email(
                name=user.profile_name, email=email, otp=otp
            )

            return response_data(
                success=True,
                message="Login success please verify the email",
                data={
                    "email": user.email,
                    "verification_required" : True
                },
                status_code=200
            )
            
        # Generate JWT tokens
        refresh = RefreshToken.for_user(user)
        access_token = str(refresh.access_token)

        # RefreshToken.for_user does not write last_login and these views never
        # call django.contrib.auth.login, so nothing else would.
        on_successful_login(user)

        # Prepare response data
        user_data = UserSerializer(user).data
                
        response = response_data(
            success=True,
            message="Login successful",
            data={
                "access": access_token,
                "user": user_data
            },
            status_code=200
        )

        # Set refresh token in cookie
        set_refresh_key_cookie(response, refresh_token=refresh)

        return response
        
        
class ForgotPasswordAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ForgotPasswordThrottle]

    def post(self, request):
        email = request.data.get("email")

        if not email:
            return response_data(
                success=False,
                message="Email is required",
                status_code=400
            )

        try:
            user = User.objects.get(email=email)
        except Exception as e:
            return response_data(
                success=False,
                message="No user found with this email, please register",
                status_code=404
            )

        # Generate OTP
        try:
            otp = generate_otp(email)
        except OTPStorageError:
            return response_data(
                success=False,
                message=OTP_UNAVAILABLE_MESSAGE,
                status_code=503,
            )

        # Send OTP via email
        send_password_reset_otp_email(
            name=user.profile_name, email=email, otp=otp
        )
        
        return response_data(
            success=True,
            message="OTP has been sent to your email.",
            data={"email": email},
            status_code=200
        )


class ResetPasswordAPIView(APIView):
    permission_classes = [AllowAny]
    # The same limits as VerifySignupOTPAPIView, because this spends the same
    # emailed code. Without them the only limit on guessing it here would be
    # the shared 'anon' budget, which is sized for a crowd on one IP.
    throttle_classes = [OTPThrottle, OTPEmailThrottle]

    def post(self, request):
        email = request.data.get("email")
        otp_input = request.data.get("otp")
        new_password = request.data.get("new_password")

        if not email or not otp_input or not new_password:
            return response_data(
                success=False,
                message="Email, OTP, and new password are required",
                status_code=400
            )

        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return response_data(
                success=False,
                message="No user found with this email",
                status_code=404
            )

        # Verify OTP
        if not verify_otp(email, otp_input):
            return response_data(
                success=False,
                message="Invalid or expired OTP",
                status_code=400
            )
            
        if not is_valid_password(new_password):
            return response_data(
                success=False,
                message="Invalid password, should be at least 6 characters",
                status_code=400
            )

        # Update password
        user.password = make_password(new_password)
        user.save()

        # Success path only. A notice sent on a failed OTP would tell an
        # attacker the address exists and tell the owner nothing true.
        _send_email_safely(
            send_password_changed_email,
            name=user.profile_name,
            email=user.email,
        )

        return response_data(
            success=True,
            message="Password has been reset successfully. Please login with your new password.",
            status_code=200
        )


class ChangePasswordAPIView(APIView):
    """
    Change the password of the logged-in user.

    Every other session is killed (all outstanding refresh tokens blacklisted),
    then THIS device is handed a brand-new session so it stays logged in.
    Error contract (frontend maps these codes to messages):
      400 {"code": "missing_fields"}
      400 {"code": "invalid_current_password"}
      400 {"code": "invalid_new_password"}
      400 {"code": "same_password"}
    """
    permission_classes = [
        IsAuthenticated, HasAcceptedCurrentTerms, HasGuardianConsentIfMinor
    ]
    throttle_classes = [ChangePasswordThrottle]

    def post(self, request):
        user = request.user
        current_password = request.data.get("current_password")
        new_password = request.data.get("new_password")

        if not current_password or not new_password:
            return response_data(
                success=False,
                message="Current and new password are required",
                data={"code": "missing_fields"},
                status_code=400,
            )

        if not user.check_password(current_password):
            return response_data(
                success=False,
                message="Current password is incorrect",
                data={"code": "invalid_current_password"},
                status_code=400,
            )

        if not is_valid_password(new_password):
            return response_data(
                success=False,
                message="Password must be at least 6 characters",
                data={"code": "invalid_new_password"},
                status_code=400,
            )

        if new_password == current_password:
            return response_data(
                success=False,
                message="New password must be different from the current one",
                data={"code": "same_password"},
                status_code=400,
            )

        user.set_password(new_password)
        user.save()

        # Kill every existing session (other devices die on their next refresh).
        # Must happen BEFORE minting the new token, or we'd blacklist it too.
        for token in OutstandingToken.objects.filter(user=user):
            BlacklistedToken.objects.get_or_create(token=token)

        # ...then keep THIS device signed in on a fresh session.
        new_refresh = RefreshToken.for_user(user)

        _send_email_safely(
            send_password_changed_email,
            name=user.profile_name,
            email=user.email,
        )

        logger.info(f"Password changed: {user.email}")

        response = response_data(
            success=True,
            message="Password changed successfully",
            data={"access_token": str(new_refresh.access_token)},
            status_code=200,
        )
        set_refresh_key_cookie(response, new_refresh)
        return response


class TokenRefreshAPIView(APIView):
    """
    Rotating refresh:
      - verifies the refresh cookie (signature, expiry, blacklist)
      - blacklists the old token, issues a NEW 30-day refresh token
        (sliding session) + a new 15-min access token
      - stores {old_jti -> new pair} in cache for 60s so an immediate replay
        of the just-rotated token (multi-tab race, lost Set-Cookie on mobile)
        gets the SAME new pair back instead of a logout.
    Error contract (frontend depends on it):
      401 {"code": "refresh_missing"} - no cookie
      401 {"code": "refresh_invalid"} - definitively dead session
      429 {"code": "rate_limited"}    - says nothing about the session
    """
    permission_classes = [AllowAny]
    # Its own pair, so neither counts against 'anon': per token when there is
    # one, per IP when there is not. Exactly one of the two applies.
    throttle_classes = [TokenRefreshThrottle, TokenRefreshAnonThrottle]

    def post(self, request):
        raw = request.COOKIES.get("refresh_token")
        if not raw:
            return response_data(
                success=False,
                message="Refresh token not found",
                data={"code": "refresh_missing"},
                status_code=401,
            )

        try:
            refresh = RefreshToken(raw)  # verifies signature, expiry, blacklist
        except TokenError:
            replay = self._grace_replay(raw)
            if replay is not None:
                return replay
            return response_data(
                success=False,
                message="Invalid or expired refresh token",
                data={"code": "refresh_invalid"},
                status_code=401,
            )

        User = get_user_model()
        user = User.objects.filter(id=refresh["user_id"], is_active=True).first()
        if user is None:
            return response_data(
                success=False,
                message="Invalid or expired refresh token",
                data={"code": "refresh_invalid"},
                status_code=401,
            )

        old_jti = refresh["jti"]

        # Rotate: retire the presented token, mint a fresh 30-day one.
        refresh.blacklist()
        new_refresh = RefreshToken.for_user(user)
        access_token = str(new_refresh.access_token)

        # Grace window: allow an immediate replay of the old token to succeed
        # idempotently. Slightly relaxes strict reuse-detection for 60s —
        # an accepted trade-off for reliability on flaky mobile networks.
        cache.set(
            GRACE_CACHE_KEY.format(jti=old_jti),
            {"access": access_token, "refresh": str(new_refresh)},
            timeout=GRACE_TTL_SECONDS,
        )

        response = response_data(
            success=True,
            message="Access token refreshed successfully",
            data={"access_token": access_token},
            status_code=200,
        )
        set_refresh_key_cookie(response, new_refresh)  # restart 30-day clock
        return response

    def _grace_replay(self, raw):
        # Signature already failed/blacklisted upstream; the jti only looks up
        # the grace entry.
        jti = unverified_refresh_jti(raw)
        if not jti:
            return None
        cached = cache.get(GRACE_CACHE_KEY.format(jti=jti))
        if not cached:
            return None
        response = response_data(
            success=True,
            message="Access token refreshed successfully",
            data={"access_token": cached["access"]},
            status_code=200,
        )
        set_refresh_key_cookie(response, cached["refresh"])  # re-send same new cookie
        return response


class UserLogoutAPIView(APIView):
    permission_classes = [AllowAny]  # was IsAuthenticated — logout must work
                                     # even when the access token is expired

    def post(self, request):
        raw = request.COOKIES.get("refresh_token")
        if raw:
            try:
                RefreshToken(raw).blacklist()
            except TokenError:
                pass  # already expired/blacklisted — nothing to do

        response = response_data(
            success=True,
            message="Logout successful",
            status_code=200,
        )
        delete_refresh_key_cookie(response)
        return response
