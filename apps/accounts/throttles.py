"""
Throttles for the auth endpoints.

TWO LIMITS ON EVERY DOOR THAT TAKES AN EMAIL, because they stop different
things. A whole trial venue's Wi-Fi, or thousands of phones behind one Jio or
Airtel carrier NAT, share ONE public address, so the per-IP limits are sized
for a crowd and cannot protect an account on their own. The per-EMAIL limits
do that, wherever the guesses come from. Neither replaces the other.
"""

import hashlib
import re

from rest_framework.throttling import (
    AnonRateThrottle,
    ScopedRateThrottle,
    SimpleRateThrottle,
    UserRateThrottle,
)

from utils.cookies import unverified_refresh_jti


def _digest(value):
    """
    A fixed-length cache key part. The caller chose ``value``, so it can be any
    length and hold any character; hashing also keeps addresses out of Redis
    key names.
    """
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


class EmailRateThrottle(SimpleRateThrottle):
    """
    Keys on the ``email`` in the request body, whoever is asking. Subclasses
    set ``scope``.

    Lowercased and stripped, so "A@x.com" and "a@x.com" share one bucket. The
    views look the address up exactly, so this can only cover more spellings
    than it needs to, never fewer. No usable email means no key: the view
    answers its own 400, and the per-IP throttle beside this one still counts.

    Every request counts, refused ones included, and the known cost is that
    somebody who knows an address can use up its allowance. That delays a
    password login by minutes; it touches no session that is already open.
    """

    _RATE = re.compile(r"^(\d+)/(\d*)(s|m|h|d)[a-z]*$")
    _SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

    def parse_rate(self, rate):
        """
        DRF's format plus a length for the window: "10/15min" is ten in any
        fifteen minutes. DRF itself only knows one second, minute, hour or day.
        """
        if rate is None:
            return (None, None)

        match = self._RATE.match(rate)
        if match is None:
            raise ValueError(f"Invalid throttle rate: {rate!r}")

        requests, length, unit = match.groups()
        return (int(requests), int(length or 1) * self._SECONDS[unit])

    def get_cache_key(self, request, view):
        data = request.data
        # A JSON body can be a list or a bare string, which have no .get.
        email = data.get("email") if hasattr(data, "get") else None

        if not isinstance(email, str) or not email.strip():
            return None

        return self.cache_format % {
            "scope": self.scope,
            "ident": _digest(email.strip().lower()),
        }


class SignupThrottle(UserRateThrottle):
    """Per IP: nobody is logged in here. The address's own limit is below."""

    scope = 'signup'


class SignupEmailThrottle(EmailRateThrottle):
    """Per address, so one inbox can't be signed up over and over."""

    scope = 'signup_email'


class LoginThrottle(UserRateThrottle):
    """Per IP. Sized for a crowd, so it is NOT what protects one password."""

    scope = 'login'


class LoginEmailThrottle(EmailRateThrottle):
    """Per address: what keeps guessing one account's password slow."""

    scope = 'login_email'


class OTPThrottle(UserRateThrottle):
    """Per IP, on the two views that spend an emailed code."""

    scope = 'otp'


class OTPEmailThrottle(EmailRateThrottle):
    """
    Per address, shared by sign-up verification and password reset.

    ONE budget for both because they spend the same code: the two flows share
    one cache key per address (CacheKeys.email_otp), so separate budgets would
    double the guesses. Ten tries in a code's ten-minute life against a million
    possible codes.
    """

    scope = 'otp_email'


class TokenRefreshThrottle(SimpleRateThrottle):
    """
    Per refresh TOKEN on ``POST /user/token/refresh``.

    Every cold open of the app calls that endpoint once, so any per-IP limit
    there logs out a crowd on one Wi-Fi. A token is a signed secret nobody
    guesses, so there is no brute force for an IP limit to slow down.

    Keyed on the token's jti, read WITHOUT checking the signature. A made-up
    token therefore only buys its sender a bucket of their own, and the view
    then refuses it before any database work. The jti and never the user id:
    user ids are visible in the API, so a forged token naming somebody else's
    would use up THEIR allowance and sign them out.

    No readable token → None, and TokenRefreshAnonThrottle counts it instead.
    """

    scope = 'token_refresh'

    def get_cache_key(self, request, view):
        jti = unverified_refresh_jti(request.COOKIES.get("refresh_token"))
        if jti is None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": _digest(jti)}


