"""
What an account's plan lets it do — THE one module every check goes through.

The same idea as ``apps.organization.permissions``: a feature is a KEY
(``FeatureKey``), its values are rows the founder edits, and no service ever
compares a plan name or a tier. Two different questions, two different modules:
permissions ask "may this MEMBER do it", entitlements ask "does this ACCOUNT's
plan include it".

HOW A VALUE IS FOUND, first match wins:

    1. the feature's row is missing      → the catalog file's default, ERROR once
    2. plans are off, or the feature is
       not enforced                      → the feature's default (today's behaviour)
    3. a switch that isn't available     → off
    4. an active FeatureOverride         → its value
    5. the account's plan                → its PlanFeature (no row = off / 0)

THE ACCOUNT'S PLAN (``Reader.plan``), first match wins: the newest
subscription that ``gives_access`` now, then the latest-starting active grant,
then the audience's default plan. This is the only place that decides it;
nothing else reads ``Subscription.status`` to gate anything.

MEMBERSHIP ONLY. A credits plan (``Plan.kind`` "credits", autopay boost
credits) never gives a plan, a feature or the badge: every plan read here
skips it, beside a membership or alone.

THE RULES THIS FILE HOLDS:

  * Missing data never blocks anyone. No feature row, no plan row, no cache:
    all of them fall back to the default and say so once at ERROR. Nothing
    here raises into a request except PlanLimitReached / PlanFeatureRequired,
    which is the point of calling it.
  * Limits only stop ADDING. ``check_limit`` is asked before a create and
    nowhere else, so an account over its limit keeps everything it has.
  * The code's own ceilings stay. ``min(plan limit, ceiling)``, None = no limit.
  * Never read from a ranking, a search or a list query. Paying changes what an
    account may make, never where it appears.
"""

from dataclasses import dataclass, field

from django.utils import timezone

from apps.billing import catalog as code_catalog
from apps.billing.catalog import FeatureKey
from apps.billing.errors import PlanFeatureRequired, PlanLimitReached
from apps.billing.models import gives_access
from apps.billing.selectors.catalog_selectors import (
    FeatureInfo,
    get_account_rows,
    get_catalog,
    log_once,
)

PERSON = code_catalog.PERSON
ORGANIZATION = code_catalog.ORGANIZATION

# What check_limit answers when the refusal is the caller's own.
CEILING = "ceiling"

# Where a value came from (see the resolution order above).
FROM_DEFAULT = "default"
FROM_UNAVAILABLE = "unavailable"
FROM_OVERRIDE = "override"
FROM_PLAN = "plan"

# Where the plan came from (``Reader.plan``).
PLAN_FROM_SUBSCRIPTION = "subscription"
PLAN_FROM_GRANT = "grant"
PLAN_FROM_DEFAULT = "default"

MEMBERSHIP = code_catalog.MEMBERSHIP

PRO_BADGE = {
    PERSON: FeatureKey.PERSON_PRO_BADGE,
    ORGANIZATION: FeatureKey.ORG_PRO_BADGE,
}


# ---------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class Account:
    """Who a plan belongs to: one person or one organization."""

    kind: str
    id: object
    obj: object = field(default=None, compare=False, repr=False)


def account_for_user(user) -> Account:
    return Account(kind=PERSON, id=user.id, obj=user)


def account_for_org(organization) -> Account:
    return Account(kind=ORGANIZATION, id=organization.id, obj=organization)


def account_for_actor(actor) -> Account:
    """An org actor is the org, whoever is acting. A user actor is the person."""
    if actor.is_org:
        return account_for_org(actor.organization)
    return account_for_user(actor.user)


@dataclass(frozen=True)
class PlanInfo:
    key: str
    name: str
    tier: str
    is_default: bool
    source: str  # "subscription" | "grant" | "default"


# ---------------------------------------------------------------------
# One consistent read
# ---------------------------------------------------------------------

