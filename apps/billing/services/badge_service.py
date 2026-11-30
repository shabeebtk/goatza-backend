"""
The Pro badge, written onto the account: ``User.is_pro`` / ``Organization.is_pro``.

DENORMALIZED ON PURPOSE. The badge sits beside an avatar, and an avatar is in
every row of every feed; asking entitlements per row would be a query per row.
So the answer is a column, and this module is the only thing that writes it:

    is_pro = plans_live AND is_enabled(account, <person|org>.pro_badge)

WHEN IT IS WRITTEN. A subscription, grant or override saved or deleted
re-syncs its own account, after commit (``signals.py``). A change to the
switchboard, a feature or a plan's values re-syncs everybody who could be
affected, as a job. And the hourly beat entry does the same, because a grant
that simply runs out changes nothing in the database for a signal to hear, and
neither does a cancelled subscription whose paid period ends, or a switch that
starts when it does.

READS POSTGRES, never the caches: a stale entry would otherwise be written into
a column that outlives it.

Every write is an ``update()`` filtered on the opposite value, so a run that
changes nothing writes nothing, and running it twice is the same as once.
"""

import logging
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import MEMBERSHIP
from apps.billing.entitlements import ORGANIZATION, PERSON, Account, Reader
from apps.billing.models import FeatureOverride, PlanGrant, Subscription
from apps.billing.selectors.catalog_selectors import (
    get_catalog,
    load_account_rows,
)
from apps.organization.models import Organization

logger = logging.getLogger(__name__)

BATCH_SIZE = 500

# How long after a subscription stops giving access its account is still
# looked at, so a run that was missed (a worker down for a day) still takes
# the badge off.
RECENTLY_ENDED = timedelta(days=2)

_MODELS = {PERSON: User, ORGANIZATION: Organization}
_COLUMNS = {PERSON: "user_id", ORGANIZATION: "organization_id"}


def _write(kind, ids, value) -> int:
    if not ids:
        return 0
    return (
        _MODELS[kind].objects
        .filter(pk__in=ids, is_pro=not value)
        .update(is_pro=value)
    )


def sync_badge(account) -> int:
    """One account. Returns how many rows changed (0 or 1)."""
    value = Reader(account, fresh=True).is_pro()
    return _write(account.kind, [account.id], value)


def _candidate_ids(kind) -> list:
    """
    Whoever has the badge now, plus whoever has something that could give it,
    plus whoever's subscription stopped giving it in the last two days.

    Membership subscriptions only (``Plan.kind``): a credits subscription
    never gives the badge, so its account is not a candidate for it.
    """
    now = timezone.now()
    column = _COLUMNS[kind]
    ended_since = now - RECENTLY_ENDED

    ids = set(
        _MODELS[kind].objects.filter(is_pro=True).values_list("pk", flat=True)
    )
    ids.update(
        Subscription.objects
        .filter(
            Subscription.access_q(now)
            | Q(current_period_end__gt=ended_since, current_period_end__lte=now)
            | Q(ended_at__gt=ended_since),
            plan__kind=MEMBERSHIP,
            **{f"{column}__isnull": False},
        )
        .values_list(column, flat=True)
    )
    ids.update(
        PlanGrant.objects
        .filter(PlanGrant.active_q(now), **{f"{column}__isnull": False})
        .values_list(column, flat=True)
    )
    ids.update(
        FeatureOverride.objects
        .filter(FeatureOverride.active_q(now), **{f"{column}__isnull": False})
        .values_list(column, flat=True)
    )
    return sorted(ids)


def sync_all_badges() -> int:
    """
    Every account that has the badge or could have it. Returns rows changed.

    One read of the catalog and three queries per batch of accounts, so the
    cost follows the number of Pro accounts and not the number of accounts.
    """
    catalog = get_catalog(fresh=True)
    changed = 0

    for kind in (PERSON, ORGANIZATION):
        ids = _candidate_ids(kind)

        for start in range(0, len(ids), BATCH_SIZE):
            batch = ids[start:start + BATCH_SIZE]
            rows = load_account_rows(kind, batch)
            pro, not_pro = [], []

            for pk in batch:
                reader = Reader(
                    Account(kind=kind, id=pk),
                    catalog=catalog,
                    rows=rows[str(pk)],
                )
                (pro if reader.is_pro() else not_pro).append(pk)

            changed += _write(kind, pro, True)
            changed += _write(kind, not_pro, False)

    if changed:
        logger.info("[BILLING] badges synced | changed=%s", changed)
    return changed
