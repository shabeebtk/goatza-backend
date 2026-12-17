"""
Recording that a signed-in actor opened a person's profile.

ALWAYS QUIET. ``record_view`` answers True or False and never says why not:
the endpoint returns 200 ``{recorded}`` either way, so it can't be used to
learn whether a username exists, whether someone blocked you, or whether
they are a minor. Any exception is logged and becomes False; recording a view
must never break opening a profile.

NOT RECORDED when there is no active user with that username, when the viewer
is the profile's own person (as themselves, or acting as an organization),
when either side has blocked the other, or when the acting organization is
suspended or inactive.

AT MOST FOUR QUERIES: the profile, the block check, the viewer's own row (a
person: their profile and Location in one join; an organization:
its primary location) and the insert.

THE DAY RULE is the unique constraint (profile, viewer_key, day):
``bulk_create(ignore_conflicts=True)`` keeps the day's first view and drops
the rest without a second query or an IntegrityError.
"""

import logging

from apps.accounts.models import User
from apps.moderation.services.block_services import BlockService
from apps.organization.models import OrganizationLocation
from apps.profileviews.days import view_day
from apps.profileviews.models import ProfileView, ViewerKind

logger = logging.getLogger(__name__)

PLACE_MAX_LENGTH = 100
USERNAME_MAX_LENGTH = 50

_ROLE_KINDS = {
    User.Role.PLAYER: ViewerKind.PLAYER,
    User.Role.COACH: ViewerKind.COACH,
    User.Role.SCOUT: ViewerKind.SCOUT,
}

_ORG_KINDS = {
    "club": ViewerKind.CLUB,
    "team": ViewerKind.TEAM,
    "academy": ViewerKind.ACADEMY,
}


def record_view(actor, username) -> bool:
    """True when this view is on record for today (a repeat the same day
    included). Never raises."""
    try:
        return _record(actor, username)
    except Exception:
        logger.exception("[PROFILE_VIEWS] record failed")
        return False


def _record(actor, username):
    if actor is None:
        return False
    if not isinstance(username, str):
        return False
    username = username.strip()
    if not username or len(username) > USERNAME_MAX_LENGTH:
        return False

    if actor.is_org:
        organization = actor.organization
        member = actor.organization_member
        if (
            organization is None
            or member is None
            or not organization.is_active
            or organization.is_suspended
        ):
            return False
        viewer_user_id = member.user_id
    elif actor.is_user and actor.user is not None:
        organization = None
        viewer_user_id = actor.user.pk
    else:
        return False

    # 1 — the profile.
    profile = (
        User.objects
        .filter(username=username, is_active=True)
        .only("id")
        .first()
    )
    if profile is None or profile.pk == viewer_user_id:
        return False

    # 2 — a block either way, between the profile and whoever is acting
    # (the org, when acting as one), as profile_visibility asks it.
    if BlockService.is_blocked_between(actor, target_user=profile):
        return False

    # 3 — who is looking, as they are right now.
    if organization is not None:
        row = _org_row(organization, viewer_user_id)
    else:
        row = _person_row(viewer_user_id)
    if row is None:
        return False

    # 4 — the insert. The day's first view stands.
    row.profile_id = profile.pk
    row.day = view_day()
    ProfileView.objects.bulk_create([row], ignore_conflicts=True)
    return True


def _person_row(user_id):
    viewer = (
        User.objects
        .select_related("profile__location")
        .filter(pk=user_id)
        .first()
    )
    if viewer is None:
        return None

    profile = getattr(viewer, "profile", None)
    location = getattr(profile, "location", None)

    return ProfileView(
        viewer_user_id=viewer.pk,
        viewer_key=f"u:{viewer.pk}",
        viewer_kind=_ROLE_KINDS.get(viewer.role, ViewerKind.OTHER),
        place=_place(
            state=getattr(location, "state", ""),
            city=(
                getattr(location, "city", "")
                or getattr(profile, "city", "")
            ),
            country=getattr(location, "country", ""),
        ),
        # "Browse privately" was removed on 16 Dec 2026: a new view is always
        # named, whatever ProfileViewSettings.private_browsing still says, so
        # nobody who switched it on earlier stays hidden for ever. Rows
        # already recorded as private keep is_private and stay anonymised.
        is_private=False,
        # is_minor reads the profile and the user's own country: both are
        # already loaded, so this costs nothing.
        viewer_is_minor=viewer.is_minor,
    )


def _org_row(organization, viewer_user_id):
    # The primary location, else the first one: the same pick the shared
    # organization card makes.
    branch = (
        OrganizationLocation.objects
        .filter(organization=organization)
        .select_related("location")
        .order_by("-is_primary", "created_at")
        .first()
    )
    location = getattr(branch, "location", None)

    return ProfileView(
        viewer_user_id=viewer_user_id,
        viewer_org_id=organization.pk,
        viewer_key=f"o:{organization.pk}",
        viewer_kind=_ORG_KINDS.get(organization.type, ViewerKind.OTHER),
        place=_place(
            state=(
                getattr(branch, "state", "")
                or getattr(location, "state", "")
            ),
            city=(
                getattr(branch, "city", "")
                or getattr(location, "city", "")
            ),
            country=getattr(location, "country", ""),
        ),
        # Organizations are always named, and never minors.
        is_private=False,
        viewer_is_minor=False,
    )


def _place(*, state, city, country):
    """The state, else the city, else the country: wide enough to say where
    someone is from without saying where they live."""
    for value in (state, city, country):
        value = (value or "").strip()
        if value:
            return value[:PLACE_MAX_LENGTH]
    return ""
