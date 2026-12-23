from datetime import timedelta
from django.db import IntegrityError, transaction
from django.utils import timezone
from apps.notifications.models import Notification
from apps.notifications.services.deeplink_service import build_notification_url
from apps.accounts.models import User
from apps.organization.models import OrganizationMember
from apps.organization.permissions import OrgPermission, members_with_permission
from utils.background_jobs import enqueue

# A single recruitment can attract hundreds of applies; only one push per
# recruitment is sent within this window (extra rows are still saved so the
# in-app grouped notification keeps counting).
RECRUITMENT_APPLICATION_PUSH_WINDOW = timedelta(minutes=10)

# Copy for org-initiated application status changes, keyed by the new status.
# `verb` attaches to the org name ("{Org} selected you 🎉"); `body` attaches to
# "Your application for {title} …". Negative copy stays gentle. `reviewing` and
# `shortlisted` are silent (never notified), so they have no entry; `invited`
# and `rejected` are no longer settable but stay for historical rows.
# Shared with grouping_service so in-app + push text can't drift.
RECRUITMENT_STATUS_COPY = {
    # The applicant's own receipt, written when they apply (in-app only, no
    # push: they have just pressed the button). See ApplicationService.apply.
    "applied":         {"verb": "received your application", "body": "was sent"},
    "invited":         {"verb": "invited you to the trial",    "body": "has an invitation for you"},
    "trial_confirmed": {"verb": "confirmed you for the trial", "body": "— you're confirmed for the trial"},
    "not_shortlisted": {"verb": "reviewed your application",   "body": "wasn't called for this trial"},
    "selected":        {"verb": "selected you 🎉",             "body": "— you've been selected 🎉"},
    "not_selected":    {"verb": "reviewed your application",   "body": "wasn't selected this time"},
    "rejected":        {"verb": "reviewed your application",   "body": "was not selected this time"},
}
RECRUITMENT_STATUS_COPY_DEFAULT = {"verb": "updated your application", "body": "was updated"}

# Copy for shared-content messages, keyed by what was shared. Shared with
# grouping_service so in-app + push text can't drift.
MESSAGE_SHARE_NOUN = {
    "post": "a post",
    "recruitment": "a recruitment",
    # One noun for both profile kinds: "shared a profile with you" reads
    # naturally whether the card is a player or a club, and the recipient finds
    # out which the moment they open it.
    "user_profile": "a profile",
    "org_profile": "a profile",
}

# message_type → (shared_kind for the copy above, the FK holding the target).
# A mapping rather than a chain of ifs: four types is where an if/else stops
# being readable, and a fifth added without a matching entry here shows up as a
# generic "shared something" push instead of an AttributeError.
MESSAGE_SHARE_KINDS = {
    "shared_post": ("post", "shared_post_id"),
    "shared_recruitment": ("recruitment", "shared_recruitment_id"),
    "shared_user_profile": ("user_profile", "shared_profile_user_id"),
    "shared_org_profile": ("org_profile", "shared_profile_org_id"),
}

# Copy for an org's decision on a career entry, keyed by notification type.
# `verb` attaches to the org name ("{Org} verified your career entry"), `body`
# is the fallback line when the org gave no reason. Rejected copy stays gentle —
# the entry is not deleted, it just goes back to being the player's own claim.
# Shared with grouping_service so in-app + push text can't drift.
CAREER_DECISION_COPY = {
    "career_verified": {
        "verb": "verified your career entry ✅",
        "body": "is now verified on your profile",
    },
    "career_rejected": {
        "verb": "could not verify your career entry",
        "body": "is still shown as self-reported",
    },
}

# Copy for an org's decision on an achievement, keyed by notification type.
# Same shape and tone as CAREER_DECISION_COPY — a separate map rather than more
# keys in that one, so neither domain's copy can be changed by accident while
# editing the other. Rejected copy stays gentle for the same reason: the award is
# not deleted, it just goes back to being the owner's own claim.
# Shared with grouping_service so in-app + push text can't drift.
ACHIEVEMENT_DECISION_COPY = {
    "achievement_verified": {
        "verb": "verified your achievement ✅",
        "body": "is now verified on your profile",
    },
    "achievement_rejected": {
        "verb": "could not verify your achievement",
        "body": "is still shown as self-reported",
    },
}

# The ONE piece of moderation copy the warned account ever sees. Generic on
# purpose (spec §2.5): it says a rule was broken, never which one, never who
# said so. A category name here would tell a harasser which report landed.
MODERATION_WARNING_BODY = (
    "Your content was found to violate Goatza's community guidelines."
)

# Titles for a held post / highlight that could not be published, keyed by
# PendingPublication.target. The body is the failure's own sentence. Shared
# with grouping_service so in-app + push text can't drift.
PUBLICATION_FAILED_TITLES = {
    "post": "Your post couldn't be published",
    "highlight": "Your highlight couldn't be added",
}

# Trial alerts. The digest names at most this many trials in `data`; `count`
# is still the real total.
TRIAL_DIGEST_MAX_IDS = 10


def trial_reasons_line(reasons) -> str:
    """
    "Striker · 12 km · U17", "Remote · U17": why a trial matched, pre-rendered
    into the trial_match row so the push and the list never re-derive it.
    Missing parts are left out; with nothing else to say it names the sport.
    """
    reasons = reasons or {}
    parts = []
    positions = [p for p in (reasons.get("positions") or []) if p]
    if positions:
        parts.append(", ".join(positions))
    if reasons.get("is_remote"):
        parts.append("Remote")
    elif reasons.get("distance_km") is not None:
        parts.append(f"{reasons['distance_km']} km")
    if reasons.get("age_category"):
        parts.append(reasons["age_category"])
    if not parts and reasons.get("sport"):
        parts.append(reasons["sport"])
    return " · ".join(parts)


def trial_match_copy(data, club_name) -> tuple:
    """(title, body) for a trial_match, from `data` and the club's name.
    Shared with grouping_service so in-app + push text can't drift."""
    recruitment_title = data.get("recruitment_title", "") or "a trial"
    line = data.get("reasons_line", "")
    title = f"New trial for you — {recruitment_title}"
    body = f"{club_name} · {line}" if line else club_name
    return title, body


def promoted_trial_copy(data, club_name) -> tuple:
    """(title, body) for a promoted_trial: a boosted trial's one push. The
    word "Promoted" is ALWAYS in it (Plans rule 6: paid reach is labelled)."""
    recruitment_title = data.get("recruitment_title", "") or "a trial"
    line = data.get("reasons_line", "")
    title = f"Trial near you — {recruitment_title}"
    body = f"{club_name} · Promoted · {line}" if line else f"{club_name} · Promoted"
    return title, body


def _plural(count, one, many) -> str:
    return f"{count} {one if count == 1 else many}"


def boost_ended_copy(data) -> tuple:
    """(title, body) for a boost_ended, from `data` alone."""
    title = data.get("title", "") or "Your boost"
    reach = int(data.get("reach") or 0)
    taps = int(data.get("taps") or 0)
    return (
        "Your boost has ended",
        f"{title} · {_plural(reach, 'person', 'people')} reached · "
        f"{_plural(taps, 'tap', 'taps')}",
    )


BOOST_STOPPED_TITLE = "Your boost was stopped"


def boost_stopped_copy(data) -> tuple:
    """(title, body) for a boost_stopped, from `data` alone.

    The body names the boost first, "{title} · {reason} {n} credits are back
    in your wallet.", so a club with three boosts can tell which one. The
    credits sentence is left out when nothing came back. The body is held to
    the push length the other pushes use (``REMOVED_PUSH_BODY_MAX``): a long
    title is cut with "…", never the sentences. A row written without a
    `title` in `data` reads as it always did: the sentences alone.
    """
    reason = data.get("reason_sentence", "") or "This boost was stopped."
    refunded = int(data.get("refunded") or 0)
    if refunded > 0:
        verb = "is" if refunded == 1 else "are"
        sentences = (
            f"{reason} {_plural(refunded, 'credit', 'credits')} {verb} back "
            f"in your wallet."
        )
    else:
        sentences = reason
    title = (data.get("title") or "").strip()
    if not title:
        return BOOST_STOPPED_TITLE, sentences
    rest = f" · {sentences}"
    room = max(1, REMOVED_PUSH_BODY_MAX - len(rest))
    return BOOST_STOPPED_TITLE, f"{_truncate(title, room)}{rest}"


def boost_stopped_list_text(data) -> str:
    """The list row's text for a boost_stopped. With the boost's title it is
    the push body, which starts with the title; a row without one keeps the
    text it always had ("Your boost was stopped · {sentences}")."""
    title, body = boost_stopped_copy(data)
    if (data.get("title") or "").strip():
        return body
    return f"{title} · {body}"


def trial_digest_copy(data) -> tuple:
    """(title, body) for a trial_digest, from `data` alone. Shared with
    grouping_service so in-app + push text can't drift."""
    count = int(data.get("count") or 0)
    first_title = data.get("first_title", "")
    first_club = data.get("first_club", "")
    if count <= 1:
        return "A new trial matches you", f"{first_title} · {first_club}"
    return (
        f"{count} new trials match you",
        f"{first_title} — {first_club}, and {count - 1} more",
    )


