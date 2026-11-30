"""
What credits start with: the packs for sale and the two monthly credits plans.

THE STARTING POINT, NOT THE TRUTH, like ``apps.billing.catalog``: once seeded,
every pack and plan is a row the founder edits in the admin, and the seed
never overwrites one. Plain data and no model imports, so the data migration
(credits 0002) calls ``seed_credits`` with its historical models, and tests
call it with the real ones.

Amounts are INR in paise, tax included: 9900 is ₹99.
"""

from apps.billing.catalog import CREDITS, ORGANIZATION, PERSON, PRO

ANY = "any"

PACKS = (
    {"key": "credits_100", "name": "100 credits", "credits": 100,
     "bonus_credits": 0, "amount": 9900, "audience": ANY, "highlight": "",
     "sort_order": 10},
    {"key": "credits_550", "name": "550 credits", "credits": 500,
     "bonus_credits": 50, "amount": 49900, "audience": ANY,
     "highlight": "Popular", "sort_order": 20},
    {"key": "credits_1200", "name": "1,200 credits", "credits": 1000,
     "bonus_credits": 200, "amount": 99900, "audience": ANY,
     "highlight": "Best value", "sort_order": 30},
    {"key": "credits_3000", "name": "3,000 credits", "credits": 2500,
     "bonus_credits": 500, "amount": 249900, "audience": ORGANIZATION,
     "highlight": "", "sort_order": 40},
)

# Billing Plans of kind "credits" (Plan.kind): a monthly Razorpay
# subscription that brings ``monthly_credits`` each paid month and never
# gives a plan, a feature or the badge. One monthly INR price each.
CREDIT_PLANS = (
    {"key": "credits_person_300", "audience": PERSON,
     "name": "Credits 300 / month", "tagline": "300 credits every month",
     "monthly_credits": 300, "amount": 24900, "sort_order": 110},
    {"key": "credits_club_1500", "audience": ORGANIZATION,
     "name": "Credits 1,500 / month", "tagline": "1,500 credits every month",
     "monthly_credits": 1500, "amount": 99900, "sort_order": 120},
)


def _pack_values(entry) -> dict:
    return {
        "name": entry["name"],
        "credits": entry["credits"],
        "bonus_credits": entry["bonus_credits"],
        "amount": entry["amount"],
        "currency": "INR",
        "audience": entry["audience"],
        "highlight": entry["highlight"],
        "sort_order": entry["sort_order"],
        "is_active": True,
    }


def _plan_values(entry) -> dict:
    return {
        "kind": CREDITS,
        "audience": entry["audience"],
        "name": entry["name"],
        "tagline": entry["tagline"],
        "tier": PRO,
        "is_default": False,
        "is_public": True,
        "sort_order": entry["sort_order"],
        "monthly_credits": entry["monthly_credits"],
    }


def _price_values(entry) -> dict:
    return {
        "currency": "INR",
        "interval": "month",
        "amount": entry["amount"],
        "is_active": True,
    }


def seed_credits(CreditPack, Plan, PlanPrice) -> dict:
    """
    Create the packs and credits plans the database does not have. A row that
    exists (edited or not) is left exactly as it is, and so is a plan's price
    once it has any. ``bulk_create``: no signals, no ``clean()``; the caller
    clears billing's cached catalog.
    """
    counts = {"packs": 0, "plans": 0, "prices": 0}

    have = set(CreditPack.objects.values_list("key", flat=True))
    missing = [
        CreditPack(key=entry["key"], **_pack_values(entry))
        for entry in PACKS if entry["key"] not in have
    ]
    if missing:
        CreditPack.objects.bulk_create(missing)
        counts["packs"] = len(missing)

    for entry in CREDIT_PLANS:
        plan = Plan.objects.filter(key=entry["key"]).first()
        if plan is None:
            plan = Plan(key=entry["key"], **_plan_values(entry))
            Plan.objects.bulk_create([plan])
            counts["plans"] += 1
        if not PlanPrice.objects.filter(plan=plan).exists():
            PlanPrice.objects.bulk_create(
                [PlanPrice(plan=plan, **_price_values(entry))]
            )
            counts["prices"] += 1

    return counts


def _as_seeded(row, values) -> bool:
    return all(getattr(row, name) == value for name, value in values.items())


def unseed_credits(CreditPack, Plan, PlanPrice) -> dict:
    """
    The migration's way back: delete only what is still EXACTLY as seeded and
    that nothing points at (no purchase of a pack; no subscription, grant or
    provider plan on a plan or its price). Anything else stays.
    """
    counts = {"packs": 0, "plans": 0, "prices": 0}

    for entry in PACKS:
        pack = CreditPack.objects.filter(key=entry["key"]).first()
        if (
            pack is not None
            and _as_seeded(pack, _pack_values(entry))
            and not pack.purchases.exists()
        ):
            pack.delete()
            counts["packs"] += 1

    for entry in CREDIT_PLANS:
        plan = Plan.objects.filter(key=entry["key"]).first()
        if plan is None or not _as_seeded(plan, _plan_values(entry)):
            continue
        if plan.subscriptions.exists() or plan.grants.exists():
            continue
        prices = list(PlanPrice.objects.filter(plan=plan))
        if len(prices) != 1 or not _as_seeded(prices[0], _price_values(entry)):
            continue
        price = prices[0]
        if price.subscriptions.exists() or price.provider_plans.exists():
            continue
        price.delete()
        plan.delete()
        counts["prices"] += 1
        counts["plans"] += 1

    return counts