class TokenRefreshAnonThrottle(AnonRateThrottle):
    """
    Per IP, only for a refresh with no readable token.

    Its own, roomier scope because this is an ordinary request, not an odd one:
    the web app asks for a session on every page load, so each logged-out
    visitor sends one. At the per-token rate, thirty people opening the app at
    a venue would already be over.
    """

    scope = 'token_refresh_anon'

    def get_cache_key(self, request, view):
        if unverified_refresh_jti(request.COOKIES.get("refresh_token")):
            return None
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class ResendOTPThrottle(UserRateThrottle):
    """
    3/min on ``POST /user/resend/otp`` (``resend_otp`` in
    DEFAULT_THROTTLE_RATES).

    Its own scope rather than sharing ``otp`` with VerifySignupOTPAPIView: that
    budget is spent GUESSING a code and this one is spent SENDING one, so
    pooling them would let a run of resends use up the attempts an honest user
    needs to type the code they were just sent.

    A UserRateThrottle subclass like its neighbours, which for an AllowAny view
    means it keys on the caller's IP — nobody is authenticated at this point in
    the signup. That is the per-CALLER limit; the per-ADDRESS one is the 30s
    cooldown in the view (CacheKeys.otp_resend_cooldown), and neither replaces
    the other: this stops one caller pounding many inboxes, the cooldown stops
    many callers pounding one.
    """

    scope = 'resend_otp'


class ForgotPasswordThrottle(UserRateThrottle):
    scope = 'forgot_password'

class ChangePasswordThrottle(UserRateThrottle):
    scope = 'change_password'


class AccountDeleteThrottle(ScopedRateThrottle):
    """
    3/hour across BOTH account-deletion endpoints (``account_delete`` in
    DEFAULT_THROTTLE_RATES).

    ScopedRateThrottle rather than a UserRateThrottle subclass like its
    neighbours above, because the scope is declared by the VIEW
    (``throttle_scope = "account_delete"`` on both) instead of by the class.
    Two endpoints, one budget: initiate and confirm are halves of a single
    action, and a limit that let each run three times an hour would be a limit
    of six on the thing that actually matters.

    Keyed on the user, not the actor — an account belongs to a person, and no
    org header should buy a second allowance for deleting it.

    Deliberately tight. The honest flow is two calls, and the cost of tripping
    this is an hour's wait on something nobody does twice; the cost of leaving
    it loose is an attacker with a stolen access token brute-forcing the
    password confirm.
    """

    scope = "account_delete"


class EmailChangeThrottle(ScopedRateThrottle):
    """
    5/hour across BOTH email-change endpoints (``email_change`` in
    DEFAULT_THROTTLE_RATES).

    ScopedRateThrottle for the same reason AccountDeleteThrottle is one: the
    scope is declared by the VIEW (``throttle_scope = "email_change"`` on both)
    and the two endpoints share ONE budget, because initiate and confirm are
    halves of a single action.

    Tighter than it looks like it needs to be, for two separate reasons.
    Initiate MAILS A CODE TO AN ADDRESS THE CALLER TYPED — an endpoint that
    sends attacker-chosen mail from Goatza's domain is a spam relay if it is
    cheap. And confirm takes a 6-digit code (utils/otp_validation.OTP_LENGTH), so the
    rate limit is what stands between a stolen access token and guessing it.

    Keyed on the user, not the actor — an email address belongs to a person,
    and no org header should buy a second allowance for moving it.
    """

    scope = "email_change"


class PhoneChangeThrottle(ScopedRateThrottle):
    """
    10/hour on ``POST /user/phone/change`` (``phone_change`` in
    DEFAULT_THROTTLE_RATES).

    Looser than its email twin because it neither sends mail nor guards a
    secret: phone is not a login identifier and nothing is verified today. What
    it does guard is the ``unique=True`` column — without a limit this endpoint
    would answer "already taken" fast enough to enumerate which numbers have
    Goatza accounts. Modest rather than tight: setting and correcting a number
    in one sitting is normal, doing it ten times an hour is not.
    """

    scope = "phone_change"