def training_reminder_copy(data) -> tuple:
    """
    (title, body) for a training_reminder, from `data` alone. Shared with
    grouping_service so in-app + push text can't drift.
    """
    done = int(data.get("done") or 0)
    goal = int(data.get("goal") or 0)
    streak = int(data.get("streak_weeks") or 0)
    if done < goal:
        body = f"{done} of {goal} sessions this week."
    else:
        body = "Weekly goal done. Keep it going?"
    if streak >= 2:
        body = f"{body} {streak}-week streak."
    return "Time to train", body


def streak_at_risk_copy(data) -> tuple:
    """(title, body) for a streak_at_risk, from `data` alone."""
    streak = int(data.get("streak_weeks") or 0)
    return (
        f"Keep your {streak}-week streak",
        "Train or log a match today. The week ends tonight.",
    )


def match_result_reminder_copy(data) -> tuple:
    """(title, body) for a match_result_reminder, from `data` alone."""
    opponent = str(data.get("opponent_name") or "").strip()
    title = (
        f"How did it go vs {opponent}?" if opponent else "How did your match go?"
    )
    return title, "Add your result"


BADGE_TIER_LABELS = {"bronze": "Bronze", "silver": "Silver", "gold": "Gold"}


def badge_earned_copy(data) -> tuple:
    """
    (title, body) for a badge_earned, from `data` alone: "Badge earned" /
    "{name} · {Tier}". Shared with grouping_service (the list reads
    "{title} · {body}").
    """
    name = str(data.get("name") or "A badge")
    tier = str(data.get("tier") or "")
    label = BADGE_TIER_LABELS.get(tier, tier.capitalize())
    return "Badge earned", f"{name} · {label}" if label else name


# Organization-members notifications, whose copy is built from `data` alone.
ORG_MEMBER_TYPES = (
    Notification.Type.ORG_INVITE,
    Notification.Type.ORG_INVITE_ACCEPTED,
    Notification.Type.ORG_INVITE_DECLINED,
    Notification.Type.ORG_MEMBER_REMOVED,
    Notification.Type.ORG_ROLE_CHANGED,
    Notification.Type.ORG_OWNER_CHANGED,
)


def org_member_copy(notification_type, data) -> tuple:
    """
    ``(title, body)`` for one org-members notification. Shared with
    grouping_service so in-app + push text can't drift. Every name is read from
    ``data``: a person's name or an org's can change later, and what happened
    then is what the row should keep saying.
    """
    org = (data.get("organization") or {}).get("name") or "the organization"
    role = data.get("role_label", "")
    name = data.get("member_name", "")

    if notification_type == Notification.Type.ORG_INVITE:
        inviter = data.get("inviter_name") or "Someone"
        return f"{inviter} invited you to join {org}", f"as {role}"

    if notification_type == Notification.Type.ORG_INVITE_ACCEPTED:
        return f"{name} joined {org}", f"as {role}"

    if notification_type == Notification.Type.ORG_INVITE_DECLINED:
        return f"{name} declined your invite to join {org}", "Tap to view members"

    if notification_type == Notification.Type.ORG_MEMBER_REMOVED:
        return f"You were removed from {org}", "You no longer have access"

    if notification_type == Notification.Type.ORG_ROLE_CHANGED:
        return f"You're now {role} at {org}", "Tap to view members"

    if notification_type == Notification.Type.ORG_OWNER_CHANGED:
        return (
            f"{data.get('actor_name', '')} removed {name} as owner of {org}",
            "Tap to view members",
        )

    return "Goatza", "Tap to view"


# Squads notifications, whose copy is built from `data` alone.
SQUAD_TYPES = (
    Notification.Type.SQUAD_JOIN_REQUEST,
    Notification.Type.SQUAD_INVITE,
    Notification.Type.SQUAD_REQUEST_APPROVED,
    Notification.Type.SQUAD_REQUEST_DECLINED,
    Notification.Type.SQUAD_INVITE_ACCEPTED,
    Notification.Type.SQUAD_MEMBER_REMOVED,
    Notification.Type.SQUAD_MEMBER_MOVED,
)


def squad_copy(notification_type, data, others_count=0) -> tuple:
    """
    ``(title, body)`` for one squads notification. Shared with grouping_service
    so in-app + push text can't drift, and read from ``data`` alone for the
    same reason as ``org_member_copy``: names change, history should not.

    ``others_count`` is for the grouped join-request row only: how many MORE
    players asked. Every squad row's actor is the club, so the grouping
    service counts the players from ``data``, not from the actors.
    """
    data = data or {}
    org = (data.get("organization") or {}).get("name") or "The club"
    squad = (data.get("squad") or {}).get("name") or "the squad"
    player = data.get("player_name") or "A player"

    if notification_type == Notification.Type.SQUAD_JOIN_REQUEST:
        if others_count > 0:
            return (
                f"{player} and {others_count} others asked to join {squad}",
                "Review requests",
            )
        return f"{player} asked to join {squad}", "Review requests"

    if notification_type == Notification.Type.SQUAD_INVITE:
        return (
            f"{org} invited you to join {squad}",
            f"Accepting adds {squad} to your profile as verified.",
        )

    if notification_type == Notification.Type.SQUAD_REQUEST_APPROVED:
        return f"You're in! {org} approved you for {squad}.", "Tap to view"

    if notification_type == Notification.Type.SQUAD_REQUEST_DECLINED:
        return (
            f"Your request to join {squad} wasn't accepted this time.",
            "Tap to view",
        )

    if notification_type == Notification.Type.SQUAD_INVITE_ACCEPTED:
        return f"{player} joined {squad}.", "Tap to view"

    if notification_type == Notification.Type.SQUAD_MEMBER_REMOVED:
        return f"You're no longer listed in {squad} at {org}.", "Tap to view"

    if notification_type == Notification.Type.SQUAD_MEMBER_MOVED:
        to_squad = (data.get("to_squad") or {}).get("name") or "another squad"
        return f"{org} moved you to {to_squad}.", "Tap to view"

    return "Goatza", "Tap to view"


def enquiry_copy(data) -> tuple:
    """
    ``(title, body)`` for an enquiry_received row — "New enquiry" /
    "Aarav, 9 · U12 Football". From ``data`` alone, like squad_copy. Never a
    phone number or the parent's message: those stay in the inbox.
    """
    data = data or {}
    name = data.get("player_first_name") or "Someone"
    age = data.get("player_age")
    program = data.get("program_name") or "General enquiry"
    who = f"{name}, {age}" if age else name
    return "New enquiry", f"{who} · {program}"


def enquiry_follow_up_copy(data) -> tuple:
    """
    ``(title, body)`` for an enquiry_follow_up row — "Follow up: Aarav Menon" /
    "U12 Football · you asked to be reminded". From ``data`` alone, shared
    with grouping_service so the push and the list can't drift. Never a phone
    number or an age.
    """
    data = data or {}
    name = data.get("player_name") or "an enquiry"
    program = data.get("program_name") or "Enquiry"
    return f"Follow up: {name}", f"{program} · you asked to be reminded"


def _org_data(organization) -> dict:
    """The org as a notification's `data` carries it: what the card renders."""
    profile = getattr(organization, "profile", None)
    return {
        "id": str(organization.id),
        "name": organization.name,
        "username": organization.username,
        "logo": getattr(profile, "logo", "") or "",
    }


def _person_name(user) -> str:
    profile = getattr(user, "profile", None)
    return getattr(profile, "name", "") or user.username or ""


def _squad_data(squad, **extra) -> dict:
    """
    What every squads notification carries: the squad, the club, and the
    type's own extras. Never a birthdate, never the club's private notes.
    """
    return {
        "squad": {"id": str(squad.id), "name": squad.name},
        "organization": _org_data(squad.organization),
        **extra,
    }


def _role_label(role) -> str:
    return OrganizationMember.Role(role).label


# A removal push carries the club's note (up to 500 chars). Lock screens show
# two or three lines, so the body is cut at a word boundary and the full note
# waits on the Applied card.
REMOVED_PUSH_BODY_MAX = 140


