"""
BadgeService: the ONLY writer of ``UserBadge``.

THE RULES.
  * Only players earn: role player, active, no deletion requested. Anyone
    else gets ``[]`` and nothing is written.
  * The badges looked at are the active ones covering any of the player's
    sports (``apps/training/sports.py`` ``for_sports``: no sports = every
    sport), and only those on the given ``counters`` when a list is passed.
  * In ONE transaction under the player's lock (``lock_user``, the training
    lock), so two evaluations never race: the second waits, then reads the
    first one's rows. Each (counter, param) is computed once per call, and
    every challenge's badge together in one query (``batch_values``).
  * A badge's tier is the highest whose threshold ≤ the value. When that
    beats the stored tier (or there is no row) the row is created or raised:
    every tier reached now is stamped now in ``tiers_earned`` (earlier ones
    keep their time), ``upgraded_at`` moves, and ``seen_at`` goes back to
    null (or now, for the silent backfill).
  * A tier is NEVER lowered and a row is NEVER deleted. Badges are not taken
    away: a deleted session or a broken streak must not feel like a
    punishment, and the data is self-reported either way, so taking a badge
    back would police nothing.

``evaluate`` answers the badges that moved, one entry each at the highest
tier reached; ``notify`` sends each as an in-app notification after commit,
one group key per run, so the list shows them as one row.
``evaluate_safely`` is what every hook calls: a badge bug never breaks the
save that triggered it.

The two writes a player makes: ``mark_seen`` (the celebration was shown) and
``update_settings`` (the profile switch).
"""

import logging
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from apps.badges import counters as counter_registry
from apps.badges.errors import MAX_SEEN_KEYS, invalid
from apps.badges.models import TIER_RANK, Badge, BadgeSettings, UserBadge
from apps.training import sports as sport_rules
from apps.training.errors import TrainingError
from apps.training.services.access import lock_user

logger = logging.getLogger(__name__)


def is_eligible(user) -> bool:
    """A player, active, with no deletion requested (read from ``user`` as given)."""
    from apps.accounts.models import User

    return (
        user is not None
        and user.role == User.Role.PLAYER
        and user.is_active
        and user.deletion_requested_at is None
    )


def sport_ids_of(user) -> list:
    from apps.sports.models import UserSport

    return list(UserSport.objects.filter(user=user).values_list("sport_id", flat=True))


def badges_for(user, counters=None):
    """The active badges covering any of the player's sports, tiers prefetched."""
    queryset = sport_rules.for_sports(Badge.objects.filter(is_active=True), sport_ids_of(user))
    if counters is not None:
        queryset = queryset.filter(counter__in=list(counters))
    return queryset.prefetch_related("tiers").order_by("order", "name")


def ordered_tiers(badge) -> list:
    """The badge's tiers, bronze first (reads ``badge.tiers.all()``: a prefetch is used)."""
    return sorted(
        (tier for tier in badge.tiers.all() if tier.tier in TIER_RANK),
        key=lambda tier: TIER_RANK[tier.tier],
    )


def new_badge_entry(badge, tier) -> dict:
    return {
        "key": badge.key,
        "name": badge.name,
        "description": badge.description,
        "icon": badge.icon,
        "area": badge.area,
        "tier": tier.tier,
        "threshold": tier.threshold,
        "unit": badge.unit,
        "unit_singular": badge.unit_singular,
    }


