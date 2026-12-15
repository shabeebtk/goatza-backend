"""Transactional emails — one function per email the product sends.

Every function here owns three things for its email: the exact subject, the
plain-text body, and the context its HTML template renders from. Call sites
pass data, never copy — so wording changes land in one file and the text and
HTML versions can never drift apart.

Design source of truth is ``email-template-reference/`` at the repo root. The
per-email copy constants below are the strings from those files; the shared
shell lives in ``templates/emails/base.html``.

Sending is fire-and-forget through ``utils.emails.send_email_async`` — a
Celery worker, or with Celery off the in-process job pool
(``utils.background_jobs``); OTP codes stay on the request thread. Nothing in here raises: an email is a side effect of
a request, and a template typo or a missing setting must not turn a successful
signup into a 500. Same swallow-and-log reasoning as ``_notify_org`` in
``recruitments/services/application_service.py``.

Copy constants are HTML fragments, entities and all, so the rendered mail is
byte-identical to the reference. That means they must NOT be autoescaped — see
``_copy`` for why marking only these static literals safe is safe.
"""

import logging
from datetime import timezone as datetime_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe

from utils.emails import send_email, send_email_async

logger = logging.getLogger(__name__)

OTP_TEMPLATE = "emails/otp.html"
WELCOME_TEMPLATE = "emails/welcome.html"
PASSWORD_CHANGED_TEMPLATE = "emails/password_changed.html"
EMAIL_CHANGED_TEMPLATE = "emails/email_changed.html"

# Subjects live here, not in the templates, because they are also the
# <title> and the preview command needs them. The goat is deliberate.
WELCOME_SUBJECT = "Welcome to Goatza, {name} 🐐"
PASSWORD_CHANGED_SUBJECT = "Your Goatza password was changed"
EMAIL_CHANGED_SUBJECT = "Your Goatza email address was changed"

# Users are in India and a security notice is only useful if the time in
# it is the time they remember. Project TIME_ZONE is UTC, so this is an
# explicit conversion rather than a localtime() call.
IST = ZoneInfo("Asia/Kolkata")

# Explicit rather than strftime("%b"): month abbreviations follow the
# process locale, and the mail must read the same on every host.
_MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

# ---------------------------------------------------------------------
# Per-email copy (reference files 01, 02, 03)
# ---------------------------------------------------------------------

# The fields below are rendered as HTML, not as text: they carry the exact
# entities (&rsquo;, &mdash;) the approved reference files use.
_HTML_COPY_FIELDS = ("preheader", "heading", "intro", "hint", "footer_reason")


def _copy(**fields):
    """Build a copy dict, marking the HTML fragments safe.

    These are static literals written in this file — never a request value — so
    turning autoescape off for them cannot inject anything. Everything that
    DOES come from outside (``name``, ``otp``) is passed separately at call
    time and stays escaped by the template.
    """
    return {
        key: mark_safe(value) if key in _HTML_COPY_FIELDS else value
        for key, value in fields.items()
    }


SIGNUP_OTP_COPY = _copy(
    subject="Your Goatza verification code",
    preheader="Your code is inside — valid for 10 minutes.",
    heading="Verify your email",
    intro=(
        "welcome to Goatza. Enter this code to finish creating your account:"
    ),
    hint="Didn&rsquo;t sign up for Goatza? You can safely ignore this email.",
    footer_reason=(
        "You&rsquo;re receiving this because this email was used to create a "
        "Goatza account."
    ),
)

LOGIN_OTP_COPY = _copy(
    subject="Your Goatza login code",
    preheader="Enter this code to log in and verify your email.",
    heading="Confirm it&rsquo;s you",
    intro=(
        "your email hasn&rsquo;t been verified yet. Enter this code to log in "
        "and verify it in one step:"
    ),
    hint=(
        "If you didn&rsquo;t try to log in, you can ignore this email "
        "&mdash; your account stays locked to your password."
    ),
    footer_reason=(
        "You&rsquo;re receiving this because a login was attempted on your "
        "Goatza account."
    ),
)

PASSWORD_RESET_OTP_COPY = _copy(
    subject="Reset your Goatza password",
    preheader="Your password reset code — valid for 10 minutes.",
    heading="Reset your password",
    intro=(
        "we received a request to reset your password. Use this code to "
        "continue:"
    ),
    hint=(
        "If you didn&rsquo;t request this, ignore this email &mdash; your "
        "password won&rsquo;t change."
    ),
    footer_reason=(
        "You&rsquo;re receiving this because a password reset was requested "
        "for your Goatza account."
    ),
)

EMAIL_CHANGE_OTP_COPY = _copy(
    # A subject of its own, not the signup one: this code lands in an inbox
    # that has no Goatza account yet, and "verification code" there reads as
    # somebody signing up with an address that is theirs.
    subject="Confirm your new Goatza email address",
    preheader="Confirm this address — valid for 10 minutes.",
    heading="Confirm your new email",
    intro=(
        "this address was entered as the new sign-in email for a Goatza "
        "account. Enter this code to confirm it:"
    ),
    hint=(
        "If you didn&rsquo;t ask for this, ignore this email &mdash; nothing "
        "changes and this address is not added to any account."
    ),
    footer_reason=(
        "You&rsquo;re receiving this because this address was entered as the "
        "new email for a Goatza account."
    ),
)


# ---------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------

def format_ist_timestamp(dt):
    """Render `dt` as "4 Sep 2026 at 6:42 PM IST".

    No leading zero on the day or the hour — this is prose in a sentence, not a
    log line. A naive datetime is read as UTC, which is what every caller in
    this codebase means by one.
    """
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=datetime_timezone.utc)

    local = dt.astimezone(IST)
    hour = local.hour % 12 or 12
    meridiem = "AM" if local.hour < 12 else "PM"

    return (
        f"{local.day} {_MONTH_ABBR[local.month - 1]} {local.year} "
        f"at {hour}:{local.minute:02d} {meridiem} IST"
    )


def shared_email_context():
    """Context every email template needs: links, logo, copyright year.

    Public because ``preview_emails`` renders the same templates outside a
    request and must inject exactly what a real send would.
    """
    frontend_base_url = (settings.FRONTEND_BASE_URL or "").rstrip("/")
    return {
        "frontend_base_url": frontend_base_url,
        "logo_url": settings.EMAIL_LOGO_URL,
        "year": timezone.localdate().year,
    }


def _send(subject, text_body, html_template, context, to_email, blocking=False):
    """Render `html_template` and hand the mail to the sender.

    The whole body is guarded, not just the send: rendering is the part that
    can actually fail (bad template name, missing setting), and a caller in the
    middle of a signup has no useful way to react to a failed email.

    ``blocking=True`` sends on THIS thread and returns whether it worked.
    It exists for the announcement outbox drain and for nothing else: that
    is a management command draining hundreds of rows, where the default
    thread-per-email would be hundreds of OS threads, and where the caller
    genuinely can react — it records the outcome on the delivery row and
    retries the failures on the next run. Every request-path caller leaves
    it False and keeps the fire-and-forget behaviour.
    """
    try:
        html = render_to_string(
            html_template,
            {**context, "subject": subject, **shared_email_context()},
        )

        # template + is_otp are LOG METADATA, not content — utils.emails logs
        # them on every failed attempt and on permanent loss. is_otp is what
        # makes a lost signup code findable in Sentry as the thing it actually
        # is: a person who can never finish creating an account.
        is_otp = html_template == OTP_TEMPLATE
        if blocking:
            result = send_email(
                subject=subject,
                message=text_body,
                to_email=to_email,
                html_message=html,
                template=html_template,
                is_otp=is_otp,
            )
        else:
            # OTP codes stay on the request thread when Celery is off
            # (background=False); every other email goes to the in-process
            # pool so a slow Resend never sits inside a response. See
            # utils.background_jobs.
            result = send_email_async(
                subject=subject,
                message=text_body,
                to_email=to_email,
                html_message=html,
                template=html_template,
                is_otp=is_otp,
                background=not is_otp,
            )
        # send_email returns True/False; send_email_async returns None and
        # nothing can know the outcome, which is the point of it.
        return True if not blocking else bool(result)
    except Exception as exc:
        logger.warning(
            f"transactional_emails | send failed | template={html_template} | "
            f"subject={subject!r} | {exc}"
        )
        return False