class Reader:
    """
    One account against one snapshot of the catalog, so every answer in a call
    comes from the same moment. ``fresh`` reads Postgres; ``catalog`` and
    ``rows`` let a caller that loaded many accounts hand theirs in.
    """

    def __init__(self, account, *, catalog=None, rows=None, fresh=False):
        self.account = account
        self.catalog = catalog if catalog is not None else get_catalog(fresh)
        self._rows = rows
        self._fresh = fresh
        self._now = timezone.now()

    @property
    def rows(self):
        if self._rows is None:
            self._rows = get_account_rows(
                self.account.kind, self.account.id, fresh=self._fresh
            )
        return self._rows

    # ---- the plan ----

    def _subscribed_plan(self):
        # Newest first; a row from a cache entry written before this field
        # existed has none, which is a miss in get_account_rows anyway.
        for subscription in self.rows.get("subscriptions", ()):
            # Plan.kind: a credits subscription never gives a plan.
            if subscription.get("kind") != MEMBERSHIP:
                continue
            if not gives_access(
                subscription["status"],
                subscription["starts_at"],
                subscription["current_period_end"],
                self._now,
            ):
                continue
            plan = self.catalog.plan_by_id(subscription["plan_id"])
            if self._gives(plan):
                return plan
        return None

    def _gives(self, plan):
        """A plan that may be this account's: its audience, and a membership."""
        return (
            plan is not None
            and plan.audience == self.account.kind
            and plan.is_membership
        )

    def _active_grant_plan(self):
        for grant in self.rows["grants"]:  # newest start first
            if grant["starts_at"] > self._now:
                continue
            if grant["ends_at"] is not None and grant["ends_at"] <= self._now:
                continue
            plan = self.catalog.plan_by_id(grant["plan_id"])
            if self._gives(plan):
                return plan
        return None

    def plan(self):
        """
        ``(PlanSnapshot or None, source)``. None = the default plan is missing.

        THE ONLY PLACE THAT DECIDES WHICH PLAN, first match wins:

        1. the newest subscription that ``gives_access`` now → "subscription"
        2. the latest-starting active grant                  → "grant"
        3. the audience's default plan                       → "default"

        A subscription whose plan row is gone, is for the other audience, or
        is a credits plan (``Plan.kind``), is skipped rather than trusted.
        """
        subscribed = self._subscribed_plan()
        if subscribed is not None:
            return subscribed, PLAN_FROM_SUBSCRIPTION

        granted = self._active_grant_plan()
        if granted is not None:
            return granted, PLAN_FROM_GRANT

        plan = self.catalog.default_plan(self.account.kind)
        if plan is None:
            log_once(
                f"plan:{self.account.kind}",
                "billing | no default plan for %s, using feature defaults",
                self.account.kind,
            )
        return plan, PLAN_FROM_DEFAULT

    def plan_info(self) -> PlanInfo:
        plan, source = self.plan()
        if plan is None:
            seeded = code_catalog.default_plan(self.account.kind)
            return PlanInfo(
                key=seeded["key"], name=seeded["name"], tier=seeded["tier"],
                is_default=True, source=source,
            )
        return PlanInfo(
            key=plan.key, name=plan.name, tier=plan.tier,
            is_default=plan.is_default, source=source,
        )

    # ---- one feature ----

    def feature(self, key) -> FeatureInfo:
        key = str(key)
        feature = self.catalog.features.get(key)
        if feature is not None:
            return feature

        log_once(
            f"feature:{key}",
            "billing | feature row missing, using its default | key=%s", key,
        )
        feature = FeatureInfo.from_code(key)
        if feature is None:
            # Not a key this code knows either. Nothing to go on, so nothing
            # is limited and nothing is switched on.
            feature = FeatureInfo(
                key=key, audience=self.account.kind, kind=code_catalog.LIMIT,
                name=key, missing=True,
            )
        return feature

    def _override(self, feature):
        for override in self.rows["overrides"]:
            if override["feature_key"] != feature.key:
                continue
            if override["ends_at"] is not None and override["ends_at"] <= self._now:
                continue
            if feature.is_limit:
                # A row that says nothing is not an exception.
                if override["no_limit"]:
                    return True, None
                if override["limit"] is not None:
                    return True, override["limit"]
            elif override["enabled"] is not None:
                return True, override["enabled"]
        return False, None

    def in_force(self, feature) -> bool:
        """Whether plans decide this feature at all (steps 1 and 2)."""
        if feature.audience != self.account.kind:
            # A person asked about an org feature, or the other way round: a
            # bug in the caller, and not something to refuse a request over.
            log_once(
                f"audience:{feature.key}",
                "billing | %s asked about %s", self.account.kind, feature.key,
            )
            return False
        return (
            not feature.missing
            and self.catalog.plans_live
            and feature.enforced
        )

    def resolve(self, feature):
        """``(value, where it came from)``: a bool for a switch, an int or None."""
        if not self.in_force(feature):
            return feature.default, FROM_DEFAULT

        if not feature.is_limit and not feature.is_available:
            return False, FROM_UNAVAILABLE

        found, value = self._override(feature)
        if found:
            return value, FROM_OVERRIDE

        plan, _ = self.plan()
        if plan is None:
            return feature.default, FROM_DEFAULT

        return _plan_value(plan, feature), FROM_PLAN

    # ---- what would be better ----

    def upgrade_for(self, feature):
        current, source = self.resolve(feature)

        # Only a value that came from a plan changes with the plan: buying one
        # does nothing for a feature that plans don't decide yet, that isn't
        # built, or that this account has its own exception for.
        if source != FROM_PLAN:
            return None

        better = [
            (plan, _plan_value(plan, feature))
            for plan in self.catalog.plans
            if plan.audience == self.account.kind
            and plan.is_membership
            and plan.is_public
            and not plan.is_default
            and _is_better(feature, _plan_value(plan, feature), current)
        ]
        if not better:
            return None

        plan, value = min(better, key=lambda pair: _price_rank(pair[0]))
        price = plan.price()

        return {
            "plan_key": plan.key,
            "plan_name": plan.name,
            "value": value,
            "value_label": value_label(feature, value),
            "price_from": (
                {
                    "amount": price["amount"],
                    "currency": price["currency"],
                    "interval": price["interval"],
                }
                if price else None
            ),
        }

    def is_pro(self) -> bool:
        """The badge rule, before it is written to the account's column."""
        if not self.catalog.plans_live:
            return False
        feature = self.feature(PRO_BADGE[self.account.kind])
        value, _ = self.resolve(feature)
        return bool(value)


