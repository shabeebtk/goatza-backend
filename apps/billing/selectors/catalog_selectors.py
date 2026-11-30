"""
The reads behind ``apps.billing.entitlements``: the catalog snapshot and one
account's subscriptions, grants and overrides. Nothing outside this app reads
them.

THE SNAPSHOT IS ONE CACHE ENTRY, so every lookup in a request answers from the
same moment, and the whole catalog costs one cache read instead of a query per
feature. An account's rows are a second entry. Both live 300 s and are cleared
by ``apps.billing.signals`` the moment a row changes.

NEVER RAISE BECAUSE OF THE CACHE. ``ResilientRedisCache`` already turns a Redis
failure into a miss; anything else a cache backend can throw, and an entry of a
shape this code does not recognise (written by another deploy), is also a miss
here. A miss reads Postgres, which is the truth.

What is cached is plain dicts and not the classes below, for the same reason:
a class renamed or reshaped in a deploy must not be what unpickles the entry a
previous deploy wrote.
"""

import logging
from dataclasses import dataclass, field

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from apps.billing import catalog as code_catalog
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
from utils.cache_keys import CacheKeys

logger = logging.getLogger(__name__)

CACHE_TTL = 300

# ---------------------------------------------------------------------
# Saying something is wrong, once
# ---------------------------------------------------------------------

_logged = set()


def log_once(what, message, *args, exc_info=False):
    """
    ERROR, once per process per ``what`` (Sentry raises an event for it). The
    thing being reported is usually true on every request, and a line per
    request would bury it.
    """
    if what in _logged:
        return
    _logged.add(what)
    logger.error(message, *args, exc_info=exc_info)


def forget_logged():
    """For tests."""
    _logged.clear()


# ---------------------------------------------------------------------
# The cache, which may fail
# ---------------------------------------------------------------------

def _cache_get(key):
    try:
        return cache.get(key)
    except Exception:
        log_once(
            "cache:read", "billing | cache read failed, using Postgres | key=%s",
            key, exc_info=True,
        )
        return None


def _cache_set(key, value):
    try:
        cache.set(key, value, CACHE_TTL)
    except Exception:
        log_once(
            "cache:write", "billing | cache write failed | key=%s",
            key, exc_info=True,
        )


def _cache_delete(*keys):
    try:
        cache.delete_many(list(keys))
    except Exception:
        # The entry then lives out its 300 s, so a change takes that long.
        log_once(
            "cache:delete", "billing | cache clear failed | keys=%s",
            keys, exc_info=True,
        )


def bust_catalog():
    _cache_delete(CacheKeys.billing_catalog(), CacheKeys.billing_public_plans())


def bust_account(kind, account_id):
    _cache_delete(CacheKeys.billing_account(kind, account_id))


# ---------------------------------------------------------------------
# The catalog snapshot
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class FeatureInfo:
    """One feature as the snapshot knows it. ``missing`` = no row in Postgres."""

    key: str
    audience: str
    kind: str
    name: str
    unit: str = ""
    unit_singular: str = ""
    limit_message: str = ""
    enforced: bool = True
    is_available: bool = True
    default_enabled: bool = False
    default_limit: int | None = None
    show_on_pricing: bool = True
    sort_order: int = 0
    missing: bool = False

    @property
    def is_limit(self):
        return self.kind == code_catalog.LIMIT

    @property
    def default(self):
        return self.default_limit if self.is_limit else self.default_enabled

    @classmethod
    def from_code(cls, key):
        """What to use when the row is gone: the catalog file's own entry."""
        entry = code_catalog.code_feature(key)
        if entry is None:
            return None
        return cls(
            key=entry["key"],
            audience=entry["audience"],
            kind=entry["kind"],
            name=entry["name"],
            unit=entry["unit"],
            unit_singular=entry["unit_singular"],
            limit_message=entry["limit_message"],
            is_available=entry["is_available"],
            default_enabled=entry["default_enabled"],
            default_limit=entry["default_limit"],
            missing=True,
        )


@dataclass(frozen=True)
class PlanSnapshot:
    id: str
    key: str
    audience: str
    name: str
    tagline: str
    tier: str
    is_default: bool
    is_public: bool
    sort_order: int
    # feature key → {"enabled", "limit", "display"}
    values: dict
    # [{"currency", "interval", "amount"}], active only
    prices: list
    # "membership" | "credits" (Plan.kind). A credits plan never gives a
    # plan, a feature or the badge; monthly_credits is its credits a month.
    kind: str
    monthly_credits: int | None

    @property
    def is_membership(self):
        return self.kind == code_catalog.MEMBERSHIP

    def price(self, interval="month", currency="INR"):
        return next(
            (
                price for price in self.prices
                if price["interval"] == interval and price["currency"] == currency
            ),
            None,
        )