# ---------------------------------------------------------------------
# OTP emails
# ---------------------------------------------------------------------

def send_signup_otp_email(*, name: str, email: str, otp: str) -> None:
    """Signup verification code — the very first mail an account receives."""
    _send(
        subject=SIGNUP_OTP_COPY["subject"],
        text_body=(
            f"Hi {name},\n\n"
            f"Welcome to Goatza. Enter this code to finish creating your "
            f"account:\n\n"
            f"{otp}\n\n"
            f"Valid for 10 minutes.\n\n"
            f"Didn't sign up for Goatza? You can safely ignore this email."
        ),
        html_template=OTP_TEMPLATE,
        context={**SIGNUP_OTP_COPY, "name": name, "otp": otp},
        to_email=email,
    )


def send_login_otp_email(*, name: str, email: str, otp: str) -> None:
    """Login code for an account whose email is still unverified."""
    _send(
        subject=LOGIN_OTP_COPY["subject"],
        text_body=(
            f"Hi {name},\n\n"
            f"Your email hasn't been verified yet. Enter this code to log in "
            f"and verify it in one step:\n\n"
            f"{otp}\n\n"
            f"Valid for 10 minutes.\n\n"
            f"If you didn't try to log in, you can ignore this email - your "
            f"account stays locked to your password."
        ),
        html_template=OTP_TEMPLATE,
        context={**LOGIN_OTP_COPY, "name": name, "otp": otp},
        to_email=email,
    )


def send_password_reset_otp_email(*, name: str, email: str, otp: str) -> None:
    """Forgot-password code."""
    _send(
        subject=PASSWORD_RESET_OTP_COPY["subject"],
        text_body=(
            f"Hi {name},\n\n"
            f"We received a request to reset your password. Use this code to "
            f"continue:\n\n"
            f"{otp}\n\n"
            f"Valid for 10 minutes.\n\n"
            f"If you didn't request this, ignore this email - your password "
            f"won't change."
        ),
        html_template=OTP_TEMPLATE,
        context={**PASSWORD_RESET_OTP_COPY, "name": name, "otp": otp},
        to_email=email,
    )


def send_email_change_otp_email(*, name: str, email: str, otp: str) -> None:
    """Code proving the caller can read the NEW address.

    `email` is the address being moved TO, never the one on the account — the
    whole point of the step is that the code lands somewhere the account does
    not reach yet.
    """
    _send(
        subject=EMAIL_CHANGE_OTP_COPY["subject"],
        text_body=(
            f"Hi {name},\n\n"
            f"This address was entered as the new sign-in email for a Goatza "
            f"account. Enter this code to confirm it:\n\n"
            f"{otp}\n\n"
            f"Valid for 10 minutes.\n\n"
            f"If you didn't ask for this, ignore this email - nothing changes "
            f"and this address is not added to any account."
        ),
        html_template=OTP_TEMPLATE,
        context={**EMAIL_CHANGE_OTP_COPY, "name": name, "otp": otp},
        to_email=email,
    )


# ---------------------------------------------------------------------
# Lifecycle + security emails
# ---------------------------------------------------------------------

def send_welcome_email(*, name: str, email: str) -> None:
    """Sent once, the moment signup OTP verification succeeds."""
    profile_url = f"{shared_email_context()['frontend_base_url']}/profile"

    _send(
        subject=WELCOME_SUBJECT.format(name=name),
        text_body=(
            f"You're in, {name}.\n\n"
            f"Your email is verified. Goatza is where players get seen and "
            f"clubs find talent - here's how to get started:\n\n"
            f"1. Complete your profile - add your photo, position and playing "
            f"history so clubs know who you are.\n"
            f"2. Explore recruitments - open trials from verified clubs, "
            f"filtered for you.\n"
            f"3. Build your network - follow players and clubs, post your "
            f"highlights.\n\n"
            f"Complete your profile: {profile_url}"
        ),
        html_template=WELCOME_TEMPLATE,
        context={"name": name},
        to_email=email,
    )


def send_password_changed_email(
    *, name: str, email: str, changed_at=None
) -> None:
    """Security notice for a password that actually changed.

    Never sent on a failed attempt: an alert that fires when nothing happened
    is an alert people learn to ignore.
    """
    changed_at = format_ist_timestamp(changed_at or timezone.now())
    reset_url = (
        f"{shared_email_context()['frontend_base_url']}/auth/forgot-password"
    )

    _send(
        subject=PASSWORD_CHANGED_SUBJECT,
        text_body=(
            f"Hi {name},\n\n"
            f"The password for your Goatza account was changed on "
            f"{changed_at}.\n\n"
            f"If this was you, no action is needed.\n\n"
            f"Wasn't you? Reset your password immediately and contact support "
            f"- someone may have access to your account.\n\n"
            f"{reset_url}"
        ),
        html_template=PASSWORD_CHANGED_TEMPLATE,
        context={"name": name, "changed_at": changed_at},
        to_email=email,
    )


def send_email_changed_notice(
    *, name: str, email: str, new_email: str, changed_at=None
) -> None:
    """Security notice to the OLD address after the login email moved.

    `email` is the address being left behind and `new_email` is already MASKED
    by the caller — this mail is the last thing that inbox hears from Goatza,
    and it must not hand whoever is reading it a fresh address to attack.

    Success path only, same as send_password_changed_email: an alert that fires
    when nothing happened is an alert people learn to ignore.
    """
    changed_at = format_ist_timestamp(changed_at or timezone.now())

    _send(
        subject=EMAIL_CHANGED_SUBJECT,
        text_body=(
            f"Hi {name},\n\n"
            f"The email address on your Goatza account was changed on "
            f"{changed_at} to {new_email}.\n\n"
            f"You'll sign in with the new address from now on. If this was "
            f"you, no action is needed.\n\n"
            f"Wasn't you? Reset your password immediately and contact support "
            f"- someone may have access to your account.\n\n"
            f"{shared_email_context()['frontend_base_url']}"
            f"/auth/forgot-password"
        ),
        html_template=EMAIL_CHANGED_TEMPLATE,
        context={
            "name": name,
            "new_email": new_email,
            "changed_at": changed_at,
        },
        to_email=email,
    )


# ---------------------------------------------------------------------
# Recruitment emails
# ---------------------------------------------------------------------

