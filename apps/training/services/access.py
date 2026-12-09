"""
Who may train, the player's lock, and what their plan opens.

WHO: a PERSON acting as themselves whose role is player. An org actor (or no
actor) is told to switch to their personal account (``switch_to_personal``);
a coach, scout or org_user is told training is for players
(``players_only``).

THE WRITE SHAPE, in every limited write:

    user = require_player(actor)                # 403 first
    ... validate the payload ...
    with transaction.atomic():
        user = lock_user(user)                  # the FIRST lock
        check_limit(...) / require(...)         # under that lock
        ... write ...

One lock per player (their own User row, as highlights and scouting do), so
two creates racing at 2 of 3 queue in one place and the second one counts the
first one's routine.
"""

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.sports.models import UserSport
from apps.training import catalog
from apps.training.errors import players_only, switch_to_personal


def require_player(actor):
    """The player acting as themselves, or 403."""
    if actor is None or not actor.is_user or actor.user is None:
        raise switch_to_personal()
    if actor.user.role != User.Role.PLAYER:
        raise players_only()
    return actor.user


def lock_user(user):
    """
    The player's User row, locked, and still a player. An actor is as old as
    its request: the role is read again under the lock.
    """
    locked = User.objects.select_for_update().filter(id=user.id).first()
    if locked is None or locked.role != User.Role.PLAYER:
        raise players_only()
    return locked


def account_of(user):
    return entitlements.account_for_user(user)


def has_pro_library(user) -> bool:
    return entitlements.is_enabled(account_of(user), FeatureKey.PERSON_TRAINING_PRO_LIBRARY)


def require_pro_library(user):
    """``PlanFeatureRequired`` unless the player has the Pro drills."""
    entitlements.require(account_of(user), FeatureKey.PERSON_TRAINING_PRO_LIBRARY)


def card_designs_allowed(user) -> list:
    if entitlements.is_enabled(account_of(user), FeatureKey.PERSON_TRAINING_CARD_DESIGNS):
        return list(catalog.CARD_DESIGN_KEYS)
    return list(catalog.FREE_CARD_DESIGNS)


def history_days(user):
    """The days of history the plan shows; None = all of it."""
    return entitlements.limit_of(account_of(user), FeatureKey.PERSON_TRAINING_HISTORY_DAYS)


def player_sports(user) -> list:
    """The player's own UserSport rows, primary first."""
    return list(
        UserSport.objects.filter(user=user)
        .select_related("sport")
        .order_by("-is_primary", "created_at")
    )


def primary_sport_id(sports):
    """The primary sport's id from :func:`player_sports`, else the first, else None."""
    return sports[0].sport_id if sports else None
