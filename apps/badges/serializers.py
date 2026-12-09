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


# ---------------------------------------------------------------------------
# challenges
# ---------------------------------------------------------------------------

def reward_badge(challenge):
    """``{key, name, icon, tier}`` of the challenge's reward (its top tier), or None."""
    badge = challenge.badge
    if badge is None:
        return None
    tiers = ordered_tiers(badge)
    return {
        "key": badge.key,
        "name": badge.name,
        "icon": badge.icon,
        "tier": tiers[-1].tier if tiers else None,
    }


def challenge_view(challenge, *, today, entry=None, value=None, participants=0) -> dict:
    """
    ChallengeView. ``days_left`` while live (0 on the last day), else null;
    ``starts_in_days`` before it starts, else null. ``value`` only when
    joined (the caller computes it).
    """
    started = challenge.starts_on <= today
    live = started and today <= challenge.ends_on
    joined = entry is not None
    return {
        "id": str(challenge.id),
        "slug": challenge.slug,
        "name": challenge.name,
        "description": challenge.description,
        "icon": challenge.icon,
        "starts_on": challenge.starts_on.isoformat(),
        "ends_on": challenge.ends_on.isoformat(),
        "days_left": (challenge.ends_on - today).days if live else None,
        "starts_in_days": (challenge.starts_on - today).days if not started else None,
        "target": challenge.target,
        "unit": challenge.unit,
        "unit_singular": challenge.unit_singular,
        "participants": int(participants or 0),
        "joined": joined,
        "joined_at": entry.joined_at.isoformat() if joined else None,
        "value": value if joined else None,
        "completed_at": (
            entry.completed_at.isoformat() if joined and entry.completed_at else None
        ),
        "badge": reward_badge(challenge),
    }


def session_challenge(challenge, *, entry, value, completed_now) -> dict:
    """One row of a session answer's ``challenges``."""
    return {
        "id": str(challenge.id),
        "slug": challenge.slug,
        "name": challenge.name,
        "icon": challenge.icon,
        "value": value,
        "target": challenge.target,
        "unit": challenge.unit,
        "unit_singular": challenge.unit_singular,
        "ends_on": challenge.ends_on.isoformat(),
        "completed": entry.completed_at is not None,
        "completed_now": bool(completed_now),
    }