APPLICATION_RECEIVED_TEMPLATE = "emails/application_received.html"
APPLICATION_STATUS_TEMPLATE = "emails/application_status.html"
NEW_APPLICANT_ALERT_TEMPLATE = "emails/new_applicant_alert.html"
RECRUITMENT_ANNOUNCEMENT_TEMPLATE = "emails/recruitment_announcement.html"
TRIAL_REMINDER_TEMPLATE = "emails/trial_reminder.html"
RECRUITMENT_REMOVED_TEMPLATE = "emails/recruitment_removed.html"

RECRUITMENT_REMOVED_SUBJECT = "{org} removed “{title}”"

# Only these statuses are worth an email. `reviewing` and `shortlisted` are the
# org's private working states, `withdrawn` is the player's own action, and a
# move back to `applied` is a correction — mailing any of those trains people
# to ignore the ones that matter. `invited` and `rejected` are no longer
# settable but keep their copy for rows that already carry them.
STATUS_EMAIL_COPY = {
    "selected": {
        "badge_label": "Selected",
        "badge_style": "background-color:#00B562;color:#ffffff;",
        "subject": "You're selected — {title} \U0001f389",
    },
    "trial_confirmed": {
        "badge_label": "Confirmed",
        "badge_style": (
            "background-color:#F2FBF6;color:#007a3d;border:1.5px solid #00B562;"
        ),
        "subject": "You're confirmed for the trial — {title}",
    },
    "not_shortlisted": {
        "badge_label": "Not shortlisted",
        "badge_style": "background-color:#eef2ee;color:#556655;",
        "subject": "Update on your application — {title}",
    },
    "not_selected": {
        "badge_label": "Not selected",
        "badge_style": "background-color:#eef2ee;color:#556655;",
        "subject": "Update on your application — {title}",
    },
    "invited": {
        "badge_label": "Invited",
        "badge_style": (
            "background-color:#F2FBF6;color:#007a3d;border:1.5px solid #00B562;"
        ),
        "subject": "You're invited — {title}",
    },
    "rejected": {
        "badge_label": "Not selected",
        "badge_style": "background-color:#eef2ee;color:#556655;",
        "subject": "Update on your application — {title}",
    },
}

# Plain-text twins of the copy the status template branches to.
_STATUS_TEXT = {
    "selected": (
        "{org} selected you for: {title}",
        "The club may reach out with next steps - keep an eye on your Goatza "
        "messages.",
    ),
    "trial_confirmed": (
        "{org} confirmed you for: {title}",
        "Check the date, reporting time and venue on your application.",
    ),
    "not_shortlisted": (
        "{org} reviewed your application for: {title}",
        "You haven't been called for this trial. Keep an eye out for other "
        "opportunities.",
    ),
    "not_selected": (
        "{org} reviewed your application for: {title}",
        "Thanks for coming to the trial. You haven't been selected this time.",
    ),
    "invited": (
        "{org} invited you for: {title}",
        "Check the details and be ready.",
    ),
    "rejected": (
        "This time {org} went with other players for: {title}",
        "New recruitments open every week - your next trial is out there.",
    ),
}

# The "not this time" statuses. Their button points at the recruitment list
# rather than a recruitment that has nothing left to offer the player — the
# template branches on the same three.
_STATUS_EXPLORE_MORE = {"rejected", "not_shortlisted", "not_selected"}

_HTML_SEPARATOR = " &middot; "
_TEXT_SEPARATOR = " - "


def initials(name, limit=2):
    """First letters of up to `limit` words, uppercased — "TC", "AM".

    The avatar is a coloured box with text in it rather than an image, because
    email clients block images and a blocked avatar leaves a blank square.
    """
    words = (name or "").split()
    return "".join(word[0] for word in words[:limit]).upper()


def format_date(value):
    """A date as "4 Sep 2026" — the house style of format_ist_timestamp."""
    if value is None:
        return ""

    return f"{value.day} {_MONTH_ABBR[value.month - 1]} {value.year}"


def _present(segments):
    """Drop the segments that are absent, keeping a 0 that means something."""
    return [
        str(segment) for segment in segments
        if segment is not None and str(segment) != ""
    ]


def meta_tail(segments, leading=False):
    """Join the present segments with " &middot; ", escaping each one.

    Which segments exist varies per application — a recruitment may have no
    location, an application no position — and an absent one has to vanish
    rather than leave a dangling separator. Each value is escaped on its own and
    only the assembled result is marked safe, so separators stay markup and
    org-supplied text stays data.
    """
    present = [escape(segment) for segment in _present(segments)]
    if not present:
        return mark_safe("")

    joined = _HTML_SEPARATOR.join(present)
    return mark_safe(_HTML_SEPARATOR + joined if leading else joined)


def _text_tail(segments, leading=False):
    """The plain-text twin of meta_tail. No escaping — this is not markup."""
    present = _present(segments)
    if not present:
        return ""

    joined = _TEXT_SEPARATOR.join(present)
    return _TEXT_SEPARATOR + joined if leading else joined


def _profile_of(user):
    """The user's profile, or None — a user without one is not an error here."""
    return getattr(user, "profile", None)


def _player_name(application):
    """What to call the applicant.

    `shared_name` is what they typed on THIS application and what the org sees
    in its pipeline, so it wins; the profile name covers rows created without
    one.
    """
    if application.shared_name:
        return application.shared_name

    profile = _profile_of(application.applicant)
    return getattr(profile, "name", "") or application.applicant.username or ""


def _age_of(user):
    """Whole years from the profile birthdate, or None if it is not set."""
    profile = _profile_of(user)
    birthdate = getattr(profile, "birthdate", None)
    if not birthdate:
        return None

    today = timezone.localdate()
    return (
        today.year
        - birthdate.year
        - ((today.month, today.day) < (birthdate.month, birthdate.day))
    )


def _location_of(recruitment):
    """The recruitment's location on one line, or "" when it has none."""
    return recruitment.location_name or recruitment.city or ""


def _position_name(application):
    position = application.applied_position
    return getattr(position, "name", "") if position else ""


def _recruitment_card_context(application):
    """Values for emails/_recruitment_card.html, shared by two emails."""
    recruitment = application.recruitment
    organization = recruitment.organization

    return {
        "org_initials": initials(organization.name),
        "recruitment_title": recruitment.title,
        "org_name": organization.name,
        "card_meta_tail": meta_tail(
            [_position_name(application), _location_of(recruitment)],
            leading=True,
        ),
        "recruitment_id": recruitment.id,
    }


def send_application_received_email(*, application) -> None:
    """Confirm to the player that their application reached the club."""
    recipient = application.applicant.email
    if not recipient:
        return

    recruitment = application.recruitment
    context = _recruitment_card_context(application)
    player_name = _player_name(application)
    applied_date = format_date(application.applied_at)
    meta = [_position_name(application), _location_of(recruitment)]

    _send(
        subject=f"Application sent: {recruitment.title}",
        text_body=(
            f"Hi {player_name},\n\n"
            f"You applied to: {recruitment.title}\n"
            f"{context['org_name']}{_text_tail(meta, leading=True)}\n"
            f"Applied {applied_date}\n\n"
            f"The club is reviewing applications. We'll email you the moment "
            f"your status changes.\n\n"
            f"View application: "
            f"{shared_email_context()['frontend_base_url']}"
            f"/recruitments/{recruitment.id}"
        ),
        html_template=APPLICATION_RECEIVED_TEMPLATE,
        context={
            **context,
            "player_name": player_name,
            "applied_date": applied_date,
        },
        to_email=recipient,
    )


