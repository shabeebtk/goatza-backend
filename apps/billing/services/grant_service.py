"""
Giving an account a plan, or an exception for one feature — and ending either.

The admin uses the same model rules through its forms; this is the door for
code (tests, support scripts, Phase 2). Every write saves the instance rather
than using ``update()``, because the signals on save are what clear the
account's cache and re-sync its badge.

NOTHING IS EVER TAKEN AWAY HERE. Ending a grant changes what the account may
ADD from now on; what it already has stays.
"""

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import MEMBERSHIP
from apps.billing.entitlements import PERSON
from apps.billing.models import (
    Feature,
    FeatureOverride,
    Plan,
    PlanFeature,
    PlanGrant,
)
from apps.organization.models import Organization


def _account_fields(account) -> dict:
    if account.kind == PERSON:
        return {"user_id": account.id}
    return {"organization_id": account.id}


def _lock(account):
    """The account's own row: two overrides sent together queue behind it."""
    model = User if account.kind == PERSON else Organization
    model.objects.select_for_update(no_key=True).filter(pk=account.id).first()


def grant_plan(account, plan_key, *, starts_at=None, ends_at=None, reason="",
               created_by=None) -> PlanGrant:
    plan = Plan.objects.get(key=str(plan_key))
    grant = PlanGrant(
        plan=plan,
        ends_at=ends_at,
        reason=reason,
        created_by=created_by,
        **_account_fields(account),
    )
    if starts_at is not None:
        grant.starts_at = starts_at
    grant.save()
    return grant


def end_grant(grant, now=None) -> PlanGrant:
    """Over as of now. Ending one that is already over changes nothing."""
    if grant.revoked_at is None:
        grant.revoked_at = now or timezone.now()
        grant.save(update_fields=["revoked_at"])
    return grant


def set_override(account, key, *, enabled=None, limit=None, no_limit=False,
                 ends_at=None, reason="", created_by=None) -> FeatureOverride:
    """
    One active override per account and feature: a second one is refused with
    a ValidationError (``FeatureOverride.clean``), under the account's lock so
    two at once cannot both find none.
    """
    with transaction.atomic():
        _lock(account)
        override = FeatureOverride(
            feature=Feature.objects.get(key=str(key)),
            enabled=enabled,
            limit=limit,
            no_limit=no_limit,
            ends_at=ends_at,
            reason=reason,
            created_by=created_by,
            **_account_fields(account),
        )
        override.save()
    return override


def end_override(override, now=None) -> FeatureOverride:
    """Over as of now. Ending one that is already over changes nothing."""
    if override.is_active:
        override.ends_at = now or timezone.now()
        override.save(update_fields=["ends_at"])
    return override


def ensure_plan_features(plan) -> int:
    """
    A row for every feature of the plan's audience, so the admin has something
    to edit. A new row says exactly what having no row meant (not included), so
    this changes nobody's plan, and no badge needs re-syncing for it.

    Never for a credits plan (``Plan.kind``): it includes no features, and
    PlanFeature.clean refuses one (bulk_create here would skip that check).
    """
    if plan.kind != MEMBERSHIP:
        return 0
    have = set(plan.plan_features.values_list("feature_id", flat=True))
    missing = [
        PlanFeature(
            plan=plan,
            feature=feature,
            enabled=False,
            limit=0 if feature.is_limit else None,
        )
        for feature in Feature.objects.filter(audience=plan.audience)
        if feature.id not in have
    ]
    PlanFeature.objects.bulk_create(missing)
    return len(missing)
