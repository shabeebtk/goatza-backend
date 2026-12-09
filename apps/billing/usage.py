"""
How many of each thing an account has — for DISPLAY only ("2 of 2 used").

Nothing is enforced from here. Each service counts for itself, inside its own
transaction and under its own lock; a number read without that lock would let
two creates both see one space left.

A key with no entry has no single number: photos are counted per branch and
analytics in days, and a switch isn't counted at all. A person feature that
the person's role can't use has no number either (``_ROLES``).

Every model is imported inside its function, so this app can be imported by the
apps it counts.
"""

from apps.billing.catalog import FeatureKey


def _highlights(account):
    from apps.highlights.models import Highlight

    return Highlight.objects.filter(
        user_id=account.id, is_deleted=False
    ).count()


def _active_trials(account):
    from apps.recruitments.models import Recruitment
    from apps.recruitments.trial_window import trial_not_over_q

    return Recruitment.objects.filter(
        trial_not_over_q(),
        organization_id=account.id,
        status=Recruitment.Status.ACTIVE,
        is_deleted=False,
    ).count()


def _squads(account):
    from apps.squads.models import Squad

    return Squad.objects.filter(
        organization_id=account.id, is_deleted=False
    ).count()


def _members(account):
    from apps.organization.models import OrganizationMember

    # The default manager: active members only.
    return OrganizationMember.objects.filter(
        organization_id=account.id
    ).count()


def _branches(account):
    from apps.organization.models import OrganizationLocation

    return OrganizationLocation.objects.filter(
        organization_id=account.id
    ).count()


def _programs(account):
    from apps.orgpages.models import Program

    return Program.objects.filter(organization_id=account.id).count()


def _featured_players(account):
    from apps.orgpages.models import FeaturedPlayer

    return FeaturedPlayer.objects.filter(organization_id=account.id).count()


def _watchlist_players(account):
    from apps.scouting.models import WatchlistEntry

    # Every entry on every list, hidden ones included: the same number
    # WatchlistService counts before an add.
    return WatchlistEntry.objects.filter(owner_id=account.id).count()


def _training_routines(account):
    from apps.training.models import TrainingRoutine

    # The player's own routines (official ones are Goatza's): the same number
    # RoutineService counts before a create or a copy.
    return TrainingRoutine.objects.filter(owner_id=account.id).count()


_COUNTERS = {
    FeatureKey.PERSON_HIGHLIGHTS.value: _highlights,
    FeatureKey.PERSON_TRAINING_ROUTINES.value: _training_routines,
    FeatureKey.PERSON_WATCHLIST_PLAYERS.value: _watchlist_players,
    FeatureKey.ORG_ACTIVE_TRIALS.value: _active_trials,
    FeatureKey.ORG_SQUADS.value: _squads,
    FeatureKey.ORG_MEMBERS.value: _members,
    FeatureKey.ORG_BRANCHES.value: _branches,
    FeatureKey.ORG_PROGRAMS.value: _programs,
    FeatureKey.ORG_FEATURED_PLAYERS.value: _featured_players,
}


# Person features only one role can use. A meter for something your role can't
# use is noise ("Watchlist players 0 · no limit" on a player's Billing page,
# "Highlight videos" on a coach's), so used_by answers None for everyone else
# and the page draws no meter. Display only: HighlightService and
# WatchlistService still check the role and count for themselves.
# User.Role values, spelled out: models are imported inside functions here.
_PLAYER = "player"
_COACH = "coach"
_SCOUT = "scout"

_ROLES = {
    FeatureKey.PERSON_HIGHLIGHTS.value: (_PLAYER,),
    FeatureKey.PERSON_TRAINING_ROUTINES.value: (_PLAYER,),
    FeatureKey.PERSON_WATCHLIST_PLAYERS.value: (_COACH, _SCOUT),
}


def _role_of(account):
    """
    The person's role: from the User the caller already loaded
    (``account_for_user`` / ``account_for_actor`` carry it), else one query.
    """
    role = getattr(account.obj, "role", None)
    if role is not None:
        return role

    from apps.accounts.models import User

    return (
        User.objects.filter(id=account.id)
        .values_list("role", flat=True)
        .first()
    )


def used_by(account, key):
    key = str(key)
    counter = _COUNTERS.get(key)
    if counter is None:
        return None

    roles = _ROLES.get(key)
    if roles is not None and _role_of(account) not in roles:
        return None

    return counter(account)