def send_application_status_email(*, application, to_status) -> None:
    """Tell the player their application moved — for the states worth it.

    Any other status returns without sending, which is what makes this safe to
    call unconditionally from the status-change loop.
    """
    copy = STATUS_EMAIL_COPY.get(to_status)
    if copy is None:
        return

    recipient = application.applicant.email
    if not recipient:
        return

    recruitment = application.recruitment
    context = _recruitment_card_context(application)
    player_name = _player_name(application)
    base_url = shared_email_context()["frontend_base_url"]

    headline, closing = _STATUS_TEXT[to_status]
    button_url = (
        f"{base_url}/recruitments"
        if to_status in _STATUS_EXPLORE_MORE
        else f"{base_url}/recruitments/{recruitment.id}"
    )

    _send(
        subject=copy["subject"].format(title=recruitment.title),
        text_body=(
            f"Hi {player_name},\n\n"
            f"{headline.format(org=context['org_name'], title=recruitment.title)}"
            f"\n\n"
            f"{closing}\n\n"
            f"{button_url}"
        ),
        html_template=APPLICATION_STATUS_TEMPLATE,
        context={
            **context,
            "to_status": to_status,
            "player_name": player_name,
            "badge_label": copy["badge_label"],
            # A literal from the table above, never a request value.
            "badge_style": mark_safe(copy["badge_style"]),
        },
        to_email=recipient,
    )


def send_recruitment_removed_email(*, application, note) -> None:
    """Tell a still-in-play player the club deleted the recruitment.

    Fire-and-forget, like the status email: its caller is the
    ``recruitments.notify_removed`` task, which runs INLINE in the delete
    request whenever Celery is off, and a blocking send per applicant would
    hold that request for the whole list.

    The button goes to the recruitments list, never the posting — it is
    deleted and would 404.
    """
    recipient = application.applicant.email
    if not recipient:
        return

    recruitment = application.recruitment
    context = _recruitment_card_context(application)
    player_name = _player_name(application)
    base_url = shared_email_context()["frontend_base_url"]

    _send(
        subject=RECRUITMENT_REMOVED_SUBJECT.format(
            org=context["org_name"], title=recruitment.title
        ),
        text_body=(
            f"Hi {player_name},\n\n"
            f"{context['org_name']} removed: {recruitment.title}\n\n"
            f"“{note}”\n\n"
            f"Your application is closed. You don't need to do anything.\n\n"
            f"Find other trials: {base_url}/recruitments"
        ),
        html_template=RECRUITMENT_REMOVED_TEMPLATE,
        context={
            **context,
            "player_name": player_name,
            # Plain text, the club's own words — escaped by the template's
            # |linebreaks, never marked safe.
            "note": note,
        },
        to_email=recipient,
    )


def announcement_session_line(session):
    """"Kochi round · Sat 10 Oct" — which DATE an announcement is about.

    Empty when the announcement was not narrowed to one, which is the common
    case. Imported by nothing else; the drain passes the announcement's own
    session straight through.
    """
    if session is None:
        return ""

    day = format_date(session.starts_at)
    title = (session.title or "").strip()
    return f"{title} · {day}" if title else day


def send_announcement_email(*, announcement, application, blocking=True) -> bool:
    """One announcement, to one applicant. Returns whether it was sent.

    BLOCKING BY DEFAULT, unlike every other sender in this module. Its only
    caller is ``manage.py dispatch_announcements``, which drains an outbox of
    hundreds of rows in a command: the usual ``send_email_async`` would be one
    daemon OS thread per recipient, which is the exact thing the outbox exists
    to avoid. The return value is what the drain writes onto the delivery row,
    so a failure is retried on the next pass instead of being lost in a thread
    nobody is waiting on.

    A recipient with no address returns False without sending. The outbox
    already writes those as SKIPPED at create time; this is the backstop for
    an address removed between the write and the drain.
    """
    recipient = application.applicant.email
    if not recipient:
        return False

    recruitment = announcement.recruitment
    context = _recruitment_card_context(application)
    player_name = _player_name(application)
    base_url = shared_email_context()["frontend_base_url"]
    session_line = announcement_session_line(announcement.session)

    return _send(
        subject=f"{context['org_name']}: {announcement.title}",
        text_body=(
            f"Hi {player_name},\n\n"
            f"{context['org_name']} posted an update about "
            f"{recruitment.title}"
            f"{f' ({session_line})' if session_line else ''}.\n\n"
            f"{announcement.title}\n\n"
            f"{announcement.body}\n\n"
            f"{base_url}/recruitments/{recruitment.id}"
        ),
        html_template=RECRUITMENT_ANNOUNCEMENT_TEMPLATE,
        context={
            **context,
            "player_name": player_name,
            "announcement_title": announcement.title,
            # Plain text. The template renders it with |linebreaks, so it is
            # escaped there — this is the one email body a user wrote.
            "announcement_body": announcement.body,
            "session_line": session_line,
        },
        to_email=recipient,
        blocking=blocking,
    )


def format_clock(value):
    """"9:00 am" from a ``time``. Empty for None."""
    if value is None:
        return ""
    hour = value.hour
    suffix = "am" if hour < 12 else "pm"
    display = 12 if hour % 12 == 0 else hour % 12
    return f"{display}:{value.minute:02d} {suffix}"


def send_trial_reminder_email(*, application, session, blocking=True) -> bool:
    """The evening-before reminder. Returns whether it was sent.

    BLOCKING by default, like the announcement sender and for the same reason:
    its only caller is ``manage.py send_trial_reminders``, a command draining
    a batch, where the usual thread-per-email would be one daemon OS thread
    per confirmed player.

    REPORTING TIME prefers the applicant's age group over the session's start.
    A U15 group told to report at 8:00 for a 9:00 trial needs the 8:00, and
    that is the number this email exists to put in front of them.
    """
    recipient = application.applicant.email
    if not recipient:
        return False

    recruitment = application.recruitment
    context = _recruitment_card_context(application)
    player_name = _player_name(application)
    group = application.age_category

    trial_date = format_date(session.starts_at)
    reporting_time = format_clock(
        getattr(group, "reporting_time", None) or session.start_time
    )

    # The session's own venue when it set one, else the recruitment's — the
    # same resolution the API does, so the email and the pass agree.
    venue_name = (
        (session.venue_name or "").strip()
        or (recruitment.venue_name or "").strip()
        or (session.city or "").strip()
        or (recruitment.city or "").strip()
    )
    venue_link = (
        (session.venue_link or "").strip()
        or (recruitment.venue_link or "").strip()
    )

    bring_items = [
        requirement.title
        for requirement in recruitment.requirements.all()
    ]

    fee_line = ""
    if recruitment.is_paid and not application.fee_paid:
        fee_line = (
            f"Entry fee: {recruitment.fee_currency} {recruitment.fee_amount}"
            f" \u2014 {recruitment.payment_note or 'payable at the venue'}."
        )

    return _send(
        subject=f"Tomorrow: {recruitment.title}",
        text_body=(
            f"Hi {player_name},\n\n"
            f"Your trial is tomorrow.\n\n"
            f"{trial_date}\n"
            f"{f'Report by {reporting_time}' if reporting_time else ''}\n"
            f"{venue_name}\n\n"
            f"{shared_email_context()['frontend_base_url']}"
            f"/applications/{application.id}/pass"
        ),
        html_template=TRIAL_REMINDER_TEMPLATE,
        context={
            **context,
            "player_name": player_name,
            "application_id": application.id,
            "trial_date": trial_date,
            "reporting_time": reporting_time,
            "venue_name": venue_name,
            "venue_link": venue_link,
            "age_group": getattr(group, "title", "") or "",
            "bring_items": bring_items,
            "fee_line": fee_line,
        },
        to_email=recipient,
        blocking=blocking,
    )


