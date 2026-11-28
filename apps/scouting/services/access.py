"""
Who may use scouting, the owner's lock, and the lazily-created default list.

WHO: a PERSON acting as themselves whose role is coach or scout. An org actor
is told to switch to their personal account (``switch_to_personal``); a player
or an org_user is told the tools are for coaches and scouts (``not_a_scout``).

THE WRITE SHAPE, in every service:

    user = require_scout(actor)                 # 403 first
    ... validate the payload ...
    with transaction.atomic():
        owner = lock_owner(user)                # the FIRST lock, every write
        require_pro(owner) / check_limit(...)   # under that lock
        ... write ...

One lock per owner — their own User row, as highlights do for their limit —
so two adds racing at 24 of 25 queue in one place and the second one counts
the first one's entry.
"""

from django.db import IntegrityError, transaction

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.scouting.errors import not_a_scout, switch_to_personal
from apps.scouting.models import Watchlist

SCOUT_ROLES = (User.Role.COACH, User.Role.SCOUT)


def require_scout(actor):
    """The coach or scout acting as themselves, or 403."""
    if actor is None or not actor.is_user or actor.user is None:
        raise switch_to_personal()
    if actor.user.role not in SCOUT_ROLES:
        raise not_a_scout()
    return actor.user


def lock_owner(user):
    """
    The owner's User row, locked, and still a coach or scout. An actor is as
    old as its request: the role is read again under the lock.
    """
    locked = User.objects.select_for_update().filter(id=user.id).first()
    if locked is None or locked.role not in SCOUT_ROLES:
        raise not_a_scout()
    return locked


def account_of(owner):
    return entitlements.account_for_user(owner)


def has_pro_tools(owner) -> bool:
    return entitlements.is_enabled(account_of(owner), FeatureKey.PERSON_SCOUT_TOOLS)


def require_pro(owner):
    """``PlanFeatureRequired`` unless the owner has person.scout_tools."""
    entitlements.require(account_of(owner), FeatureKey.PERSON_SCOUT_TOOLS)


def ensure_default_list(owner):
    """
    The owner's default list, created on first use ("My watchlist").

    Reads call it without the owner's lock, so a first read and a first write
    can race: the loser's insert fails on the one-default constraint inside a
    savepoint, and both then read the row that exists.
    """
    existing = Watchlist.objects.filter(owner=owner, is_default=True).first()
    if existing is not None:
        return existing

    try:
        with transaction.atomic():
            return Watchlist.objects.create(
                owner=owner,
                name=Watchlist.DEFAULT_NAME,
                is_default=True,
                order=0,
            )
    except IntegrityError:
        return Watchlist.objects.get(owner=owner, is_default=True)