@dataclass(frozen=True)
class CatalogSnapshot:
    plans_live: bool
    pricing_visible: bool
    subscriptions_open: bool
    features: dict                                     # key → FeatureInfo
    plans: list = field(default_factory=list)          # PlanSnapshot, sorted
    credits_open: bool = False
    boosts_open: bool = False

    @classmethod
    def from_dict(cls, data):
        return cls(
            plans_live=data["settings"]["plans_live"],
            pricing_visible=data["settings"]["pricing_visible"],
            subscriptions_open=data["settings"]["subscriptions_open"],
            credits_open=data["settings"]["credits_open"],
            boosts_open=data["settings"]["boosts_open"],
            features={
                row["key"]: FeatureInfo(**row) for row in data["features"]
            },
            plans=[PlanSnapshot(**row) for row in data["plans"]],
        )

    def plan_by_id(self, plan_id):
        return next((plan for plan in self.plans if plan.id == plan_id), None)

    def default_plan(self, audience):
        # Membership only (Plan.kind): Plan.clean already refuses a default
        # credits plan, and a row edited past it must not become everyone's.
        return next(
            (
                plan for plan in self.plans
                if plan.audience == audience
                and plan.is_default
                and plan.is_membership
            ),
            None,
        )


def load_catalog() -> dict:
    """The snapshot's plain form, from Postgres. Five small queries."""
    # Read, never created here: no row means every switch is off.
    settings_row = BillingSettings.objects.filter(
        pk=BillingSettings.SOLO_PK
    ).first()

    features = list(Feature.objects.order_by("sort_order", "key"))
    key_by_id = {feature.id: feature.key for feature in features}

    values = {}
    for row in PlanFeature.objects.all():
        key = key_by_id.get(row.feature_id)
        if key is None:
            continue  # created between the two reads; the next load has it
        values.setdefault(row.plan_id, {})[key] = {
            "enabled": row.enabled,
            "limit": row.limit,
            "display": row.display,
        }

    prices = {}
    for row in PlanPrice.objects.filter(is_active=True).order_by(
        "currency", "interval"
    ):
        prices.setdefault(row.plan_id, []).append({
            "currency": row.currency,
            "interval": row.interval,
            "amount": row.amount,
        })

    return {
        "settings": {
            "plans_live": bool(settings_row and settings_row.plans_live),
            "pricing_visible": bool(
                settings_row and settings_row.pricing_visible
            ),
            "subscriptions_open": bool(
                settings_row and settings_row.subscriptions_open
            ),
            "credits_open": bool(settings_row and settings_row.credits_open),
            "boosts_open": bool(settings_row and settings_row.boosts_open),
        },
        "features": [
            {
                "key": feature.key,
                "audience": feature.audience,
                "kind": feature.kind,
                "name": feature.name,
                "unit": feature.unit,
                "unit_singular": feature.unit_singular,
                "limit_message": feature.limit_message,
                "enforced": feature.enforced,
                "is_available": feature.is_available,
                "default_enabled": feature.default_enabled,
                "default_limit": feature.default_limit,
                "show_on_pricing": feature.show_on_pricing,
                "sort_order": feature.sort_order,
            }
            for feature in features
        ],
        "plans": [
            {
                "id": str(plan.id),
                "key": plan.key,
                "audience": plan.audience,
                "name": plan.name,
                "tagline": plan.tagline,
                "tier": plan.tier,
                "is_default": plan.is_default,
                "is_public": plan.is_public,
                "sort_order": plan.sort_order,
                "values": values.get(plan.id, {}),
                "prices": prices.get(plan.id, []),
                "kind": plan.kind,
                "monthly_credits": plan.monthly_credits,
            }
            for plan in Plan.objects.order_by("sort_order", "key")
        ],
    }


def get_catalog(fresh=False) -> CatalogSnapshot:
    """
    The whole catalog. ``fresh=True`` skips the cache both ways, for a write
    that outlives it (the Pro badge column).
    """
    if not fresh:
        cached = _cache_get(CacheKeys.billing_catalog())
        if cached is not None:
            try:
                return CatalogSnapshot.from_dict(cached)
            except Exception:
                log_once(
                    "cache:shape",
                    "billing | unreadable catalog entry, using Postgres",
                    exc_info=True,
                )

    data = load_catalog()
    if not fresh:
        _cache_set(CacheKeys.billing_catalog(), data)
    return CatalogSnapshot.from_dict(data)


# ---------------------------------------------------------------------
# One account's subscriptions, grants and overrides
# ---------------------------------------------------------------------
#
# Cached with their dates, and the dates are checked when they are READ: a
# grant that starts or runs out inside the 300 s is right the moment it does,
# and so is a subscription that starts later or a cancelled one whose paid
# period ends.

ACCOUNT_ROW_KINDS = frozenset({"subscriptions", "grants", "overrides"})


def _subscription_row(subscription) -> dict:
    return {
        "id": str(subscription.id),
        "plan_id": str(subscription.plan_id),
        # Plan.kind: entitlements reads "membership" rows only. A credits
        # subscription is cached too, and decides nothing.
        "kind": subscription.plan.kind,
        "status": subscription.status,
        "starts_at": subscription.starts_at,
        "current_period_end": subscription.current_period_end,
        "created_at": subscription.created_at,
    }


def _grant_row(grant) -> dict:
    return {
        "plan_id": str(grant.plan_id),
        "starts_at": grant.starts_at,
        "ends_at": grant.ends_at,
    }