def new_applicant_alert_recipients(organization):
    """Emails of the members who actually triage applications.

    Members with org.receive_alerts: coaches and staff read a recruitment, they
    do not run its pipeline. Deduplicated and order-stable, and inactive or
    email-less members are dropped rather than handed to the transport.
    """
    # Imported here rather than at module scope: this module is pulled in by
    # accounts views very early, and it has no other reason to depend on the
    # organization app.
    from apps.organization.permissions import (
        OrgPermission,
        members_with_permission,
    )

    emails = (
        members_with_permission(organization, OrgPermission.ORG_RECEIVE_ALERTS)
        .filter(user__is_active=True)
        .exclude(user__email="")
        .exclude(user__email__isnull=True)
        .values_list("user__email", flat=True)
    )

    # dict.fromkeys rather than set(): recipients should not reshuffle between
    # sends, which makes a bug report about "who got it" answerable.
    return list(dict.fromkeys(emails))


def send_new_applicant_alert_email(
    *, recruitment, latest_application, new_count, total_count
) -> None:
    """Alert the org's alert audience, in ONE mail, about new applicants.

    `new_count` is how many arrived since the last alert. Above 1 means the
    tiered throttle held some back and this mail stands for all of them — the
    template switches to its rollup wording off exactly that.
    """
    organization = recruitment.organization
    recipients = new_applicant_alert_recipients(organization)
    if not recipients:
        return

    applicant = latest_application.applicant
    player_name = _player_name(latest_application)
    is_rollup = new_count > 1
    more_count = new_count - 1

    meta = [
        _position_name(latest_application),
        _age_of(applicant),
        _location_of(recruitment),
    ]

    subject = (
        f"{new_count} new applicants — {recruitment.title}"
        if is_rollup
        else f"New applicant: {player_name} — {recruitment.title}"
    )
    lead = (
        f"Latest to apply to {recruitment.title}:"
        if is_rollup
        else f"A player just applied to {recruitment.title}:"
    )
    rollup_line = (
        f"...and {more_count} more since your last alert.\n\n"
        if is_rollup
        else ""
    )
    admin_url = (
        f"{shared_email_context()['frontend_base_url']}"
        f"/organization/admin/{organization.id}"
    )

    _send(
        subject=subject,
        text_body=(
            f"{lead}\n\n"
            f"{player_name} @{applicant.username}\n"
            f"{_text_tail(meta)}\n\n"
            f"{rollup_line}"
            f"{total_count} applications so far for this recruitment.\n\n"
            f"Review: {admin_url}"
        ),
        html_template=NEW_APPLICANT_ALERT_TEMPLATE,
        context={
            "is_rollup": is_rollup,
            "new_count": new_count,
            "more_count": more_count,
            "total_count": total_count,
            "organization_id": organization.id,
            "org_name": organization.name,
            "recruitment_title": recruitment.title,
            "applicant_initials": initials(player_name),
            "player_name": player_name,
            "player_username": applicant.username,
            "applicant_meta": meta_tail(meta),
        },
        # One call, one mail, the whole alert audience on it.
        to_email=recipients,
    )


# ---------------------------------------------------------------------
# Organization invite
# ---------------------------------------------------------------------

ORG_INVITE_TEMPLATE = "emails/org_invite.html"
ORG_INVITE_SUBJECT = "{inviter} invited you to join {org} on Goatza"


def send_org_invite_email(invite, raw_token) -> None:
    """The invite link, to the address it was sent to or the invitee's account.

    `raw_token` is the credential: it is in this mail and nowhere else, and it is
    not logged here. The same mail goes out whether or not the address has a
    Goatza account, because the inviter must not be able to tell the difference
    and the recipient only needs the link either way.

    The expiry is passed as a number so the mail and ``TTL_DAYS`` cannot drift.
    """
    invited_user = invite.invited_user
    recipient = invite.email or (invited_user.email if invited_user else "")
    if not recipient:
        return

    organization = invite.organization
    inviter = invite.invited_by
    inviter_name = "Someone"
    if inviter is not None:
        profile = _profile_of(inviter.user)
        inviter_name = (
            getattr(profile, "name", "") or inviter.user.username or inviter_name
        )

    role_label = invite.get_role_display()
    invite_url = (
        f"{shared_email_context()['frontend_base_url']}/org-invite/{raw_token}"
    )

    _send(
        subject=ORG_INVITE_SUBJECT.format(
            inviter=inviter_name, org=organization.name
        ),
        text_body=(
            f"{inviter_name} invited you to join {organization.name} on Goatza "
            f"as {role_label}.\n\n"
            f"View invite: {invite_url}\n\n"
            f"This invite expires in {invite.TTL_DAYS} days. If you don't want "
            f"to join, you can ignore this email."
        ),
        html_template=ORG_INVITE_TEMPLATE,
        context={
            "inviter_name": inviter_name,
            "org_name": organization.name,
            "role_label": role_label,
            "invite_url": invite_url,
            "expiry_days": invite.TTL_DAYS,
        },
        to_email=recipient,
    )


# ---------------------------------------------------------------------
# Guardian consent emails
# ---------------------------------------------------------------------

GUARDIAN_CONSENT_REQUEST_TEMPLATE = "emails/guardian_consent_request.html"
GUARDIAN_CONSENT_WITHDRAWN_TEMPLATE = "emails/guardian_consent_withdrawn.html"

# The only two mails in this file that go to somebody who has NO ACCOUNT and
# never asked to hear from us. Two rules follow from that and neither is
# negotiable:
#
#   * THE CHILD IS NAMED BY USERNAME, never by their real name. A child types
#     their parent's address by hand, and a typo sends this mail to a stranger.
#     A handle in a stranger's inbox is a wasted email; a minor's full name in
#     one is a disclosure we caused.
#   * NOTHING HERE IS MARKETING. The subject says what it is, the footer says
#     we are not creating an account for them, and there is no second mail —
#     the resend is the same mail, not a nudge campaign.
GUARDIAN_CONSENT_REQUEST_SUBJECT = "Permission needed for {child_username} on Goatza"
GUARDIAN_CONSENT_WITHDRAWN_SUBJECT = "You removed permission for {child_username}"


