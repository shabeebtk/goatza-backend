"""
The badge payloads, shaped from rows already loaded (no queries here).

``earned_at`` is when the badge's CURRENT tier was reached (each tier's own
time is in ``tiers[].earned_at``).
"""

from apps.badges.models import TIER_RANK
from apps.badges.services.badge_service import ordered_tiers


def tier_earned_at(row, tier):
    """The ISO time ``tier`` was reached on ``row``, or None."""
    if row is None:
        return None
    return (row.tiers_earned or {}).get(tier)


def current_earned_at(row):
    if row is None:
        return None
    return tier_earned_at(row, row.tier) or row.upgraded_at.isoformat()


def badge_view(badge, row, value) -> dict:
    """One badge on GET /badges/me: its tiers, what is earned, the value now and what's next."""
    tiers = ordered_tiers(badge)
    current_rank = TIER_RANK.get(row.tier, -1) if row is not None else -1
    upcoming = [tier for tier in tiers if TIER_RANK[tier.tier] > current_rank]
    next_tier = upcoming[0] if upcoming else None
    if next_tier is None:
        progress = 1.0
    else:
        progress = round(min(1.0, max(0.0, value / next_tier.threshold)), 4)

    return {
        "key": badge.key,
        "name": badge.name,
        "description": badge.description,
        "icon": badge.icon,
        "area": badge.area,
        "unit": badge.unit,
        "unit_singular": badge.unit_singular,
        "tiers": [
            {
                "tier": tier.tier,
                "threshold": tier.threshold,
                "earned_at": tier_earned_at(row, tier.tier),
            }
            for tier in tiers
        ],
        "tier": row.tier if row is not None else None,
        "earned_at": current_earned_at(row),
        "value": value,
        "next": (
            {"tier": next_tier.tier, "threshold": next_tier.threshold}
            if next_tier is not None else None
        ),
        "progress": progress,
        "new": row is not None and row.seen_at is None,
    }


def earned_item(badge, row) -> dict:
    """One earned badge on the profile read."""
    return {
        "key": badge.key,
        "name": badge.name,
        "description": badge.description,
        "icon": badge.icon,
        "area": badge.area,
        "tier": row.tier,
        "earned_at": current_earned_at(row),
    }