def _plan_value(plan, feature):
    """A plan's own value. A missing row means "not included"."""
    row = plan.values.get(feature.key)
    if row is None:
        return 0 if feature.is_limit else False
    return row["limit"] if feature.is_limit else bool(row["enabled"])


def _has_any(feature, value) -> bool:
    """A value as a yes or no: a switch that is on, a limit that isn't zero."""
    if feature.is_limit:
        return value is None or value > 0
    return bool(value)


def _is_better(feature, value, current) -> bool:
    if not feature.is_limit:
        return bool(value) and not current
    if current is None:
        return False
    return value is None or value > current


def _price_rank(plan):
    """Cheapest by its monthly rupee price; a plan without one comes last."""
    price = plan.price()
    return (price is None, price["amount"] if price else 0, plan.sort_order)


# ---------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------

def value_label(feature, value) -> str:
    if not feature.is_limit:
        return "Included" if value else "Not included"
    return "No limit" if value is None else str(value)


def _count_text(feature, limit) -> str:
    if limit is None:
        return f"unlimited {feature.unit}".strip()
    unit = feature.unit_singular if limit == 1 else feature.unit
    return f"{limit} {unit}".strip()


def render_message(feature, limit, plan_name) -> str:
    """
    The sentence for a limit that is hit or a switch that is off: the feature's
    ``limit_message`` with its placeholders filled in ("1 branch", "2 squads").

    ``feature`` is a Feature or a FeatureInfo. Plain replacement rather than
    ``str.format``: the template is typed by hand, and a stray brace in it must
    not be what breaks a refusal.
    """
    template = feature.limit_message or (
        "Your plan includes {count}." if feature.is_limit
        else f"{feature.name} isn't included in your plan."
    )
    return (
        template
        .replace("{count}", _count_text(feature, limit))
        .replace("{limit}", "unlimited" if limit is None else str(limit))
        .replace("{plan}", plan_name or "")
    )


# ---------------------------------------------------------------------
# The questions the rest of the app asks
# ---------------------------------------------------------------------

def current_plan(account) -> PlanInfo:
    """
    The plan the account is on: the newest subscription that gives access,
    else the latest-starting active grant, else its audience's default plan;
    ``source`` says which. For display. Never gate on it — ask ``is_enabled``
    / ``check_limit``.
    """
    return Reader(account).plan_info()