def send_guardian_consent_request_email(
    *, guardian_name: str, email: str, child_username: str, consent_url: str
) -> None:
    """The consent link itself — the one thing standing between a minor and a
    locked account.

    `consent_url` carries the raw token and is built by
    ``guardians.constants.consent_page_url``. It is the credential: it is not
    logged here, and the caller has already thrown away its plaintext.

    The expiry is passed as a number rather than written into the copy so that
    the mail and ``TOKEN_TTL_DAYS`` cannot drift apart — a link that says seven
    days and dies in three is the kind of detail a parent reads as dishonesty.
    """
    # Imported here rather than at module scope: this module is pulled in by
    # accounts views very early, and it has no other reason to depend on the
    # guardians app. Same reasoning as new_applicant_alert_recipients.
    from apps.guardians.constants import PROCESSED_DATA_ITEMS, TOKEN_TTL_DAYS

    # The same tuple the HTML template loops over. One list, two renderings
    # — a parent reading the text part and a parent reading the HTML part
    # must be agreeing to the same sentences.
    processed_list = "\n".join(f"- {item}" for item in PROCESSED_DATA_ITEMS)

    _send(
        subject=GUARDIAN_CONSENT_REQUEST_SUBJECT.format(
            child_username=child_username
        ),
        text_body=(
            f"Hi {guardian_name},\n\n"
            f"Someone using the account {child_username} has told us you are "
            f"their parent or guardian, and that they are under 18.\n\n"
            f"Goatza is a sports network where players build a profile, follow "
            f"clubs and apply to trials. We need your permission before they "
            f"can use it.\n\n"
            f"What we would hold about them:\n"
            f"{processed_list}\n\n"
            f"Review and decide: {consent_url}\n\n"
            f"This link expires in {TOKEN_TTL_DAYS} days, and it is only for "
            f"you - please don't forward it.\n\n"
            f"You can say no, and you can remove your permission later from "
            f"this same link. If you do, the account is locked until a parent "
            f"approves it again.\n\n"
            f"Don't recognise {child_username}? Ignore this email - without "
            f"your approval the account stays locked."
        ),
        html_template=GUARDIAN_CONSENT_REQUEST_TEMPLATE,
        context={
            "guardian_name": guardian_name,
            "child_username": child_username,
            "consent_url": consent_url,
            "expiry_days": TOKEN_TTL_DAYS,
            "processed_data": PROCESSED_DATA_ITEMS,
        },
        to_email=email,
    )


def send_guardian_consent_withdrawn_email(
    *, guardian_name: str, email: str, child_username: str
) -> None:
    """Confirm to the parent that their permission is gone and the account is
    locked.

    Success path only, like send_password_changed_email. Carries no link back:
    re-approving starts from the child's account, and offering a parent a
    one-click undo of the decision they just made is the wrong thing to put in
    front of them.
    """
    _send(
        subject=GUARDIAN_CONSENT_WITHDRAWN_SUBJECT.format(
            child_username=child_username
        ),
        text_body=(
            f"Hi {guardian_name},\n\n"
            f"You have removed your permission for the Goatza account "
            f"{child_username}.\n\n"
            f"The account is locked from now on. It stays locked unless a "
            f"parent or guardian approves it again, which has to start from "
            f"the account itself - you don't need to do anything else.\n\n"
            f"Wasn't you? Reply to this email and we'll look into it."
        ),
        html_template=GUARDIAN_CONSENT_WITHDRAWN_TEMPLATE,
        context={
            "guardian_name": guardian_name,
            "child_username": child_username,
        },
        to_email=email,
    )


# ---------------------------------------------------------------------
# Enquiries (apps/enquiries) — the org page's lead form
# ---------------------------------------------------------------------
#
# NEVER a phone number, an age or the sender's message in either of these:
# an inbox is forwarded, printed and left open on shared screens. The email
# says that someone asked and points at the app; the details stay there.
# The timing rule (window, daily cap, digest) is the caller's —
# apps/enquiries/services/alert_service.py.

ENQUIRY_ALERT_TEMPLATE = "emails/enquiry_alert.html"
ENQUIRY_DIGEST_TEMPLATE = "emails/enquiry_digest.html"


def enquiry_alert_recipients(organization):
    """Emails of the people who handle this org's enquiries and want them mailed.

    Active members holding enquiries.manage whose own ``enquiry_email_alerts``
    is on, with a live account and an address. De-duplicated and order-stable,
    like ``new_applicant_alert_recipients``.
    """
    from apps.organization.permissions import (
        OrgPermission,
        members_with_permission,
    )

    emails = (
        members_with_permission(organization, OrgPermission.ENQUIRIES_MANAGE)
        .filter(
            enquiry_email_alerts=True,
            user__is_active=True,
            user__deletion_requested_at__isnull=True,
        )
        .exclude(user__email="")
        .exclude(user__email__isnull=True)
        .order_by("joined_at", "id")
        .values_list("user__email", flat=True)
    )
    return list(dict.fromkeys(emails))


def _enquiry_line(enquiry):
    """``{name, program, branch, time}`` — the only things an email may say."""
    first_name = (enquiry.player_name or "").split(" ")[0] or "Someone"
    return {
        "name": first_name,
        "program": enquiry.program_name or "General enquiry",
        "branch": enquiry.location_name or "",
        "time": format_ist_timestamp(enquiry.created_at),
    }


def _enquiry_links(organization):
    base = shared_email_context()["frontend_base_url"]
    return {
        "inbox_url": f"{base}/organization/admin/{organization.id}/enquiries",
        "settings_url": f"{base}/settings/notifications?org={organization.id}",
    }


def send_enquiry_alert_email(enquiry) -> None:
    """One new enquiry, to everyone who handles them — "New enquiry for {org}"."""
    organization = enquiry.organization
    recipients = enquiry_alert_recipients(organization)
    if not recipients:
        return

    line = _enquiry_line(enquiry)
    links = _enquiry_links(organization)
    subject = f"New enquiry for {organization.name}"
    where = " · ".join(part for part in (line["program"], line["branch"]) if part)

    _send(
        subject=subject,
        text_body=(
            f"{line['name']} sent an enquiry to {organization.name}.\n"
            f"{where}\n"
            f"{line['time']}\n\n"
            f"Open enquiries: {links['inbox_url']}\n\n"
            f"You get these because you handle enquiries for {organization.name}. "
            f"Turn them off: {links['settings_url']}"
        ),
        html_template=ENQUIRY_ALERT_TEMPLATE,
        context={
            "org_name": organization.name,
            "enquiry": line,
            **links,
        },
        to_email=recipients,
    )


def send_enquiry_digest_email(organization, enquiries, total) -> None:
    """
    The waiting enquiries in ONE mail — "{n} new enquiries for {org}". Lists
    ``enquiries`` (up to 5, newest first); ``total`` is how many it stands for.
    """
    recipients = enquiry_alert_recipients(organization)
    if not recipients or not enquiries:
        return

    lines = [_enquiry_line(enquiry) for enquiry in enquiries]
    more_count = max(0, total - len(lines))
    links = _enquiry_links(organization)
    noun = "enquiry" if total == 1 else "enquiries"
    subject = f"{total} new {noun} for {organization.name}"

    text_lines = "\n".join(
        f"- {line['name']} · {line['program']}"
        + (f" · {line['branch']}" if line["branch"] else "")
        + f" · {line['time']}"
        for line in lines
    )
    more_line = f"...and {more_count} more.\n" if more_count else ""

    _send(
        subject=subject,
        text_body=(
            f"{total} new {noun} for {organization.name}:\n\n"
            f"{text_lines}\n{more_line}\n"
            f"Open enquiries: {links['inbox_url']}\n\n"
            f"You get these because you handle enquiries for {organization.name}. "
            f"Turn them off: {links['settings_url']}"
        ),
        html_template=ENQUIRY_DIGEST_TEMPLATE,
        context={
            "org_name": organization.name,
            "total": total,
            "noun": noun,
            "enquiries": lines,
            "more_count": more_count,
            **links,
        },
        to_email=recipients,
    )


