"""
Notification deep links — the single place a notification's destination is
decided.

The push payload (``notification_service``), the in-app list
(``grouping_service``) and the foreground toast all read the URL from here, so
a tapped row, a background push and a toast action can never disagree about
where a notification goes.

This module imports neither of those two on purpose: both import it, and they
already share copy constants in one direction only. Keeping this a leaf is what
stops that becoming a cycle.

**The recipient's route space is resolved before anything else.** The web client
reads the URL to decide which actor the person is acting as
(``syncActorFromPath``), so an org recipient's link that escapes
``/organization/admin/<id>/…`` doesn't merely open the wrong page — it silently
switches them out of their organization.

Every path below is a real Next.js app-router route.
"""

from apps.notifications.models import Notification


def _admin_base(org_id) -> str:
    """The org-admin route prefix for an org recipient, "" for a user."""
    return f"/organization/admin/{org_id}" if org_id else ""


def build_conversation_url(conversation_id, recipient_org_id=None) -> str:
    """
    A chat thread, in the recipient's route space.

    ``/messages/<id>`` is NOT this route: ``/messages/[username]`` is
    MessageResolver, which looks a person up by username — handing it a
    conversation UUID resolves nothing. The thread lives at
    ``/messages/chat/<id>``.

    Shared with ``messaging.services.message_service`` so an ordinary chat push
    and a share notification land on the same screen.
    """
    base = _admin_base(recipient_org_id)

    if not conversation_id:
        return f"{base}/notifications"

    return f"{base}/messages/chat/{conversation_id}"


def _owner_profile_url(data, anchor, fallback) -> str:
    """
    A career / achievement decision lands on the OWNER's profile, not on the
    org that decided — the entry lives on the player.

    A fragment, not ``?tab=``: the profile page has no tab router, it has
    ``id="career"`` / ``id="achievements"`` sections, and the fragment is what
    scrolls the owner to the row that changed.
    """
    owner_username = data.get("owner_username", "")

    return f"/profile/{owner_username}{anchor}" if owner_username else fallback