def is_enabled(account, key) -> bool:
    reader = Reader(account)
    feature = reader.feature(key)
    value, _ = reader.resolve(feature)
    return _has_any(feature, value)


def limit_of(account, key):
    """How many the account may have. None = no limit."""
    reader = Reader(account)
    feature = reader.feature(key)
    value, _ = reader.resolve(feature)
    if not feature.is_limit:
        return None if value else 0
    return value


def _tighter(limit, ceiling):
    if limit is None:
        return ceiling
    if ceiling is None:
        return limit
    return min(limit, ceiling)


def effective_limit(account, key, ceiling=None):
    """min(plan limit, the code's own ceiling), where None is no limit."""
    return _tighter(limit_of(account, key), ceiling)


def check_limit(account, key, used, ceiling=None):
    """
    May the account add ONE more, when it already has ``used``?

    * None — yes.
    * raises ``PlanLimitReached`` — no, and it is the plan that says so.
    * ``"ceiling"`` — no, and the caller raises its own existing error with its
      own existing sentence. Either the code's ceiling is what binds (a tie
      with the plan counts as the ceiling: there is no bigger plan to sell), or
      plans don't decide this feature right now and the number is today's cap,
      which was never about a plan. ``effective_limit`` is the number to say.

    Call it inside the create's own transaction, under its own lock, with the
    count the service already made.
    """
    reader = Reader(account)
    feature = reader.feature(key)
    limit, source = reader.resolve(feature)
    effective = _tighter(limit, ceiling)

    if effective is None or used < effective:
        return None

    if ceiling is not None:
        if limit is None or limit >= ceiling or source == FROM_DEFAULT:
            return CEILING

    raise PlanLimitReached(
        account,
        feature.key,
        message=render_message(feature, limit, reader.plan_info().name),
        limit=limit,
        used=used,
    )


def require(account, key):
    """Raises ``PlanFeatureRequired`` unless the account has this switch."""
    reader = Reader(account)
    feature = reader.feature(key)
    value, _ = reader.resolve(feature)

    if _has_any(feature, value):
        return

    raise PlanFeatureRequired(
        account,
        feature.key,
        message=render_message(feature, None, reader.plan_info().name),
    )


def upgrade_for(account, key):
    """
    The cheapest public, non-default plan that would give this account more of
    this feature, or None when no plan would.
    """
    reader = Reader(account)
    return reader.upgrade_for(reader.feature(key))


# ---------------------------------------------------------------------
# GET /billing/entitlements
# ---------------------------------------------------------------------

def _feature_summary(reader, feature, plan_name, with_usage):
    from apps.billing.usage import used_by

    value, _ = reader.resolve(feature)
    limit = value if feature.is_limit else None

    return {
        "key": feature.key,
        "name": feature.name,
        "kind": feature.kind,
        "unit": feature.unit,
        "available": feature.is_available,
        "enforced": feature.enforced,
        "enabled": _has_any(feature, value),
        "limit": limit,
        "used": used_by(reader.account, feature.key) if with_usage else None,
        "message": render_message(feature, limit, plan_name),
        "upgrade": reader.upgrade_for(feature),
    }


def summary(account, with_usage=True) -> dict:
    """Everything the entitlements endpoint returns, from one read."""
    reader = Reader(account)
    plan = reader.plan_info()

    # A key whose row is missing still answers, from the catalog file.
    keys = [
        feature.key for feature in reader.catalog.features.values()
        if feature.audience == account.kind
    ]
    keys += [
        key for key in code_catalog.keys_for(account.kind)
        if key not in reader.catalog.features
    ]

    return {
        "account": {"type": account.kind, "id": str(account.id)},
        "plans_live": reader.catalog.plans_live,
        "pricing_visible": reader.catalog.pricing_visible,
        "subscriptions_open": reader.catalog.subscriptions_open,
        "plan": {
            "key": plan.key,
            "name": plan.name,
            "tier": plan.tier,
            "is_default": plan.is_default,
            "source": plan.source,
        },
        "is_pro": reader.is_pro(),
        "features": [
            _feature_summary(reader, reader.feature(key), plan.name, with_usage)
            for key in keys
        ],
    }