# ---------------------------------------------------------------------
# Payments (apps/billing) — receipts, reminders, failed renewals, the end
# of Pro, a cancel. Receipts, never tax invoices: the seller is not
# GST-registered. No card or UPI detail beyond the already-masked
# ``method_detail``; amounts as "₹999"; dates in IST.
# ---------------------------------------------------------------------

BILLING_RECEIPT_TEMPLATE = "emails/billing_receipt.html"
BILLING_RENEWAL_REMINDER_TEMPLATE = "emails/billing_renewal_reminder.html"
BILLING_PAYMENT_FAILED_TEMPLATE = "emails/billing_payment_failed.html"
BILLING_PRO_ENDED_TEMPLATE = "emails/billing_pro_ended.html"
BILLING_CANCELLED_TEMPLATE = "emails/billing_cancelled.html"

RECEIPT_NOT_INVOICE = "This is a receipt, not a tax invoice."
PRICES_INCLUDE_TAX = "Prices include all taxes."

_INTERVAL_WORDS = {"month": "Monthly", "year": "Yearly"}


def _group_indian(number):
    """1234567 → "12,34,567": the last three digits, then pairs."""
    digits = str(number)
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    pairs = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    if head:
        pairs.insert(0, head)
    return ",".join(pairs + [tail])


def format_rupees(paise, currency="INR"):
    """9900 → "₹99", 799900 → "₹7,999", 9950 → "₹99.50"."""
    paise = int(paise or 0)
    rupees, rest = divmod(paise, 100)
    symbol = "₹" if (currency or "INR").upper() == "INR" else f"{currency} "
    text = f"{symbol}{_group_indian(rupees)}"
    return f"{text}.{rest:02d}" if rest else text


def format_day(value, with_year=True):
    """An aware datetime as "25 Nov 2027" (or "12 Jan"), in IST."""
    if value is None:
        return ""
    if timezone.is_naive(value):
        value = value.replace(tzinfo=datetime_timezone.utc)
    local = value.astimezone(IST)
    day = f"{local.day} {_MONTH_ABBR[local.month - 1]}"
    return f"{day} {local.year}" if with_year else day


def billing_recipients(owner):
    """
    Who hears about an account's payments. ``owner`` is a Subscription or a
    Payment. A person: their own address. A club: every active member holding
    ``billing.manage`` with a live account and an address.
    """
    if owner.user_id:
        user = owner.user
        if (
            user is None or not user.is_active or user.deletion_requested_at
            or not user.email
        ):
            return []
        return [user.email]

    from apps.organization.permissions import (
        OrgPermission,
        members_with_permission,
    )

    emails = (
        members_with_permission(owner.organization, OrgPermission.BILLING_MANAGE)
        .filter(user__is_active=True, user__deletion_requested_at__isnull=True)
        .exclude(user__email="")
        .exclude(user__email__isnull=True)
        .order_by("joined_at", "id")
        .values_list("user__email", flat=True)
    )
    return list(dict.fromkeys(emails))


def billing_links(owner):
    """``{billing_url, receipt_base}`` — the person's or the club's pages."""
    base = shared_email_context()["frontend_base_url"]
    if owner.user_id:
        billing = f"{base}/settings/billing"
    else:
        billing = f"{base}/organization/admin/{owner.organization_id}/billing"
    return {"billing_url": billing, "receipt_base": f"{billing}/receipts"}


def _billing_footer(owner):
    if owner.user_id:
        return "You get this because you pay for a Goatza plan."
    return (
        f"You get this because you manage the plan for "
        f"{owner.organization.name}."
    )


def _send_billing(name, subject, text_body, template, context, owner):
    """The shared tail of every billing email. Never raises."""
    try:
        recipients = billing_recipients(owner)
        if not recipients:
            return
        links = billing_links(owner)
        footer = _billing_footer(owner)
        _send(
            subject=subject,
            text_body=(
                f"{text_body}\n\nBilling: {links['billing_url']}\n\n"
                f"Questions? {settings.BILLING_SUPPORT_EMAIL}\n\n{footer}"
            ),
            html_template=template,
            context={
                **context,
                **links,
                "footer_text": footer,
                "seller_name": settings.BILLING_SELLER_NAME,
                "support_email": settings.BILLING_SUPPORT_EMAIL,
            },
            to_email=recipients,
        )
    except Exception as exc:
        logger.warning(f"transactional_emails | {name} failed | {exc}")


def send_billing_receipt_email(payment) -> None:
    """"Payment received · ₹999 · Club Pro (Monthly)"."""
    try:
        subscription = payment.subscription
        plan_name = subscription.plan.name if subscription else "Goatza Pro"
        interval = _INTERVAL_WORDS.get(
            subscription.interval if subscription else "", ""
        )
        product = f"{plan_name} ({interval})" if interval else plan_name
        amount = format_rupees(payment.amount, payment.currency)
        paid_on = format_day(payment.paid_at)
        receipt_url = f"{billing_links(payment)['receipt_base']}/{payment.id}"
        period = ""
        if payment.period_start and payment.period_end:
            period = (
                f"{format_day(payment.period_start)} – "
                f"{format_day(payment.period_end)}"
            )
    except Exception as exc:
        logger.warning(f"transactional_emails | billing_receipt failed | {exc}")
        return

    method_line = (
        f"Paid with: {payment.method_detail}\n" if payment.method_detail else ""
    )
    period_line = f"Period: {period}\n" if period else ""
    _send_billing(
        "billing_receipt",
        subject=f"Payment received · {amount} · {product}",
        text_body=(
            f"Thanks, we received {amount} for {product}.\n\n"
            f"Receipt: {payment.receipt_number}\n"
            f"Date: {paid_on}\n"
            f"{period_line}{method_line}\n"
            f"View receipt: {receipt_url}\n\n"
            f"{PRICES_INCLUDE_TAX} {RECEIPT_NOT_INVOICE}"
        ),
        template=BILLING_RECEIPT_TEMPLATE,
        context={
            "amount": amount,
            "product": product,
            "receipt_number": payment.receipt_number,
            "paid_on": paid_on,
            "period": period,
            "method_detail": payment.method_detail,
            "receipt_url": receipt_url,
            "receipt_not_invoice": RECEIPT_NOT_INVOICE,
            "prices_include_tax": PRICES_INCLUDE_TAX,
        },
        owner=payment,
    )


def send_billing_renewal_reminder_email(subscription) -> None:
    """"Club Pro renews on 12 Jan for ₹999"."""
    plan_name = subscription.plan.name
    amount = format_rupees(subscription.amount, subscription.currency)
    renews_on = format_day(subscription.next_charge_at, with_year=False)
    _send_billing(
        "billing_renewal_reminder",
        subject=f"{plan_name} renews on {renews_on} for {amount}",
        text_body=(
            f"{plan_name} renews on {renews_on} for {amount}. Nothing to do "
            f"if that's fine. To change or cancel it, open Billing."
        ),
        template=BILLING_RENEWAL_REMINDER_TEMPLATE,
        context={
            "plan_name": plan_name,
            "amount": amount,
            "renews_on": renews_on,
        },
        owner=subscription,
    )


def _is_credits(subscription) -> bool:
    """A credits plan (``Plan.kind``): monthly boost credits, never Pro."""
    from apps.billing.catalog import CREDITS

    return getattr(subscription.plan, "kind", None) == CREDITS