def build_notification_url(notification) -> str:
    """
    The URL a notification should open, for any type and either recipient shape.

    Falls back to the recipient's own notifications list — never "/" — whenever
    the target id is missing, so a deleted post or a half-written payload lands
    somewhere real instead of on ``/posts/None``.
    """
    org_id = notification.recipient_org_id          # None for user recipients
    base = _admin_base(org_id)
    fallback = f"{base}/notifications"

    data = notification.data or {}
    ntype = notification.type

    # ── FOLLOW ────────────────────────────────────────────────────
    if ntype in (Notification.Type.FOLLOW, Notification.Type.FOLLOW_BACK):
        if notification.actor_org_id:
            actor_username = str(notification.actor_org.username or "")
            actor_is_org = True
        else:
            actor_username = notification.actor_user.username if notification.actor_user else ""
            actor_is_org = False

        if not actor_username:
            return fallback

        if base:
            # Inside the admin space a person and a club are two different
            # routes, not one /profile/<username> that guesses.
            kind = "org" if actor_is_org else "user"
            return f"{base}/profile/{kind}/{actor_username}"

        return (
            f"/organization/profile/{actor_username}" if actor_is_org
            else f"/profile/{actor_username}"
        )

    # ── POST INTERACTIONS ─────────────────────────────────────────
    if ntype in (
        Notification.Type.LIKE,
        Notification.Type.COMMENT,
        Notification.Type.MENTION,
    ):
        post_id = notification.post_id or data.get("post_id", "")
        # Plural. /post/<id> is not a route and 404s on every one of these.
        return f"{base}/posts/{post_id}" if post_id else fallback

    # ── MESSAGE ───────────────────────────────────────────────────
    if ntype == Notification.Type.MESSAGE:
        return build_conversation_url(data.get("conversation_id", ""), org_id)

    # ── RECRUITMENT ───────────────────────────────────────────────
    if ntype == Notification.Type.RECRUITMENT_APPLICATION:
        recruitment_id = notification.recruitment_id or data.get("recruitment_id", "")
        return (
            f"{base}/recruitments/{recruitment_id}?tab=applicants"
            if recruitment_id else fallback
        )

    if ntype == Notification.Type.RECRUITMENT_APPLICATION_STATUS:
        recruitment_id = notification.recruitment_id or data.get("recruitment_id", "")
        return f"{base}/recruitments/{recruitment_id}" if recruitment_id else fallback

    if ntype == Notification.Type.TRIAL_REMINDER:
        # Straight to the PASS, not the posting: at 6pm the night
        # before, the one thing the player needs is the thing they show
        # at the gate.
        application_id = data.get("application_id", "")
        return (
            f"{base}/applications/{application_id}/pass"
            if application_id else fallback
        )

    if ntype == Notification.Type.TRIAL_MATCH:
        # The posting, where they can apply: the same page a status change
        # opens for a person.
        recruitment_id = notification.recruitment_id or data.get("recruitment_id", "")
        return f"{base}/recruitments/{recruitment_id}" if recruitment_id else fallback

    if ntype == Notification.Type.PROMOTED_TRIAL:
        # The posting, as a trial_match opens it.
        recruitment_id = notification.recruitment_id or data.get("recruitment_id", "")
        return f"{base}/recruitments/{recruitment_id}" if recruitment_id else fallback

    if ntype in (Notification.Type.BOOST_ENDED, Notification.Type.BOOST_STOPPED):
        # The boost's results. Always to a PERSON: their own boost lives in
        # Settings; an org's in the admin space of the org in `data`.
        boost_id = data.get("boost_id", "")
        if not boost_id:
            return fallback
        organization_id = (
            (data.get("organization") or {}).get("id", "")
            or str(notification.actor_org_id or "")
        )
        if organization_id:
            return f"{_admin_base(organization_id)}/boosts/{boost_id}"
        return f"/settings/boosts/{boost_id}"

    # ── TRAINING (platform-voiced, to the person) ─────────────────
    if ntype in (Notification.Type.TRAINING_REMINDER, Notification.Type.STREAK_AT_RISK):
        return "/training"

    # ── MATCH DIARY (platform-voiced, to the person) ──────────────
    if ntype == Notification.Type.MATCH_RESULT_REMINDER:
        # Straight into that fixture's "Add result" sheet. (The diary opens the
        # match itself when it has been logged since.)
        match_id = data.get("match_id", "")
        return f"/matches?log={match_id}" if match_id else "/matches"

    # ── BADGES (platform-voiced, to the person, in-app only) ──────
    if ntype == Notification.Type.BADGE_EARNED:
        return "/badges"

    if ntype == Notification.Type.TRIAL_DIGEST:
        # One trial: that trial. Several: the player's matched list, which is
        # where the rest of them are.
        recruitment_ids = data.get("recruitment_ids") or []
        if int(data.get("count") or 0) <= 1 and recruitment_ids:
            return f"{base}/recruitments/{recruitment_ids[0]}"
        return f"{base}/recruitments/recommended"

    if ntype == Notification.Type.RECRUITMENT_ANNOUNCEMENT:
        # The posting, not an announcement route: announcements render on the
        # recruitment page, and a player tapping "the venue has moved" wants
        # the posting with the new venue on it.
        recruitment_id = notification.recruitment_id or data.get("recruitment_id", "")
        return f"{base}/recruitments/{recruitment_id}" if recruitment_id else fallback

    if ntype == Notification.Type.RECRUITMENT_REMOVED:
        # The player's Applied tab, NEVER the posting: it is deleted and
        # would 404. The card there is greyed and carries the club's note.
        return f"{base}/recruitments?tab=applications"

    if ntype == Notification.Type.CAREER_ADD_PROMPT:
        # An action, not a destination: the in-app row opens CareerAddPromptSheet
        # in place, so the notifications list is exactly where the working
        # action lives. (The old ?addToCareer=<id> param was read by nothing.)
        return fallback

    # ── VERIFICATION QUEUES (org side) ────────────────────────────
    if ntype == Notification.Type.CAREER_VERIFICATION_REQUEST:
        # /career-verifications does not exist — one review page, two tabs.
        return f"{base}/verifications" if base else fallback

    if ntype == Notification.Type.ACHIEVEMENT_VERIFICATION_REQUEST:
        return f"{base}/verifications?tab=achievements" if base else fallback

    # ── VERIFICATION DECISIONS (owner side) ───────────────────────
    if ntype in (Notification.Type.CAREER_VERIFIED, Notification.Type.CAREER_REJECTED):
        return _owner_profile_url(data, "#career", fallback)

    if ntype in (
        Notification.Type.ACHIEVEMENT_VERIFIED,
        Notification.Type.ACHIEVEMENT_REJECTED,
    ):
        return _owner_profile_url(data, "#achievements", fallback)

    # ── HELD PUBLICATION FAILED (author side) ─────────────────────
    # The author's own work, where they would post it again: their posts
    # list, or the highlights screen. An org only ever posts — highlights are
    # players-only — so its link is the org-admin posts page.
    if ntype == Notification.Type.PUBLICATION_FAILED:
        if base:
            return f"{base}/posts"
        if data.get("target") == "highlight":
            return "/highlights/manage"
        return _owner_profile_url(data, "/posts", fallback)

    # ── ORGANIZATION MEMBERS ──────────────────────────────────────
    # Every one goes to a PERSON, so there is no recipient org to build a base
    # from. The org in `data` is the one these are about.
    if ntype == Notification.Type.ORG_INVITE:
        # An action, not a destination: the in-app card has Accept / Decline.
        return fallback

    if ntype == Notification.Type.ORG_MEMBER_REMOVED:
        # Their access is gone, so the org's own pages are not somewhere to send
        # them. The app itself is.
        return "/home"

    if ntype in (
        Notification.Type.ORG_INVITE_ACCEPTED,
        Notification.Type.ORG_INVITE_DECLINED,
        Notification.Type.ORG_ROLE_CHANGED,
        Notification.Type.ORG_OWNER_CHANGED,
    ):
        organization_id = (data.get("organization") or {}).get("id", "")
        return (
            f"{_admin_base(organization_id)}/members"
            if organization_id else fallback
        )

    # ── SQUADS ────────────────────────────────────────────────────
    # Every one goes to a PERSON too. The club's side opens in the admin space
    # of the org in `data` (a reviewer is a member of it); the player's side
    # opens the club's public squad page.
    if ntype in (
        Notification.Type.SQUAD_JOIN_REQUEST,
        Notification.Type.SQUAD_INVITE_ACCEPTED,
    ):
        organization_id = (data.get("organization") or {}).get("id", "")
        squad_id = (data.get("squad") or {}).get("id", "")
        if not (organization_id and squad_id):
            return fallback
        squad_url = f"{_admin_base(organization_id)}/squads/{squad_id}"
        if ntype == Notification.Type.SQUAD_JOIN_REQUEST:
            return f"{squad_url}/requests"
        return squad_url

    if ntype in (
        Notification.Type.SQUAD_REQUEST_APPROVED,
        Notification.Type.SQUAD_MEMBER_MOVED,
    ):
        org_username = (data.get("organization") or {}).get("username", "")
        squad = (
            data.get("to_squad")
            if ntype == Notification.Type.SQUAD_MEMBER_MOVED
            else data.get("squad")
        ) or {}
        squad_id = squad.get("id", "")
        return (
            f"/organization/profile/{org_username}/squads/{squad_id}"
            if org_username and squad_id else fallback
        )

    if ntype in (
        Notification.Type.SQUAD_INVITE,
        Notification.Type.SQUAD_REQUEST_DECLINED,
        Notification.Type.SQUAD_MEMBER_REMOVED,
    ):
        # The invite is an action (the card has Accept / Decline); the other
        # two have nowhere better to go.
        return fallback

    # ── ENQUIRIES ─────────────────────────────────────────────────
    # To a PERSON who handles the org's enquiries: the enquiry itself, in the
    # admin space of the org in `data`.
    if ntype in (
        Notification.Type.ENQUIRY_RECEIVED,
        Notification.Type.ENQUIRY_FOLLOW_UP,
    ):
        organization_id = (
            (data.get("organization") or {}).get("id", "")
            or str(notification.actor_org_id or "")
        )
        enquiry_id = data.get("enquiry_id", "")
        if not (organization_id and enquiry_id):
            return fallback
        return f"{_admin_base(organization_id)}/enquiries/{enquiry_id}"

    return fallback
