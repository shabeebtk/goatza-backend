"""
The prices boosts start with, in credits. THE STARTING POINT, NOT THE TRUTH:
once seeded every price is a row the founder edits in the admin, and the seed
never overwrites one. Plain data, so the data migration (boosts 0002) calls
``seed_prices`` with its historical model and tests call it with the real one.
"""

PRICES = {
    "trial": {3: 150, 7: 300, 14: 500},
    "post": {3: 50, 7: 100, 14: 175},
    "page": {3: 100, 7: 200, 14: 350},
    "profile": {3: 75, 7: 150, 14: 250},
}


def seed_prices(BoostPrice) -> int:
    """Create the (type, days) prices that are missing. Returns how many."""
    have = set(BoostPrice.objects.values_list("target_type", "days"))
    missing = [
        BoostPrice(target_type=target_type, days=days, credits=credits, is_active=True)
        for target_type, by_days in PRICES.items()
        for days, credits in by_days.items()
        if (target_type, days) not in have
    ]
    if missing:
        BoostPrice.objects.bulk_create(missing)
    return len(missing)


def unseed_prices(BoostPrice) -> int:
    """The way back: delete only prices still exactly as seeded."""
    deleted = 0
    for target_type, by_days in PRICES.items():
        for days, credits in by_days.items():
            deleted += BoostPrice.objects.filter(
                target_type=target_type, days=days, credits=credits, is_active=True
            ).delete()[0]
    return deleted