class BadgeService:

    @staticmethod
    def evaluate(user, *, counters=None, notify=True, mark_seen=False) -> list:
        """
        Award what ``user`` has reached. ``counters``: only badges on these
        counter keys. ``notify``: an in-app notification per moved badge,
        after commit. ``mark_seen``: the rows are written already seen (the
        launch backfill). Returns the moved badges (see the module docstring).
        """
        if not is_eligible(user):
            return []

        moved = []
        with transaction.atomic():
            try:
                locked = lock_user(user)
            except TrainingError:
                # No longer a player (the role changed under us).
                return []
            if not is_eligible(locked):
                return []

            badges = list(badges_for(locked, counters))
            if not badges:
                return []

            rows = {
                row.badge_id: row
                for row in UserBadge.objects.filter(user=locked, badge__in=badges)
            }
            values = counter_registry.batch_values(
                locked, {(badge.counter, badge.param) for badge in badges}
            )
            now = timezone.now()
            stamp = now.isoformat()

            for badge in badges:
                tiers = ordered_tiers(badge)
                if not tiers:
                    continue
                key = (badge.counter, badge.param)
                if key not in values:
                    values[key] = counter_registry.value(locked, badge.counter, badge.param)
                value = values[key]

                reached = [tier for tier in tiers if tier.threshold <= value]
                if not reached:
                    continue
                top = reached[-1]

                row = rows.get(badge.id)
                if row is not None and TIER_RANK.get(row.tier, -1) >= TIER_RANK[top.tier]:
                    continue

                earned = dict(row.tiers_earned) if row is not None else {}
                for tier in reached:
                    earned.setdefault(tier.tier, stamp)

                if row is None:
                    row = UserBadge(user=locked, badge=badge, earned_at=now)
                row.tier = top.tier
                row.tiers_earned = earned
                row.upgraded_at = now
                row.seen_at = now if mark_seen else None
                row.save()
                moved.append(new_badge_entry(badge, top))

            if moved and notify:
                user_id = locked.id
                entries = list(moved)
                transaction.on_commit(lambda: BadgeService._notify(user_id, entries))
        return moved

    @staticmethod
    def evaluate_safely(user, **kwargs) -> list:
        """
        :meth:`evaluate`, but NEVER raises: any failure is logged with the user
        id and answers ``[]``. Every hook uses this one, so a badge bug can't
        break the session or match save that triggered it (the nightly
        catch-up evaluates again).
        """
        try:
            return BadgeService.evaluate(user, **kwargs)
        except Exception:
            logger.exception(
                "badges: evaluation failed for user %s", getattr(user, "id", None)
            )
            return []

    @staticmethod
    def _notify(user_id, entries):
        """
        One in-app notification per moved badge, all sharing ONE group key for
        this run, so the list shows the badges one save moved as a single row
        ("You earned 3 badges · …") and badges earned at different times stay
        separate rows. A fresh uuid, not a timestamp: two runs for the same
        player in the same millisecond (the nightly catch-up racing a save)
        must not merge. Never raises (it runs after commit).
        """
        from apps.accounts.models import User
        from apps.notifications.services.notification_service import NotificationService

        user = User.objects.filter(id=user_id).first()
        if user is None:
            return
        group_key = f"badges:{user.id}:{uuid4().hex}"
        for entry in entries:
            try:
                NotificationService.badge_earned(
                    user,
                    badge_key=entry["key"],
                    name=entry["name"],
                    tier=entry["tier"],
                    icon=entry["icon"],
                    group_key=group_key,
                )
            except Exception:
                logger.exception(
                    "badges: notification failed for user %s, badge %s",
                    user_id, entry.get("key"),
                )

    # ------------------------------------------------------------------
    # the player's own writes
    # ------------------------------------------------------------------

    @staticmethod
    def mark_seen(user, body) -> int:
        """
        POST /badges/seen {keys?}: stamp ``seen_at`` on the player's unseen
        rows, only those badges' when ``keys`` is given (unknown keys are
        ignored). Returns how many rows were marked.
        """
        keys = body.get("keys") if isinstance(body, dict) else None
        rows = UserBadge.objects.filter(user=user, seen_at__isnull=True)
        if keys is not None:
            if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
                raise invalid("keys must be a list of badge keys.", "keys")
            if len(keys) > MAX_SEEN_KEYS:
                raise invalid(f"At most {MAX_SEEN_KEYS} keys.", "keys")
            rows = rows.filter(badge__key__in=keys)
        return rows.update(seen_at=timezone.now())

    @staticmethod
    def show_on_profile(user) -> bool:
        """The switch; no row reads as shown."""
        value = (
            BadgeSettings.objects.filter(user=user)
            .values_list("show_on_profile", flat=True)
            .first()
        )
        return True if value is None else bool(value)

    @staticmethod
    def update_settings(user, body) -> bool:
        """
        PATCH /badges/settings {show_on_profile}: a bool or ``invalid``; any
        other key is refused. The row is created on the first PATCH. Returns
        the switch as stored.
        """
        body = body if isinstance(body, dict) else {}
        for key in body:
            if key != "show_on_profile":
                raise invalid("This field can't be edited.", key)
        if "show_on_profile" not in body:
            return BadgeService.show_on_profile(user)
        value = body["show_on_profile"]
        if not isinstance(value, bool):
            raise invalid("show_on_profile must be true or false.", "show_on_profile")
        with transaction.atomic():
            row, _ = BadgeSettings.objects.select_for_update().get_or_create(user=user)
            if row.show_on_profile != value:
                row.show_on_profile = value
                row.save()
        return value