def send_billing_payment_failed_email(subscription) -> None:
    """A renewal failed and is being retried: Pro stays on meanwhile (a
    credits plan has no Pro to keep, so its copy says only the retry)."""
    plan_name = subscription.plan.name
    credits = _is_credits(subscription)
    meanwhile = "" if credits else " and Pro stays on meanwhile"
    _send_billing(
        "billing_payment_failed",
        subject=f"We couldn't renew {plan_name}",
        text_body=(
            f"We couldn't renew {plan_name}. We'll try again over the next "
            f"few days{meanwhile}. Check your UPI app or card, or open "
            f"Billing."
        ),
        template=BILLING_PAYMENT_FAILED_TEMPLATE,
        context={"plan_name": plan_name, "credits": credits},
        owner=subscription,
    )


def send_billing_pro_ended_email(subscription) -> None:
    """The retries ran out: the account is on Free now. Nothing deleted.
    A credits plan "has stopped": the credits already given stay."""
    plan_name = subscription.plan.name
    credits = _is_credits(subscription)
    if credits:
        subject = f"{plan_name} has stopped"
        text_body = (
            f"{plan_name} has stopped. You keep the credits you have. Start "
            f"monthly credits again anytime from Billing."
        )
    else:
        subject = f"{plan_name} has ended"
        text_body = (
            f"{plan_name} has ended. You're on Free now. Nothing was "
            f"deleted; you can't add more than the Free limits. Renew "
            f"anytime from Billing."
        )
    _send_billing(
        "billing_pro_ended",
        subject=subject,
        text_body=text_body,
        template=BILLING_PRO_ENDED_TEMPLATE,
        context={"plan_name": plan_name, "credits": credits},
        owner=subscription,
    )


PAID_BY_DELETED_ACCOUNT_LINE = (
    "It was paid for by an account that has since been deleted, so it won't "
    "renew. Start Pro again from Billing to keep it."
)
PAID_BY_DELETED_ACCOUNT_CREDITS_LINE = (
    "It was paid for by an account that has since been deleted, so it won't "
    "renew. Start monthly credits again from Billing to keep them coming."
)


def send_billing_cancelled_email(subscription, paid_by_deleted_account=False) -> None:
    """"Club Pro is cancelled. It stays on until 25 Nov 2027…".

    ``paid_by_deleted_account``: a club's plan was cancelled because the
    member whose card or UPI mandate paid for it deleted their account
    (apps/billing/services/account_closure.py). One extra line says so, in
    place of the "resume it" nudge.
    """
    plan_name = subscription.plan.name
    until = format_day(subscription.current_period_end)
    credits = _is_credits(subscription)
    deleted_line = (
        PAID_BY_DELETED_ACCOUNT_CREDITS_LINE if credits
        else PAID_BY_DELETED_ACCOUNT_LINE
    )
    extra = f" {deleted_line}" if paid_by_deleted_account else ""
    if credits:
        body = (
            f"{plan_name} is cancelled. It runs until {until}, you won't be "
            f"charged again, and you keep the credits you have.{extra}"
        )
    else:
        body = (
            f"{plan_name} is cancelled. It stays on until {until} and you "
            f"won't be charged again.{extra}"
        )
    _send_billing(
        "billing_cancelled",
        subject=f"{plan_name} is cancelled",
        text_body=body,
        template=BILLING_CANCELLED_TEMPLATE,
        context={
            "plan_name": plan_name,
            "until": until,
            "credits": credits,
            "paid_by_deleted_account": paid_by_deleted_account,
            "paid_by_deleted_account_line": deleted_line,
        },
        owner=subscription,
    )


# ---------------------------------------------------------------------
# Credits (apps/credits) — a pack's receipt and "your credits expire soon".
# The same recipients and footer as billing: the person, or a club's members
# holding billing.manage. Receipts, never tax invoices.
# ---------------------------------------------------------------------

CREDITS_RECEIPT_TEMPLATE = "emails/credits_receipt.html"
CREDITS_EXPIRING_TEMPLATE = "emails/credits_expiring.html"


def credits_wallet_url(owner):
    """The wallet: the person's or the club's."""
    base = shared_email_context()["frontend_base_url"]
    if owner.user_id:
        return f"{base}/settings/billing/credits"
    return f"{base}/organization/admin/{owner.organization_id}/billing/credits"


def send_credits_receipt_email(payment) -> None:
    """"Payment received · ₹499 · 550 credits", for a credit pack."""
    try:
        purchase = payment.credit_purchase
        lot = getattr(payment, "credit_lot", None)
        credits = f"{purchase.total:,} credits"
        amount = format_rupees(payment.amount, payment.currency)
        paid_on = format_day(payment.paid_at)
        lasts_until = format_day(lot.expires_at) if lot else ""
        receipt_url = f"{billing_links(payment)['receipt_base']}/{payment.id}"
    except Exception as exc:
        logger.warning(f"transactional_emails | credits_receipt failed | {exc}")
        return

    method_line = (
        f"Paid with: {payment.method_detail}\n" if payment.method_detail else ""
    )
    lasts_line = (
        f"Your credits last until {lasts_until}.\n" if lasts_until else ""
    )
    _send_billing(
        "credits_receipt",
        subject=f"Payment received · {amount} · {credits}",
        text_body=(
            f"Thanks, we received {amount} for {credits}.\n\n"
            f"Receipt: {payment.receipt_number}\n"
            f"Date: {paid_on}\n"
            f"{method_line}{lasts_line}\n"
            f"View receipt: {receipt_url}\n\n"
            f"{PRICES_INCLUDE_TAX} {RECEIPT_NOT_INVOICE}"
        ),
        template=CREDITS_RECEIPT_TEMPLATE,
        context={
            "amount": amount,
            "credits": credits,
            "description": payment.description,
            "receipt_number": payment.receipt_number,
            "paid_on": paid_on,
            "method_detail": payment.method_detail,
            "lasts_until": lasts_until,
            "receipt_url": receipt_url,
            "receipt_not_invoice": RECEIPT_NOT_INVOICE,
            "prices_include_tax": PRICES_INCLUDE_TAX,
        },
        owner=payment,
    )


def send_credits_expiring_email(owner, lots) -> None:
    """
    "{n} credits expire on {date}": ``lots`` are one account's lots expiring
    soon (a pack, autopay or a grant), soonest first. The subject names the
    soonest day and what expires that day; the body adds the rest.
    """
    first_day = format_day(lots[0].expires_at)
    on_first_day = sum(
        lot.credits_remaining for lot in lots
        if format_day(lot.expires_at) == first_day
    )
    later = sum(lot.credits_remaining for lot in lots) - on_first_day
    last_day = format_day(lots[-1].expires_at)
    wallet_url = credits_wallet_url(owner)

    subject = f"{on_first_day:,} credits expire on {first_day}"
    more = (
        f" Another {later:,} expire by {last_day}." if later else ""
    )
    _send_billing(
        "credits_expiring",
        subject=subject,
        text_body=(
            f"{subject}.{more} Use them on a boost before then: credits "
            f"that expire are gone.\n\nUse them: {wallet_url}"
        ),
        template=CREDITS_EXPIRING_TEMPLATE,
        context={
            "credits": f"{on_first_day:,}",
            "first_day": first_day,
            "later": f"{later:,}" if later else "",
            "last_day": last_day,
            "wallet_url": wallet_url,
        },
        owner=owner,
    )