def _override_row(override) -> dict:
    return {
        "feature_key": override.feature.key,
        "enabled": override.enabled,
        "limit": override.limit,
        "no_limit": override.no_limit,
        "ends_at": override.ends_at,
    }


def load_account_rows(kind, ids) -> dict:
    """
    ``{str(id): {"subscriptions": [...], "grants": [...], "overrides": [...]}}``
    for many accounts of one kind, from Postgres in three queries. Every id
    asked for is in the answer.

    Subscriptions that give their plan or will (``Subscription.live_q``: one
    that starts later is included), newest first. Grants not revoked and not
    over (one still to come is included), newest start first.
    """
    now = timezone.now()
    not_over = Q(ends_at__isnull=True) | Q(ends_at__gt=now)
    column = "user_id" if kind == code_catalog.PERSON else "organization_id"
    where = {f"{column}__in": list(ids)}
    rows = {
        str(pk): {"subscriptions": [], "grants": [], "overrides": []}
        for pk in ids
    }

    subscriptions = (
        Subscription.objects
        .filter(Subscription.live_q(now), **where)
        .select_related("plan")
        .order_by("-created_at", "-id")
    )
    for subscription in subscriptions:
        rows[str(getattr(subscription, column))]["subscriptions"].append(
            _subscription_row(subscription)
        )

    grants = (
        PlanGrant.objects
        .filter(not_over, revoked_at__isnull=True, **where)
        .order_by("-starts_at", "-created_at", "-id")
    )
    for grant in grants:
        rows[str(getattr(grant, column))]["grants"].append(_grant_row(grant))

    overrides = (
        FeatureOverride.objects
        .filter(not_over, **where)
        .select_related("feature")
        .order_by("-created_at", "-id")
    )
    for override in overrides:
        rows[str(getattr(override, column))]["overrides"].append(
            _override_row(override)
        )

    return rows


def _is_current_shape(cached) -> bool:
    """
    An entry this deploy can read. One a previous deploy wrote without
    subscriptions (Phase 1), or with subscription rows that carry no "kind"
    (before Phase 4A), is a miss: without the kind, a credits subscription
    would read as a membership.
    """
    if not isinstance(cached, dict) or not ACCOUNT_ROW_KINDS <= set(cached):
        return False
    rows = cached.get("subscriptions")
    return isinstance(rows, list) and all(
        isinstance(row, dict) and "kind" in row for row in rows
    )


def get_account_rows(kind, account_id, fresh=False) -> dict:
    key = CacheKeys.billing_account(kind, account_id)

    if not fresh:
        cached = _cache_get(key)
        if _is_current_shape(cached):
            return cached

    rows = load_account_rows(kind, [account_id])[str(account_id)]
    if not fresh:
        _cache_set(key, rows)
    return rows


# ---------------------------------------------------------------------
# GET /public/billing/plans
# ---------------------------------------------------------------------

def _public_feature(plan, feature) -> dict:
    """
    The plan's OWN value, "Soon" features included: pricing says what Pro will
    have, and ``available`` says it isn't here yet. A missing row is "not
    included", like everywhere.
    """
    row = plan.values.get(feature.key, {})
    limit = row.get("limit", 0) if feature.is_limit else None

    return {
        "key": feature.key,
        "name": feature.name,
        "kind": feature.kind,
        "unit": feature.unit,
        "available": feature.is_available,
        "enabled": (
            limit is None or limit > 0 if feature.is_limit
            else row.get("enabled", False)
        ),
        "limit": limit,
        "display": row.get("display", ""),
    }


def _public_plan(plan, features) -> dict:
    return {
        "key": plan.key,
        "name": plan.name,
        "tagline": plan.tagline,
        "tier": plan.tier,
        "is_default": plan.is_default,
        "prices": plan.prices,
        "features": [_public_feature(plan, feature) for feature in features],
    }


def build_public_plans(snapshot) -> dict:
    def plans_for(audience):
        if not snapshot.pricing_visible:
            return []
        features = [
            feature for feature in snapshot.features.values()
            if feature.audience == audience and feature.show_on_pricing
        ]
        # Membership plans only (Plan.kind): credits plans are sold from the
        # wallet, never on /pricing.
        return [
            _public_plan(plan, features)
            for plan in snapshot.plans
            if plan.audience == audience
            and plan.is_public
            and plan.is_membership
        ]

    return {
        "pricing_visible": snapshot.pricing_visible,
        "subscriptions_open": snapshot.subscriptions_open,
        "plans": {
            code_catalog.PERSON: plans_for(code_catalog.PERSON),
            code_catalog.ORGANIZATION: plans_for(code_catalog.ORGANIZATION),
        },
    }


def public_plans() -> dict:
    key = CacheKeys.billing_public_plans()
    cached = _cache_get(key)
    if cached is not None:
        return cached

    # From Postgres and not from the snapshot entry: this is its own entry, and
    # filling one from the other would let it live 600 s instead of 300.
    data = build_public_plans(get_catalog(fresh=True))
    _cache_set(key, data)
    return data
