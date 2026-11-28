"""
Clears the caches and re-syncs the Pro badge whenever a billing row changes —
connected in BillingConfig.ready(), so an admin edit and a shell edit both do.

Everything runs after commit. A cache cleared before the commit would be filled
again, with the old rows, by whichever request came in between.

``update()`` and ``bulk_create()`` send no signals. The seed uses them on
purpose and calls ``catalog_changed`` once itself; anything else that writes
these tables in bulk must too.
"""

import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save

from apps.billing.entitlements import Account
from apps.billing.models import (
    BillingSettings,
    Feature,
    FeatureOverride,
    Plan,
    PlanFeature,
    PlanGrant,
    PlanPrice,
    Subscription,
)
from apps.billing.selectors.catalog_selectors import bust_account, bust_catalog
from utils.background_jobs import enqueue

logger = logging.getLogger(__name__)


def _sync_badges_later():
    from apps.billing.tasks import sync_badges

    # enqueue defers itself to on_commit, AFTER the cache clear registered
    # before it.
    enqueue(sync_badges)


def catalog_changed(badges=True):
    """The catalog's rows changed: clear it and, when it could matter, re-sync."""
    transaction.on_commit(bust_catalog)
    if badges:
        _sync_badges_later()


def _on_catalog_row(sender, **kwargs):
    # A plan's own columns and a price cannot change what an account has, so
    # those only clear the cache.
    catalog_changed(badges=sender in (BillingSettings, Feature, PlanFeature))


def _on_account_row(sender, instance, **kwargs):
    kind, account_id = instance.account_key

    def after_commit():
        from apps.billing.services.badge_service import sync_badge

        bust_account(kind, account_id)
        sync_badge(Account(kind=kind, id=account_id))

    # robust: the row is saved by now, and a badge that could not be written
    # is put right by the hourly sync. It must not answer 500 for it (nor a
    # webhook: a 500 there makes the provider redeliver for nothing).
    transaction.on_commit(after_commit, robust=True)


def _connect():
    for model in (Feature, Plan, PlanFeature, PlanPrice, BillingSettings):
        for signal, name in ((post_save, "save"), (post_delete, "delete")):
            signal.connect(
                _on_catalog_row,
                sender=model,
                dispatch_uid=f"billing.catalog.{model.__name__}.{name}",
            )
    # A subscription decides the plan like a grant does, so it clears and
    # re-syncs the same way. A Payment decides nothing and has no signal.
    for model in (Subscription, PlanGrant, FeatureOverride):
        for signal, name in ((post_save, "save"), (post_delete, "delete")):
            signal.connect(
                _on_account_row,
                sender=model,
                dispatch_uid=f"billing.account.{model.__name__}.{name}",
            )


_connect()
