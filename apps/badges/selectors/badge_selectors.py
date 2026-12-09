"""
Badge reads. They NEVER write and NEVER evaluate: earning happens on writes
(the session and match hooks) and in the jobs.

The badges a player sees, here and on their profile, are the same set: the
active badges covering any of their sports (``badges_for``), by area (the
order of ``AREAS``) then ``order``.
"""

from apps.accounts.models import User
from apps.badges import counters as counter_registry
from apps.badges.errors import not_found
from apps.badges.models import TIER_RANK, UserBadge
from apps.badges.serializers import badge_view, current_earned_at, earned_item
from apps.badges.services.badge_service import BadgeService, badges_for
from apps.moderation.services.block_services import BlockService

AREA_ORDER = {key: index for index, key in enumerate(counter_registry.AREAS)}


def _sorted(badges) -> list:
    return sorted(
        badges,
        key=lambda badge: (AREA_ORDER.get(badge.area, len(AREA_ORDER)), badge.order, badge.name),
    )


def _rows_of(user, badges) -> dict:
    return {
        row.badge_id: row
        for row in UserBadge.objects.filter(user=user, badge__in=badges)
    }


def me_payload(user) -> dict:
    """
    GET /badges/me. ``value`` is live: one query per distinct (counter,
    param), whatever the number of badges on it.
    """
    badges = _sorted(badges_for(user))
    rows = _rows_of(user, badges) if badges else {}

    values = {}
    for badge in badges:
        key = (badge.counter, badge.param)
        if key not in values:
            values[key] = counter_registry.value(user, badge.counter, badge.param)

    views = [
        badge_view(badge, rows.get(badge.id), values[(badge.counter, badge.param)])
        for badge in badges
    ]
    areas_present = {badge.area for badge in badges}
    return {
        "show_on_profile": BadgeService.show_on_profile(user),
        "earned": sum(1 for view in views if view["tier"] is not None),
        "total": len(views),
        "areas": [
            {"key": key, "label": label}
            for key, label in counter_registry.AREAS.items()
            if key in areas_present
        ],
        "badges": views,
    }


def profile_payload(actor, username) -> dict:
    """
    GET /badges/user/<username>. ONE not_found for every refusal, never saying
    which (the training summary's reasoning): no such username, inactive or
    deletion requested, not a player, a block either way with the viewer, or
    ``show_on_profile`` off for anyone but the owner. The owner always reads
    their own (``shown`` tells them it's hidden).

    Earned badges only: gold first, then silver, then bronze, then the newest.
    """
    viewer = actor.user if actor is not None and actor.is_user else None
    owner = (
        User.objects
        .filter(
            username=username, is_active=True, deletion_requested_at__isnull=True,
            role=User.Role.PLAYER,
        ).first()
        if username else None
    )
    if owner is None:
        raise not_found()

    is_owner = viewer is not None and viewer.id == owner.id
    shown = BadgeService.show_on_profile(owner)
    if not is_owner:
        if not shown or BlockService.is_blocked_between(actor, target_user=owner):
            raise not_found()

    badges = list(badges_for(owner))
    rows = _rows_of(owner, badges) if badges else {}
    earned = [(badge, rows[badge.id]) for badge in badges if badge.id in rows]
    # Newest first, then the stable sort puts gold above silver above bronze.
    earned.sort(key=lambda pair: current_earned_at(pair[1]) or "", reverse=True)
    earned.sort(key=lambda pair: -TIER_RANK.get(pair[1].tier, -1))

    return {
        "username": owner.username,
        "is_owner": is_owner,
        "shown": shown if is_owner else True,
        "earned": len(earned),
        "badges": [earned_item(badge, row) for badge, row in earned],
    }