def _truncate(text, limit):
    """`text` cut to `limit` characters at a word boundary, with an ellipsis."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:—-")
    return f"{cut}…"


def _reporting_line(application, session):
    """"Sat 11 Oct · 9:00 am · Corporation Stadium" — the push's whole point.

    Reporting TIME prefers the applicant's age group over the session's start:
    a U15 group told to report at 8:00 for a 9:00 trial needs the 8:00. The
    venue falls back to the recruitment's, the same resolution the API does.
    """
    from utils.transactional_emails import format_date

    recruitment = application.recruitment
    group = application.age_category

    parts = [format_date(session.starts_at)]

    reporting = getattr(group, "reporting_time", None) or session.start_time
    if reporting:
        hour = reporting.hour
        suffix = "am" if hour < 12 else "pm"
        display = 12 if hour % 12 == 0 else hour % 12
        parts.append(f"{display}:{reporting.minute:02d} {suffix}")

    venue = (
        (session.venue_name or "").strip()
        or (recruitment.venue_name or "").strip()
        or (session.city or "").strip()
        or (recruitment.city or "").strip()
    )
    if venue:
        parts.append(venue)

    return " · ".join(parts)


def _resolve_actor_display(notification: "Notification"):
    """
    Return (name, username, avatar) for whichever actor
    (user or org) triggered the notification.
    """
    # PLATFORM notification (moderation warning): no actor in either column.
    # Goatza is the sender, so that is the name the client renders.
    if notification.actor_user_id is None and notification.actor_org_id is None:
        return "Goatza", "", ""

    if notification.actor_user:
        actor = notification.actor_user
        profile = getattr(actor, "profile", None)
        name = profile.name if profile else (actor.username or str(actor.id))
        avatar = profile.profile_photo if profile else ""
        username = actor.username or ""
    else:
        actor = notification.actor_org
        profile = getattr(actor, "profile", None)   # OrganizationProfile
        name = actor.name or actor.username
        avatar = profile.logo if profile else ""
        username = actor.username or ""

    return name, username, avatar


def get_org_alert_recipients(organization) -> list:
    """
    The people who receive an organization's pushes: its members with the
    org.receive_alerts permission.

    Exported because messaging fans ordinary chat pushes out to an org
    participant the same way — an org has no device of its own, only members.
    """
    if organization is None:
        return []

    member_user_ids = members_with_permission(
        organization, OrgPermission.ORG_RECEIVE_ALERTS
    ).values_list("user_id", flat=True)

    return list(User.objects.filter(id__in=member_user_ids, is_active=True))


def _get_recipient_users(notification: "Notification") -> list:
    """
    Return a list of User objects that should receive the push.
    - recipient_user  → [recipient_user]
    - recipient_org   → members with the org.receive_alerts permission
    Returns [] if nobody to notify.
    """
    if notification.recipient_user:
        return [notification.recipient_user]

    if notification.recipient_org:
        return get_org_alert_recipients(notification.recipient_org)

    return []


def build_notification_payload(notification: "Notification") -> dict:
    """
    Build the FCM / websocket payload for any actor type.
    """
    actor_name, actor_username, actor_avatar = _resolve_actor_display(notification)

    title = "Goatza"
    body = "Tap to view"

    if notification.type == Notification.Type.LIKE:
        title = f"{actor_name} liked your post"
        body = "Tap to view"

    elif notification.type == Notification.Type.COMMENT:
        comment_text = getattr(notification.comment, "comment", "")   # field is `comment`, not `content`
        short_comment = (
            comment_text[:60] + "..." if len(comment_text) > 60 else comment_text
        )
        if notification.group_key and notification.group_key.startswith("reply:"):
            title = f"{actor_name} replied to your comment"
        else:
            title = f"{actor_name} commented on your post"
        body = short_comment or "Tap to view"

    elif notification.type == Notification.Type.MENTION:
        post_text = getattr(notification.post, "content", "") or ""
        short_text = post_text[:60] + "..." if len(post_text) > 60 else post_text
        title = f"{actor_name} mentioned you in a post"
        body = short_text or "Tap to view"

    elif notification.type == Notification.Type.FOLLOW:
        title = f"{actor_name} started following you"
        body = "Tap to view profile"

    elif notification.type == Notification.Type.FOLLOW_BACK:
        title = f"{actor_name} followed you back"
        body = "Tap to view profile"

    elif notification.type == Notification.Type.RECRUITMENT_APPLICATION:
        recruitment_title = notification.data.get(
            "recruitment_title", "your recruitment"
        )
        title = f"{actor_name} applied to {recruitment_title}"
        body = "Tap to view applicants"

    elif notification.type == Notification.Type.MESSAGE:
        shared_kind = notification.data.get("shared_kind", "")
        noun = MESSAGE_SHARE_NOUN.get(shared_kind, "something")
        title = f"{actor_name} shared {noun} with you"
        # The note is the sender's own caption — safe to surface, and it's what
        # makes the push worth opening. Falls back to a generic nudge.
        body = notification.data.get("note", "") or "Tap to view"

    elif notification.type == Notification.Type.RECRUITMENT_APPLICATION_STATUS:
        to_status = notification.data.get("to_status", "")
        recruitment_title = getattr(
            notification.recruitment, "title", "your recruitment"
        )
        copy = RECRUITMENT_STATUS_COPY.get(
            to_status, RECRUITMENT_STATUS_COPY_DEFAULT
        )
        title = f"{actor_name} {copy['verb']}"
        body = f"Your application for {recruitment_title} {copy['body']}"

    elif notification.type == Notification.Type.RECRUITMENT_ANNOUNCEMENT:
        # The org's own words are the push. An announcement that says "venue
        # moved to Corporation Stadium" is worth opening; "You have a new
        # announcement" is not, and the title is already capped at 120 chars.
        title = notification.data.get("announcement_title", "") or (
            f"An update from {actor_name}"
        )
        recruitment_title = getattr(
            notification.recruitment, "title", "a recruitment"
        )
        body = f"{actor_name} · {recruitment_title}"

    elif notification.type == Notification.Type.RECRUITMENT_REMOVED:
        # The club's own reason is the push — "the ground isn't available"
        # is the sentence the player needs. Read from `data`: the recruitment
        # row is soft-deleted and nothing here should depend on it.
        recruitment_title = notification.data.get(
            "recruitment_title", "a recruitment"
        )
        note = notification.data.get("note", "")
        title = f"{actor_name} removed a recruitment"
        body = _truncate(
            f"{recruitment_title}: {note}" if note else recruitment_title,
            REMOVED_PUSH_BODY_MAX,
        )

    elif notification.type == Notification.Type.TRIAL_REMINDER:
        recruitment_title = notification.data.get("recruitment_title", "")
        reporting = notification.data.get("reporting_line", "")
        title = f"Your trial is tomorrow — {recruitment_title}"
        # The reporting time and venue ARE the reminder. A body that says
        # "tap to view" wastes the one line that could have told them
        # where to be.
        body = reporting or f"{actor_name} · tap for your pass"

    elif notification.type == Notification.Type.TRIAL_MATCH:
        title, body = trial_match_copy(notification.data, actor_name)

    elif notification.type == Notification.Type.TRIAL_DIGEST:
        title, body = trial_digest_copy(notification.data)

    elif notification.type == Notification.Type.TRAINING_REMINDER:
        title, body = training_reminder_copy(notification.data)

    elif notification.type == Notification.Type.STREAK_AT_RISK:
        title, body = streak_at_risk_copy(notification.data)

    elif notification.type == Notification.Type.MATCH_RESULT_REMINDER:
        title, body = match_result_reminder_copy(notification.data)

    elif notification.type == Notification.Type.BADGE_EARNED:
        # Never pushed (in-app only); here so a payload built for it reads right.
        title, body = badge_earned_copy(notification.data)

    elif notification.type == Notification.Type.PROMOTED_TRIAL:
        title, body = promoted_trial_copy(notification.data, actor_name)

    elif notification.type == Notification.Type.BOOST_ENDED:
        title, body = boost_ended_copy(notification.data)

    elif notification.type == Notification.Type.BOOST_STOPPED:
        title, body = boost_stopped_copy(notification.data)

    elif notification.type == Notification.Type.CAREER_VERIFICATION_REQUEST:
        entry_title = notification.data.get("entry_title", "a career entry")
        title = f"{actor_name} listed you on their career"
        body = f"{entry_title} — tap to verify or reject"

    elif notification.type == Notification.Type.ACHIEVEMENT_VERIFICATION_REQUEST:
        achievement_title = notification.data.get(
            "achievement_title", "an achievement"
        )
        title = f"{actor_name} credited you with an achievement"
        body = f"{achievement_title} — tap to verify or reject"

    elif notification.type == Notification.Type.CAREER_ADD_PROMPT:
        recruitment_title = getattr(
            notification.recruitment, "title", "a recruitment"
        )
        # Deliberately different from the "selected you 🎉" status push that
        # goes out with it: that one announces the result, this one is the
        # call to action.
        title = f"Add {actor_name} to your career"
        body = f"You were selected for {recruitment_title} — add it to your profile"

    elif notification.type in (
        Notification.Type.CAREER_VERIFIED,
        Notification.Type.CAREER_REJECTED,
    ):
        entry_title = notification.data.get("entry_title", "Your career entry")
        copy = CAREER_DECISION_COPY[notification.type]
        # The org's own words when they gave a reason, the stock line otherwise.
        reason = notification.data.get("reason", "")
        title = f"{actor_name} {copy['verb']}"
        body = reason or f"{entry_title} {copy['body']}"

    elif notification.type in (
        Notification.Type.ACHIEVEMENT_VERIFIED,
        Notification.Type.ACHIEVEMENT_REJECTED,
    ):
        achievement_title = notification.data.get(
            "achievement_title", "Your achievement"
        )
        copy = ACHIEVEMENT_DECISION_COPY[notification.type]
        # The org's own words when they gave a reason, the stock line otherwise.
        reason = notification.data.get("reason", "")
        title = f"{actor_name} {copy['verb']}"
        body = reason or f"{achievement_title} {copy['body']}"

    elif notification.type == Notification.Type.MODERATION_WARNING:
        # Fixed copy. It deliberately does NOT name the category, the reporter
        # or the moderator: the account is told what happened to their content,
        # not who objected or on what grounds, because either detail turns a
        # warning into a lead for retaliation.
        title = "Community guidelines"
        body = MODERATION_WARNING_BODY

    elif notification.type == Notification.Type.PUBLICATION_FAILED:
        # The failure's own sentence ("This video is longer than 5 minutes —
        # trim it and try again") is the body: it is the one line that tells
        # the author what to do next.
        title = PUBLICATION_FAILED_TITLES.get(
            notification.data.get("target"), PUBLICATION_FAILED_TITLES["post"]
        )
        body = notification.data.get("error_message", "") or "Tap to view"

    elif notification.type in ORG_MEMBER_TYPES:
        title, body = org_member_copy(notification.type, notification.data)

    elif notification.type in SQUAD_TYPES:
        title, body = squad_copy(notification.type, notification.data)

    elif notification.type == Notification.Type.ENQUIRY_RECEIVED:
        title, body = enquiry_copy(notification.data)

    elif notification.type == Notification.Type.ENQUIRY_FOLLOW_UP:
        title, body = enquiry_follow_up_copy(notification.data)

    return {
        "type": notification.type,
        "notification_id": str(notification.id),

        # actor
        "actor_name": actor_name,
        "actor_username": actor_username,
        "actor_avatar": actor_avatar,
        "actor_initials": actor_name[:2].upper() if actor_name else "??",
        "actor_type": "organization" if notification.actor_org_id else "user",

        # recipient — the client needs the route space, not just the id: the
        # same push can reach a person as themselves or as one of their clubs,
        # and the two open different screens.
        "recipient_type": "organization" if notification.recipient_org_id else "user",
        "recipient_org_id": str(notification.recipient_org_id or ""),

        # target
        "target_id": str(notification.post_id or ""),
        # recruitment deep-link id (empty for non-recruitment types)
        "recruitment_id": str(notification.recruitment_id or ""),

        # push content
        "title": title,
        "body": body,
        # The only URL any channel uses. The client navigates to it verbatim —
        # nothing downstream re-derives a path from `type` + ids.
        "url": build_notification_url(notification),

        # grouping
        "group_key": notification.group_key or "",
    }


def _dispatch(notification: "Notification") -> None:
    """
    Hand the push for `notification` to the worker.

    This used to build the payload and call FCMService right here, on the
    request thread: one HTTPS round trip to Firebase per recipient, inside the
    request that created the row. ``notifications.push`` does the same work
    outside it. The in-app row is already committed by then, so a broker or FCM
    that is down costs the push and never the notification.

    An ID, NOT THE INSTANCE: the serializer is JSON (CLAUDE.md, "Background
    jobs") and the task reloads the row with the related columns the payload
    needs.

    ``enqueue`` defaults to ``on_commit=True``, which is what makes one line
    correct at every call site. Some of the callers below create the row inside
    ``transaction.atomic()``; others are themselves already running inside an
    ``on_commit`` callback. Deferred, the first group cannot hand the worker an
    id for a row it would not find; and because Django executes the callback
    immediately when no transaction is open — which is the case while commit
    hooks are running — the second group still dispatches at once. So DO NOT
    ADD ANOTHER ``transaction.on_commit`` around this: it would not be wrong,
    it would be a second hop that reads as if the deferral mattered twice.
    """
    # Imported here, not at module scope: apps/notifications/tasks.py imports
    # this module for the two helpers the task calls, so a top-level import
    # would be a cycle. After the first call this is a sys.modules lookup.
    from apps.notifications.tasks import push_notification

    enqueue(push_notification, (str(notification.id),))


# ─────────────────────────────────────────────
# SERVICE
# ─────────────────────────────────────────────

class NotificationService:

    @staticmethod
    def _actor_kwargs(actor_user=None, actor_org=None) -> dict:
        return {"actor_user": actor_user, "actor_org": actor_org}

    @staticmethod
    def _recipient_kwargs(recipient_user=None, recipient_org=None) -> dict:
        return {"recipient_user": recipient_user, "recipient_org": recipient_org}

    # ──────────────────────────────────────────
    # FOLLOW
    # ──────────────────────────────────────────
    @staticmethod
    def follow(
        actor_user=None, actor_org=None,
        target_user=None, target_org=None,
    ):
        """
        Notify the follow target. Deduplicated per actor→target pair.
        Supports all four combinations: user→user, user→org, org→user, org→org.
        """
        actor_id = actor_user.id if actor_user else f"org_{actor_org.id}"
        target_id = target_user.id if target_user else f"org_{target_org.id}"
        dedup_key = f"follow:{actor_id}:{target_id}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        notification = Notification.objects.create(
            type=Notification.Type.FOLLOW,
            dedup_key=dedup_key,
            group_key=dedup_key,
            **NotificationService._actor_kwargs(actor_user, actor_org),
            **NotificationService._recipient_kwargs(target_user, target_org),
        )
        _dispatch(notification)

    @staticmethod
    def follow_back(
        actor_user=None, actor_org=None,
        target_user=None, target_org=None,
    ):
        """
        Notify the original follower that the target followed back.
        Deduplicated per actor→target pair.
        """
        actor_id = actor_user.id if actor_user else f"org_{actor_org.id}"
        target_id = target_user.id if target_user else f"org_{target_org.id}"
        dedup_key = f"follow_back:{actor_id}:{target_id}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        notification = Notification.objects.create(
            type=Notification.Type.FOLLOW_BACK,
            dedup_key=dedup_key,
            group_key=dedup_key,
            **NotificationService._actor_kwargs(actor_user, actor_org),
            **NotificationService._recipient_kwargs(target_user, target_org),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # LIKE
    # ──────────────────────────────────────────
    @staticmethod
    def like(actor_user=None, actor_org=None, post=None):
        """
        Notify the post author when someone likes their post.
        Skips self-likes for both user and org actors.
        """
        # Self-like guard — covers all four actor/author combos
        if actor_user and post.author_user_id == actor_user.id:
            return
        if actor_org and post.author_org_id == actor_org.id:
            return

        notification = Notification.objects.create(
            type=Notification.Type.LIKE,
            group_key=f"like:post:{post.id}",
            post=post,
            data={"post_id": str(post.id)},
            **NotificationService._actor_kwargs(actor_user, actor_org),
            **NotificationService._recipient_kwargs(post.author_user, post.author_org),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # COMMENT
    # ──────────────────────────────────────────
    @staticmethod
    def comment(actor_user=None, actor_org=None, comment=None):
        """
        Notify:
          1. The post author (unless they are the commenter).
          2. The reply target's author if this is a reply (unless already notified).

        Works for all combinations of user/org actor and user/org post author.
        """
        post = comment.post
        notified_recipient_ids: set[str] = set()  # tracks "user:{id}" / "org:{id}" keys

        def _already_notified(user=None, org=None) -> bool:
            key = f"user:{user.id}" if user else f"org:{org.id}"
            if key in notified_recipient_ids:
                return True
            notified_recipient_ids.add(key)
            return False

        def _is_self(user=None, org=None) -> bool:
            """True when the recipient IS the actor (don't self-notify)."""
            if actor_user and user and actor_user.id == user.id:
                return True
            if actor_org and org and actor_org.id == org.id:
                return True
            return False

        # ── 1. POST OWNER ────────────────────────────────────────────────
        post_owner_user = post.author_user
        post_owner_org = post.author_org

        if not _is_self(post_owner_user, post_owner_org):
            notification = Notification.objects.create(
                type=Notification.Type.COMMENT,
                group_key=f"comment:post:{post.id}",
                post=post,
                comment=comment,
                **NotificationService._actor_kwargs(actor_user, actor_org),
                **NotificationService._recipient_kwargs(post_owner_user, post_owner_org),
            )
            _dispatch(notification)
            _already_notified(post_owner_user, post_owner_org)   # mark as done

        # ── 2. REPLY TARGET ──────────────────────────────────────────────
        if comment.reply_to:
            reply_target_user = comment.reply_to.user
            reply_target_org = comment.reply_to.organization

            if (
                not _is_self(reply_target_user, reply_target_org)
                and not _already_notified(reply_target_user, reply_target_org)
            ):
                notification = Notification.objects.create(
                    type=Notification.Type.COMMENT,
                    group_key=f"reply:comment:{comment.reply_to.id}",
                    post=post,
                    comment=comment,
                    **NotificationService._actor_kwargs(actor_user, actor_org),
                    **NotificationService._recipient_kwargs(
                        reply_target_user, reply_target_org
                    ),
                )
                _dispatch(notification)

    # ──────────────────────────────────────────
    # MENTION
    # ──────────────────────────────────────────
    @staticmethod
    def mention(
        actor_user=None, actor_org=None, post=None,
        mentioned_user=None, mentioned_org=None,
    ):
        """
        Notify a user or org that the post's author named them in the body.

        Works for all four actor/target combinations. Callers pass only the
        NEWLY added mentions (see post_content_service.sync_post_content), so
        editing a post never re-notifies someone who was already tagged.

        Deduplicated per (post, target): a mention can't repeat within a post —
        the unique constraints on PostMention guarantee it — so this only ever
        guards against a retried write, never a legitimate second mention.
        """
        if post is None:
            return

        def _is_self() -> bool:
            """True when the mention target IS the author actor."""
            if actor_user and mentioned_user and actor_user.id == mentioned_user.id:
                return True
            if actor_org and mentioned_org and actor_org.id == mentioned_org.id:
                return True
            return False

        if _is_self():
            return

        target_key = (
            f"user:{mentioned_user.id}" if mentioned_user
            else f"org:{mentioned_org.id}"
        )
        dedup_key = f"mention:{post.id}:{target_key}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        notification = Notification.objects.create(
            type=Notification.Type.MENTION,
            # One post mentions one target at most once, so this group can
            # never hold more than a single row for a given recipient — it
            # exists to keep the grouped list's keying uniform, not to count.
            group_key=f"mention:post:{post.id}",
            dedup_key=dedup_key,
            post=post,
            data={"post_id": str(post.id)},
            **NotificationService._actor_kwargs(actor_user, actor_org),
            **NotificationService._recipient_kwargs(mentioned_user, mentioned_org),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # MESSAGE SHARE
    # ──────────────────────────────────────────
    @staticmethod
    def message_share(
        message,
        recipient_user=None,
        recipient_org=None,
    ):
        """
        Notify the other side of a conversation that content was shared with
        them.

        Grouped per conversation, so a burst of shares into one thread collapses
        into a single "X shared 3 things with you" entry rather than three.
        Deduplicated per message, so a retried send can never double-notify.

        Unlike recruitment applies there is no push throttle: a share is a
        deliberate 1:1 message, and every message pushes today (see
        MessageService._trigger_push). Grouping only affects the in-app list.
        """
        conversation_id = message.conversation_id
        dedup_key = f"message_share:{message.id}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        shared_kind, shared_id_attr = MESSAGE_SHARE_KINDS.get(
            message.message_type, ("", None)
        )
        shared_id = (
            getattr(message, shared_id_attr, None) if shared_id_attr else None
        )

        notification = Notification.objects.create(
            type=Notification.Type.MESSAGE,
            group_key=f"message_share:conversation:{conversation_id}",
            dedup_key=dedup_key,
            # Deliberately NOT setting the post/recruitment FK. The grouped
            # notification list renders those with PostMiniSerializer, which
            # applies no visibility check — safe for likes/comments (the
            # recipient IS the author) but not here, where the recipient may
            # not be allowed to see what was shared. The same reasoning covers
            # the two profile FKs: the notification only says "X shared
            # something"; the visibility-checked preview lives on the message.
            # Ids stay in `data` for deep-linking.
            data={
                "conversation_id": str(conversation_id),
                "message_id": str(message.id),
                "shared_kind": shared_kind,
                "shared_id": str(shared_id) if shared_id else "",
                "note": message.content[:120],
            },
            **NotificationService._actor_kwargs(
                message.sender_user, message.sender_org
            ),
            **NotificationService._recipient_kwargs(
                recipient_user, recipient_org
            ),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # RECRUITMENT APPLICATION
    # ──────────────────────────────────────────
    @staticmethod
    def recruitment_application(actor_user, recruitment):
        """
        Notify the owning org that a player applied to a recruitment.

        In-app rows are grouped per recruitment (group_key) so many applies
        collapse into one "X, Y and N others applied to …" entry. Push is
        throttled: only the first apply within a 10-minute window pushes —
        later applies still save a row (for the grouped count) but skip the
        push, so a popular recruitment can't storm the org's devices.
        """
        recipient_org = recruitment.organization
        group_key = f"application:recruitment:{recruitment.id}"
        dedup_key = f"application:{actor_user.id}:{recruitment.id}"

        # Idempotent — re-apply is blocked upstream, but never double-notify.
        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        # Decide the push BEFORE inserting this row: was there already a row for
        # this recruitment in the throttle window? (This row is always saved.)
        window_start = timezone.now() - RECRUITMENT_APPLICATION_PUSH_WINDOW
        recently_pushed = (
            Notification.objects
            .filter(group_key=group_key, created_at__gte=window_start)
            .exists()
        )

        notification = Notification.objects.create(
            type=Notification.Type.RECRUITMENT_APPLICATION,
            group_key=group_key,
            dedup_key=dedup_key,
            recruitment=recruitment,
            data={
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
            },
            **NotificationService._actor_kwargs(actor_user=actor_user),
            **NotificationService._recipient_kwargs(recipient_org=recipient_org),
        )

        if not recently_pushed:
            _dispatch(notification)

    # ──────────────────────────────────────────
    # RECRUITMENT APPLICATION STATUS (org → applicant)
    # ──────────────────────────────────────────
    @staticmethod
    def recruitment_application_status(
        actor_org, recipient_user, recruitment, to_status, application_id,
        push=True, dedup_key="",
    ):
        """
        Notify the applicant that the org changed their application status.

        One notification per change (no dedup) — flip a status twice and the
        player gets two rows. group_key is left empty so grouping renders each
        as its own entry (ungrouped).

        ``push=False`` writes the in-app row only, the same switch
        ``recruitment_announcement`` has. ``dedup_key`` makes the call
        idempotent: a row already carrying it means nothing is written. Both
        exist for the applicant's "application sent" receipt (to_status
        "applied"), which must not buzz the phone of someone who just pressed
        Apply, and must not repeat on a re-apply.
        """
        if dedup_key and Notification.objects.filter(dedup_key=dedup_key).exists():
            return None

        extra = {"dedup_key": dedup_key} if dedup_key else {}
        notification = Notification.objects.create(
            type=Notification.Type.RECRUITMENT_APPLICATION_STATUS,
            recruitment=recruitment,
            data={
                "application_id": str(application_id),
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "to_status": to_status,
            },
            **extra,
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        if push:
            _dispatch(notification)
        return notification

    # ──────────────────────────────────────────
    # RECRUITMENT ANNOUNCEMENT (org → the people on a posting)
    # ──────────────────────────────────────────
    @staticmethod
    def recruitment_announcement(
        actor_org, recipient_user, recruitment, announcement, push=True
    ):
        """
        Deliver one announcement to one recipient.

        Called ONLY from the announcement outbox drain
        (``manage.py dispatch_announcements``), never from a request: the
        whole point of the outbox is that sending to 340 people does not
        happen on a web dyno. See AnnouncementDelivery's docstring.

        No dedup key. The outbox's unique constraint already guarantees one
        delivery row per (announcement, application, channel), and a SENT row
        is never re-sent — so idempotency lives there, where it can also
        survive a crashed drain, rather than in a second mechanism here.

        Ungrouped (no group_key): an announcement is a singular event with the
        org's own words in it, and collapsing two of them into "2 updates"
        would hide the one that says the venue moved.

        ``push=False`` writes the in-app row and skips the push. The drain
        passes it when the same announcement already reached this player as a
        Goatza MESSAGE, which produced its own push: the player still wants
        the update in their notifications list, but one thing the org said
        should not buzz the phone twice.
        """
        notification = Notification.objects.create(
            type=Notification.Type.RECRUITMENT_ANNOUNCEMENT,
            recruitment=recruitment,
            data={
                "announcement_id": str(announcement.id),
                "announcement_title": announcement.title,
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        if push:
            _dispatch(notification)

    # ──────────────────────────────────────────
    # RECRUITMENT REMOVED (org deleted a posting → people still waiting on it)
    # ──────────────────────────────────────────
    @staticmethod
    def recruitment_removed(actor_org, recipient_user, recruitment, note):
        """
        Tell one still-in-play applicant the club deleted the recruitment.

        Called ONLY from the ``recruitments.notify_removed`` task, which runs
        once per delete (``acks_late=False``) — so, like an announcement, no
        dedup key here.

        Title and note go into ``data``, not just the FK: the recruitment is
        soft-deleted, and the in-app row and the push must still read right
        without anything loading the dead listing.

        Ungrouped: it is a one-off with the club's own reason in it.
        """
        notification = Notification.objects.create(
            type=Notification.Type.RECRUITMENT_REMOVED,
            recruitment=recruitment,
            data={
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "note": note,
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # CAREER ADD PROMPT (org selection → player)
    # ──────────────────────────────────────────
    # TRIAL REMINDER (the evening before)
    @staticmethod
    def trial_reminder(
        actor_org, recipient_user, recruitment, application, session
    ):
        """
        Tell a confirmed player their trial is tomorrow.

        Called ONLY from ``manage.py send_trial_reminders``. Its idempotency
        is that command's ``trial_reminder_sent_at`` stamp, NOT a dedup key
        here: the stamp also has to survive the date MOVING, which clears it
        so the new date earns a new reminder. A dedup key would block exactly
        that.

        Ungrouped: there is one of these per trial, and it is the one
        notification the player must not miss.
        """
        notification = Notification.objects.create(
            type=Notification.Type.TRIAL_REMINDER,
            recruitment=recruitment,
            data={
                "application_id": str(application.id),
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "session_id": str(session.id),
                # Pre-rendered: the push is built from `data` alone and must
                # not go back to the database for a venue.
                "reporting_line": _reporting_line(application, session),
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(
                recipient_user=recipient_user
            ),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # TRIAL ALERTS (a new trial that fits → player)
    # ──────────────────────────────────────────
    @staticmethod
    def _create_once(dedup_key, **fields):
        """
        Create a deduplicated row, or None when one with this key exists.
        The insert runs in its own savepoint so a lost race on the unique
        ``dedup_key`` is a quiet None, not a broken transaction.
        """
        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return None
        try:
            with transaction.atomic():
                return Notification.objects.create(dedup_key=dedup_key, **fields)
        except IntegrityError:
            return None

    @staticmethod
    def training_reminder(user, *, done, goal, streak_weeks, local_date):
        """
        The player's own training reminder (apps/training reminder_jobs).
        NO ACTOR: Goatza is speaking. One per player per LOCAL day (the dedup
        key): the job claims the settings row first, this is the belt.
        """
        notification = NotificationService._create_once(
            f"training_reminder:{user.id}:{local_date.isoformat()}",
            type=Notification.Type.TRAINING_REMINDER,
            data={"done": done, "goal": goal, "streak_weeks": streak_weeks},
            **NotificationService._recipient_kwargs(recipient_user=user),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def streak_at_risk(user, *, streak_weeks, week_monday):
        """
        Sunday evening's nudge for a streak with nothing this week yet. NO
        ACTOR. One per player per ISO week (the dedup key, by its Monday), so
        a second hourly run in the same hour is a no-op.
        """
        notification = NotificationService._create_once(
            f"streak_at_risk:{user.id}:{week_monday.isoformat()}",
            type=Notification.Type.STREAK_AT_RISK,
            data={"streak_weeks": streak_weeks},
            **NotificationService._recipient_kwargs(recipient_user=user),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def match_result_reminder(user, entry):
        """
        "How did it go vs {opponent}?", in-app and push. NO ACTOR. Called ONLY
        by matches.send_result_reminders, inside the transaction that stamps
        ``result_reminder_sent_at``: that stamp is the idempotency, NOT a dedup
        key here, because a fixture moved to a later day earns another one (the
        trial_reminder reasoning).
        """
        notification = Notification.objects.create(
            type=Notification.Type.MATCH_RESULT_REMINDER,
            data={
                "match_id": str(entry.id),
                "opponent_name": entry.opponent_name,
                "date": entry.date.isoformat(),
            },
            **NotificationService._recipient_kwargs(recipient_user=user),
        )
        _dispatch(notification)
        return notification

    @staticmethod
    def badge_earned(user, *, badge_key, name, tier, icon, group_key=""):
        """
        A badge tier the player just earned (apps/badges, after commit). NO
        ACTOR: Goatza is speaking. IN-APP ONLY: no _dispatch, no push (the
        session screen shows it already; the list is the record). One per
        (player, badge, tier): the dedup key, so a re-evaluation is a no-op.

        ``group_key``: BadgeService passes one per evaluation run
        (``badges:<user>:<run>``), so the badges one save moved become ONE list
        row ("You earned 3 badges · …"). It is NOT the dedup: the dedup key
        above still decides whether a row is written at all. Blank (the
        default) keeps a lone row, as for any caller that doesn't group.
        """
        return NotificationService._create_once(
            f"badge_earned:{user.id}:{badge_key}:{tier}",
            type=Notification.Type.BADGE_EARNED,
            data={"badge_key": badge_key, "name": name, "tier": tier, "icon": icon},
            group_key=group_key,
            **NotificationService._recipient_kwargs(recipient_user=user),
        )

    @staticmethod
    def trial_match(actor_org, recipient_user, recruitment, reasons):
        """
        The instant alert: a club just published a trial that fits this
        player. Called ONLY from the ``recruitments.match_trial_alerts`` task,
        after it has claimed the player's TrialAlert row (pending → sent), so
        it runs at most once per (trial, player); the dedup key is the belt
        to that claim's braces.

        The reasons line is pre-rendered into ``data``: the push is built from
        ``data`` alone. Ungrouped: each trial is its own decision.
        """
        notification = NotificationService._create_once(
            f"trial_match:{recruitment.id}:{recipient_user.id}",
            type=Notification.Type.TRIAL_MATCH,
            recruitment=recruitment,
            data={
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "reasons_line": trial_reasons_line(reasons),
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(
                recipient_user=recipient_user
            ),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def trial_digest(recipient_user, alerts, day):
        """
        The evening summary of the day's matching trials. ``alerts`` are the
        TrialAlert rows the digest run just claimed for this player, newest
        first, with ``recruitment__organization`` loaded.

        NO ACTOR, like moderation_warning: Goatza is speaking, about trials
        from several clubs. One per player per IST ``day`` (the dedup key).
        """
        first = alerts[0].recruitment
        notification = NotificationService._create_once(
            f"trial_digest:{recipient_user.id}:{day.isoformat()}",
            type=Notification.Type.TRIAL_DIGEST,
            data={
                "count": len(alerts),
                "recruitment_ids": [
                    str(alert.recruitment_id)
                    for alert in alerts[:TRIAL_DIGEST_MAX_IDS]
                ],
                "first_title": first.title,
                "first_club": first.organization.name,
            },
            **NotificationService._recipient_kwargs(
                recipient_user=recipient_user
            ),
        )
        if notification is not None:
            _dispatch(notification)
        return notification


    # ──────────────────────────────────────────
    # BOOSTS (apps/boosts)
    # ──────────────────────────────────────────
    @staticmethod
    def promoted_trial(actor_org, recipient_user, recruitment, reasons, boost_id):
        """
        A boosted trial's ONE push to a player it fits. Called ONLY from the
        ``boosts.push_trial`` task; the dedup key (boost, player) is what
        makes a redelivered task send nothing twice. Returns the row, or None
        when this player already had it.
        """
        notification = NotificationService._create_once(
            f"promoted_trial:{boost_id}:{recipient_user.id}",
            type=Notification.Type.PROMOTED_TRIAL,
            recruitment=recruitment,
            data={
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "reasons_line": trial_reasons_line(reasons),
                "boost_id": str(boost_id),
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(
                recipient_user=recipient_user
            ),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def _boost_data(boost, **extra) -> dict:
        data = {"boost_id": str(boost.id), "title": boost.title, **extra}
        if boost.organization_id:
            data["organization"] = _org_data(boost.organization)
        return data

    @staticmethod
    def boost_ended(boost, recipient_user, *, reach, taps):
        """A boost ran its course: to one person, once per (boost, person)."""
        notification = NotificationService._create_once(
            f"boost_ended:{boost.id}:{recipient_user.id}",
            type=Notification.Type.BOOST_ENDED,
            data=NotificationService._boost_data(boost, reach=reach, taps=taps),
            **NotificationService._actor_kwargs(actor_org=boost.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def boost_stopped(boost, recipient_user, *, reason_sentence, refunded):
        """A boost was stopped (its target went, or Goatza stopped it): to one
        person, once per (boost, person). A cancel by the owner sends none."""
        notification = NotificationService._create_once(
            f"boost_stopped:{boost.id}:{recipient_user.id}",
            type=Notification.Type.BOOST_STOPPED,
            data=NotificationService._boost_data(
                boost, reason_sentence=reason_sentence, refunded=refunded,
            ),
            **NotificationService._actor_kwargs(actor_org=boost.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def career_add_prompt(actor_org, recipient_user, recruitment, application_id):
        """
        Nudge a selected applicant to turn the result into a career entry.

        Sent ALONGSIDE the ordinary "selected" status notification, not instead
        of it: one announces the outcome, this one is the call to action, and
        they deep-link to different things.

        Deduplicated per application, so an org that flips an application out of
        and back into ``selected`` prompts once and not once per flip — by then
        the player has either added the entry or chosen not to.

        Ungrouped (no group_key): being selected is a singular event and should
        never collapse into a count.
        """
        dedup_key = f"career_add_prompt:{application_id}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        notification = Notification.objects.create(
            type=Notification.Type.CAREER_ADD_PROMPT,
            dedup_key=dedup_key,
            recruitment=recruitment,
            data={
                "application_id": str(application_id),
                "recruitment_id": str(recruitment.id),
                "recruitment_title": recruitment.title,
                "organization_name": recruitment.organization.name,
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # CAREER VERIFICATION (player → org)
    # ──────────────────────────────────────────
    @staticmethod
    def career_verification_request(actor_user, career_entry):
        """
        Tell an organization that someone has listed them on their career and
        is waiting for a decision.

        Fired every time an entry *enters* pending for this org — first claim,
        a material edit that invalidated an existing verification, or a re-tag
        onto a different club. An entry that was already pending and stays
        pending does not re-notify: nothing changed for the reviewer.

        Grouped per org, so a club that gets listed by half a squad sees one
        "A, B and 12 others listed you on their career" entry rather than
        fifteen. Not deduplicated — a re-request after an edit is a genuinely
        new decision to make.

        Recipients are the org's members with org.receive_alerts
        (``_get_recipient_users``) — by default exactly the people allowed to
        act on the request.
        """
        recipient_org = career_entry.organization

        if recipient_org is None:
            return

        notification = Notification.objects.create(
            type=Notification.Type.CAREER_VERIFICATION_REQUEST,
            group_key=f"career_verification:org:{recipient_org.id}",
            career_entry=career_entry,
            data={
                "career_entry_id": str(career_entry.id),
                "entry_title": career_entry.title,
                "organization_name": career_entry.organization_name,
            },
            **NotificationService._actor_kwargs(actor_user=actor_user),
            **NotificationService._recipient_kwargs(recipient_org=recipient_org),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # ACHIEVEMENT VERIFICATION (player → org)
    # ──────────────────────────────────────────
    @staticmethod
    def achievement_verification_request(actor_user, achievement):
        """
        Tell an organization that someone has credited them with issuing an
        award and is waiting for a decision.

        Fired every time an achievement *enters* pending for this org — first
        claim, a material edit that invalidated an existing verification, or a
        re-link onto a different org. One that was already pending and stays
        pending does not re-notify: nothing changed for the reviewer.

        Grouped per org, exactly like the career request, so a federation that
        hands out fifty medals at one tournament sees one "A, B and 48 others
        credited you with an achievement" entry rather than fifty. Not
        deduplicated — a re-request after an edit is a genuinely new decision to
        make.

        Recipients are the org's members with org.receive_alerts
        (``_get_recipient_users``) — by default exactly the people allowed to
        act on the request.
        """
        recipient_org = achievement.awarded_by

        if recipient_org is None:
            return

        notification = Notification.objects.create(
            type=Notification.Type.ACHIEVEMENT_VERIFICATION_REQUEST,
            group_key=f"achievement_verification:org:{recipient_org.id}",
            achievement=achievement,
            data={
                "achievement_id": str(achievement.id),
                "achievement_title": achievement.title,
                "organization_name": achievement.awarded_by_name,
            },
            **NotificationService._actor_kwargs(actor_user=actor_user),
            **NotificationService._recipient_kwargs(recipient_org=recipient_org),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # ACHIEVEMENT DECISION (org → owner)
    # ──────────────────────────────────────────
    @staticmethod
    def achievement_verified(actor_org, achievement):
        """Tell the owner their award was confirmed by the issuing org."""
        NotificationService._achievement_decision(
            Notification.Type.ACHIEVEMENT_VERIFIED,
            actor_org,
            achievement,
        )

    @staticmethod
    def achievement_rejected(actor_org, achievement, reason=""):
        """
        Tell the owner the org would not confirm their award.

        ``reason`` is the org's own short note. It is carried on the
        notification only — the achievement itself keeps no rejection text — so
        this payload is the single place that copy exists.
        """
        NotificationService._achievement_decision(
            Notification.Type.ACHIEVEMENT_REJECTED,
            actor_org,
            achievement,
            reason=reason,
        )

    @staticmethod
    def _achievement_decision(notification_type, actor_org, achievement, reason=""):
        """
        Shared write for both decisions. One notification per decision (no
        dedup) and no group_key, so an org that verifies then later rejects
        leaves both rows in the owner's list rather than collapsing them.
        """
        owner = achievement.user

        notification = Notification.objects.create(
            type=notification_type,
            achievement=achievement,
            data={
                "achievement_id": str(achievement.id),
                "achievement_title": achievement.title,
                "organization_name": achievement.awarded_by_name,
                # The deep link is to the *recipient's* profile, not the
                # actor's — the org decided, but the award lives on the owner.
                "owner_username": owner.username or "",
                "reason": (reason or "").strip(),
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=owner),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # CAREER DECISION (org → player)
    # ──────────────────────────────────────────
    @staticmethod
    def career_verified(actor_org, career_entry):
        """Tell the player their claim was confirmed by the club."""
        NotificationService._career_decision(
            Notification.Type.CAREER_VERIFIED,
            actor_org,
            career_entry,
        )

    @staticmethod
    def career_rejected(actor_org, career_entry, reason=""):
        """
        Tell the player the club would not confirm their claim.

        ``reason`` is the org's own short note. It is carried on the
        notification only — the entry itself keeps no rejection text — so this
        payload is the single place that copy exists.
        """
        NotificationService._career_decision(
            Notification.Type.CAREER_REJECTED,
            actor_org,
            career_entry,
            reason=reason,
        )

    @staticmethod
    def _career_decision(notification_type, actor_org, career_entry, reason=""):
        """
        Shared write for both decisions. One notification per decision (no
        dedup) and no group_key, so a club that verifies then later rejects
        leaves both rows in the player's list rather than collapsing them.
        """
        owner = career_entry.user

        notification = Notification.objects.create(
            type=notification_type,
            career_entry=career_entry,
            data={
                "career_entry_id": str(career_entry.id),
                "entry_title": career_entry.title,
                "organization_name": career_entry.organization_name,
                # The deep link is to the *recipient's* profile, not the
                # actor's — the org decided, but the entry lives on the player.
                "owner_username": owner.username or "",
                "reason": (reason or "").strip(),
            },
            **NotificationService._actor_kwargs(actor_org=actor_org),
            **NotificationService._recipient_kwargs(recipient_user=owner),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # MODERATION (platform → account)
    # ──────────────────────────────────────────
    @staticmethod
    def moderation_warning(recipient_user=None, recipient_org=None, post=None,
                           comment=None, recruitment=None):
        """
        Tell an account its content broke the guidelines.

        NO ACTOR. Every other notification in this file is "somebody did
        something to you"; this one is the platform speaking, so both actor
        columns stay NULL (the model's at-most-one actor constraint exists for
        exactly this) and the client renders "Goatza" as the sender. Putting
        the deciding moderator in `actor_user` would name a staff member to the
        account they just actioned.

        NO DEDUP KEY and no group_key: two warnings are two separate incidents
        and must both be visible. Collapsing them would hide a pattern from the
        only person who can correct it.

        The content FK is attached when there is one, so the row survives
        the same way every other notification does and the warned account can
        see WHICH piece of content it refers to — but the body text never
        names the category or the reporter.
        """
        notification = Notification.objects.create(
            type=Notification.Type.MODERATION_WARNING,
            post=post,
            comment=comment,
            recruitment=recruitment,
            data={"message": MODERATION_WARNING_BODY},
            **NotificationService._recipient_kwargs(recipient_user, recipient_org),
        )
        _dispatch(notification)

        return notification

    # ──────────────────────────────────────────
    # ORGANIZATION MEMBERS
    # ──────────────────────────────────────────
    @staticmethod
    def org_invite(invite, recipient_user):
        """
        Tell a person an organization wants them. Deduplicated per invite: an
        invite reaches this once at sending, or once when an email invite is
        claimed by a newly verified account, and never should twice.

        ``actor_org``, so the card shows the org's logo. The inviter is named in
        the copy from ``data``.
        """
        dedup_key = f"org_invite:{invite.id}:{recipient_user.id}"

        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        inviter = invite.invited_by
        notification = Notification.objects.create(
            type=Notification.Type.ORG_INVITE,
            dedup_key=dedup_key,
            data={
                "invite_id": str(invite.id),
                "organization": _org_data(invite.organization),
                "role": invite.role,
                "role_label": _role_label(invite.role),
                "inviter_name": _person_name(inviter.user) if inviter else "",
            },
            **NotificationService._actor_kwargs(actor_org=invite.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    @staticmethod
    def org_invite_accepted(actor_user, organization, recipient_user, role):
        """One manager hears that someone joined. In-app and push."""
        notification = Notification.objects.create(
            type=Notification.Type.ORG_INVITE_ACCEPTED,
            data={
                "organization": _org_data(organization),
                "role": role,
                "role_label": _role_label(role),
                "member_name": _person_name(actor_user),
            },
            **NotificationService._actor_kwargs(actor_user=actor_user),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    @staticmethod
    def org_invite_declined(organization, recipient_user, member_name):
        """The inviter hears a no. In-app only: a decline is not worth a buzz."""
        return Notification.objects.create(
            type=Notification.Type.ORG_INVITE_DECLINED,
            data={
                "organization": _org_data(organization),
                "member_name": member_name,
            },
            **NotificationService._actor_kwargs(actor_org=organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    @staticmethod
    def org_member_removed(organization, recipient_user):
        """In-app only: nobody needs their phone to buzz to say they were removed."""
        return Notification.objects.create(
            type=Notification.Type.ORG_MEMBER_REMOVED,
            data={"organization": _org_data(organization)},
            **NotificationService._actor_kwargs(actor_org=organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    @staticmethod
    def org_role_changed(organization, recipient_user, role):
        """Tell a member what they can now do. In-app and push."""
        notification = Notification.objects.create(
            type=Notification.Type.ORG_ROLE_CHANGED,
            data={
                "organization": _org_data(organization),
                "role": role,
                "role_label": _role_label(role),
            },
            **NotificationService._actor_kwargs(actor_org=organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    @staticmethod
    def org_owner_changed(actor_user, organization, recipient_user, removed_name):
        """
        An owner stopped being one, told to the other owners with a push: it is
        the safeguard against one owner quietly pushing out another.
        """
        notification = Notification.objects.create(
            type=Notification.Type.ORG_OWNER_CHANGED,
            data={
                "organization": _org_data(organization),
                "actor_name": _person_name(actor_user),
                "member_name": removed_name,
            },
            **NotificationService._actor_kwargs(actor_user=actor_user),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        _dispatch(notification)

    # ──────────────────────────────────────────
    # SQUADS
    # ──────────────────────────────────────────
    # Every one goes to a PERSON with the club as actor_org (the card shows the
    # club's logo). `data` carries what the copy and the deep link need, and
    # never a birthdate or the club's private notes. Callers run these after
    # commit (transaction.on_commit(..., robust=True)).
    @staticmethod
    def squad_join_request(membership):
        """
        A player asked to join through the squad's link. Told to every active
        member holding squads.review.

        One push per burst, not per request: a reviewer who already has an
        UNREAD request for this squad gets the row (the list groups them by
        ``group_key`` into "X and N others asked…") but no buzz. Twenty taps
        on a shared link is one push.
        """
        squad = membership.squad
        organization = squad.organization
        player = membership.user
        group_key = f"squad_request:{squad.id}"
        data = _squad_data(
            squad,
            member_id=str(membership.id),
            player_id=str(player.id),
            player_name=_person_name(player),
        )

        reviewers = (
            members_with_permission(organization, OrgPermission.SQUADS_REVIEW)
            .filter(
                user__is_active=True,
                user__deletion_requested_at__isnull=True,
            )
            .exclude(user=player)
            .select_related("user")
        )

        for reviewer in reviewers:
            recipient = reviewer.user
            dedup_key = f"squad_join_request:{membership.id}:{recipient.id}"
            if Notification.objects.filter(dedup_key=dedup_key).exists():
                continue

            already_waiting = Notification.objects.filter(
                recipient_user=recipient,
                type=Notification.Type.SQUAD_JOIN_REQUEST,
                group_key=group_key,
                is_read=False,
                is_deleted=False,
            ).exists()

            notification = Notification.objects.create(
                type=Notification.Type.SQUAD_JOIN_REQUEST,
                group_key=group_key,
                dedup_key=dedup_key,
                data=data,
                **NotificationService._actor_kwargs(actor_org=organization),
                **NotificationService._recipient_kwargs(recipient_user=recipient),
            )

            if not already_waiting:
                _dispatch(notification)

    # ──────────────────────────────────────────
    # ENQUIRIES
    # ──────────────────────────────────────────
    @staticmethod
    def enquiry_received(enquiry):
        """
        A new enquiry from the org page's form. Told, in-app, to every ACTIVE
        member holding enquiries.manage (to the PERSON, with the org as
        actor_org).

        One push per burst, the squad_join_request rule: a person who already
        has an UNREAD enquiry_received from this org gets the row but no buzz,
        so ten enquiries in an hour are one push. Each enquiry is its own row
        (its own deep link); nothing is grouped on the card.

        Called after commit (``transaction.on_commit(..., robust=True)``).
        """
        organization = enquiry.organization
        first_name = (enquiry.player_name or "").split(" ")[0]
        data = {
            "organization": _org_data(organization),
            "enquiry_id": str(enquiry.id),
            "player_first_name": first_name,
            "player_age": enquiry.player_age,
            "program_name": enquiry.program_name,
        }

        handlers = (
            members_with_permission(organization, OrgPermission.ENQUIRIES_MANAGE)
            .filter(
                user__is_active=True,
                user__deletion_requested_at__isnull=True,
            )
            .select_related("user")
        )

        for handler in handlers:
            recipient = handler.user
            dedup_key = f"enquiry_received:{enquiry.id}:{recipient.id}"
            if Notification.objects.filter(dedup_key=dedup_key).exists():
                continue

            already_waiting = Notification.objects.filter(
                recipient_user=recipient,
                type=Notification.Type.ENQUIRY_RECEIVED,
                actor_org=organization,
                is_read=False,
                is_deleted=False,
            ).exists()

            notification = Notification.objects.create(
                type=Notification.Type.ENQUIRY_RECEIVED,
                group_key=f"enquiry:{enquiry.id}",
                dedup_key=dedup_key,
                data=data,
                **NotificationService._actor_kwargs(actor_org=organization),
                **NotificationService._recipient_kwargs(recipient_user=recipient),
            )

            if not already_waiting:
                _dispatch(notification)

    @staticmethod
    def enquiry_follow_up(enquiry, recipient_user):
        """
        A follow-up reminder is due. Called ONLY by the reminder job
        (``enquiries.follow_up_service``), after it has claimed the enquiry's
        reminder (``follow_up_sent_at`` NULL → now), so it runs once per
        reminder; the dedup key is the belt to that claim's braces.

        The key is the enquiry and the reminder's time — a new time is a new
        reminder — plus the recipient, because the dedup column is unique
        across the table and a reminder whose setter left goes to every
        holder of enquiries.manage (the enquiry_received shape).

        Ungrouped, with a push: the person asked for exactly this nudge. Never
        a phone number or an age in ``data`` or the push.
        """
        organization = enquiry.organization
        stamp = int(enquiry.follow_up_at.timestamp())
        notification = NotificationService._create_once(
            f"enquiry_follow_up:{enquiry.id}:{stamp}:{recipient_user.id}",
            type=Notification.Type.ENQUIRY_FOLLOW_UP,
            data={
                "organization": _org_data(organization),
                "enquiry_id": str(enquiry.id),
                "player_name": enquiry.player_name,
                "program_name": enquiry.program_name,
            },
            **NotificationService._actor_kwargs(actor_org=organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )
        if notification is not None:
            _dispatch(notification)
        return notification

    @staticmethod
    def squad_invite(membership):
        """The club invited a player. In-app (Accept / Decline) and push, once per invite."""
        dedup_key = f"squad_invite:{membership.id}"
        if Notification.objects.filter(dedup_key=dedup_key).exists():
            return

        squad = membership.squad
        inviter = membership.invited_by_member
        application = membership.recruitment_application

        notification = Notification.objects.create(
            type=Notification.Type.SQUAD_INVITE,
            dedup_key=dedup_key,
            data=_squad_data(
                squad,
                member_id=str(membership.id),
                inviter_name=_person_name(inviter.user) if inviter else "",
                position_name=membership.position.name if membership.position else "",
                jersey_number=membership.jersey_number,
                recruitment_title=(
                    application.recruitment.title if application else ""
                ),
            ),
            **NotificationService._actor_kwargs(actor_org=squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=membership.user),
        )
        _dispatch(notification)

    @staticmethod
    def squad_request_approved(membership):
        """The club said yes. In-app and push: it is the news they were waiting for."""
        squad = membership.squad
        notification = Notification.objects.create(
            type=Notification.Type.SQUAD_REQUEST_APPROVED,
            data=_squad_data(
                squad,
                member_id=str(membership.id),
                position_name=membership.position.name if membership.position else "",
                jersey_number=membership.jersey_number,
            ),
            **NotificationService._actor_kwargs(actor_org=squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=membership.user),
        )
        _dispatch(notification)

    @staticmethod
    def squad_request_declined(squad, recipient_user):
        """In-app only. The request row is already gone, so the squad is passed in."""
        return Notification.objects.create(
            type=Notification.Type.SQUAD_REQUEST_DECLINED,
            data=_squad_data(squad),
            **NotificationService._actor_kwargs(actor_org=squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    @staticmethod
    def squad_invite_accepted(membership, recipient_user):
        """The inviter hears that the player said yes. In-app only."""
        squad = membership.squad
        player = membership.user
        return Notification.objects.create(
            type=Notification.Type.SQUAD_INVITE_ACCEPTED,
            data=_squad_data(
                squad,
                member_id=str(membership.id),
                player_id=str(player.id),
                player_name=_person_name(player),
                position_name=membership.position.name if membership.position else "",
                jersey_number=membership.jersey_number,
            ),
            **NotificationService._actor_kwargs(actor_org=squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    @staticmethod
    def squad_member_removed(squad, recipient_user):
        """In-app only, whichever way the club removed them."""
        return Notification.objects.create(
            type=Notification.Type.SQUAD_MEMBER_REMOVED,
            data=_squad_data(squad),
            **NotificationService._actor_kwargs(actor_org=squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    @staticmethod
    def squad_member_moved(from_squad, to_squad, recipient_user):
        """In-app only. ``squad`` is where they were, ``to_squad`` where they are."""
        return Notification.objects.create(
            type=Notification.Type.SQUAD_MEMBER_MOVED,
            data=_squad_data(
                from_squad,
                to_squad={"id": str(to_squad.id), "name": to_squad.name},
            ),
            **NotificationService._actor_kwargs(actor_org=from_squad.organization),
            **NotificationService._recipient_kwargs(recipient_user=recipient_user),
        )

    # ──────────────────────────────────────────
    # MEDIA (platform → author)
    # ──────────────────────────────────────────
    @staticmethod
    def publication_failed(recipient_user=None, recipient_org=None,
                           publication=None):
        """
        Tell an author the post or highlight the server was holding for them
        could not be published.

        NO ACTOR, like moderation_warning: nobody did this to them — a file
        would not convert, the rail filled up, they left the page. The client
        renders "Goatza" as the sender.

        In-app AND push, deliberately: the whole point of a held publication
        is that the author could tap Post and leave, so a socket event alone
        would reach nobody. A success sends no notification at all — that is
        what they expected to happen.

        NO DEDUP KEY: each failure is its own publication.

        ``owner_username`` is for the deep link (deeplink_service): a person
        is sent to their own posts list, which is addressed by username.
        """
        notification = Notification.objects.create(
            type=Notification.Type.PUBLICATION_FAILED,
            data={
                "publication_id": str(publication.id),
                "target": publication.target,
                "error_code": publication.error_code,
                "error_message": publication.error_message,
                "owner_username": (
                    recipient_user.username if recipient_user else ""
                ),
            },
            **NotificationService._recipient_kwargs(recipient_user, recipient_org),
        )
        _dispatch(notification)

        return notification
