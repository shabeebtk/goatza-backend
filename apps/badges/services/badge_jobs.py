"""
Badge evaluation outside requests.

  * ``evaluate_recent`` — the nightly catch-up (``badges.evaluate_recent``,
    daily 03:40 IST). Players with a training session or a played Match diary
    entry created or updated in the last 48 hours. It awards what an
    evaluation inside a request missed (``evaluate_safely`` swallowed a
    failure there).
  * ``evaluate_everyone`` — every active player with at least one training
    session or played match. For a badge the admin just added or changed
    (``badges.evaluate_everyone``, queued by the admin action, never
    scheduled), and the launch backfill (``evaluate_badges --silent``).

Both evaluate player by player through ``BadgeService.evaluate``; one failure
is logged and skipped. Re-running is a no-op: an earned tier is never earned
again, and the notification's dedup key is per (player, badge, tier).
"""

import datetime
import logging
from collections import Counter

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.badges.services.badge_service import BadgeService

logger = logging.getLogger(__name__)

RECENT_HOURS = 48


def _players():
    from apps.accounts.models import User

    return User.objects.filter(
        role=User.Role.PLAYER, is_active=True, deletion_requested_at__isnull=True,
    )


def _with_activity(users, since=None):
    """
    Players with a not deleted training session or a played, not deleted
    diary entry (created or updated since ``since``, when given).
    """
    from apps.matches.models import MatchEntry
    from apps.training.models import TrainingSession

    sessions = TrainingSession.objects.filter(user=OuterRef("pk"), is_deleted=False)
    matches = MatchEntry.objects.filter(
        user=OuterRef("pk"), status=MatchEntry.Status.PLAYED, is_deleted=False,
    )
    if since is not None:
        sessions = sessions.filter(Q(created_at__gte=since) | Q(updated_at__gte=since))
        matches = matches.filter(Q(created_at__gte=since) | Q(updated_at__gte=since))
    return users.filter(Exists(sessions) | Exists(matches))


def _run(users, *, batch, notify=True, mark_seen=False, counters=None) -> dict:
    """
    Evaluate ``users`` in pk batches. ``{players, evaluated, failed, awarded,
    by_badge: {(key, tier): n}}``.
    """
    counts = {"players": 0, "evaluated": 0, "failed": 0, "awarded": 0}
    by_badge = Counter()
    last_pk = None
    users = users.order_by("pk")
    while True:
        page = users.filter(pk__gt=last_pk) if last_pk is not None else users
        chunk = list(page[:batch])
        if not chunk:
            break
        last_pk = chunk[-1].pk
        for user in chunk:
            counts["players"] += 1
            try:
                moved = BadgeService.evaluate(
                    user, counters=counters, notify=notify, mark_seen=mark_seen,
                )
            except Exception:
                counts["failed"] += 1
                logger.exception("badges: evaluation failed for user %s", user.id)
                continue
            counts["evaluated"] += 1
            counts["awarded"] += len(moved)
            for entry in moved:
                by_badge[(entry["key"], entry["tier"])] += 1
    counts["by_badge"] = dict(by_badge)
    return counts


def evaluate_recent(now=None, batch=2000, *, notify=True, mark_seen=False) -> dict:
    """Players active in the last 48 hours (notify on, as the nightly task runs it)."""
    now = now or timezone.now()
    since = now - datetime.timedelta(hours=RECENT_HOURS)
    counts = _run(
        _with_activity(_players(), since), batch=batch, notify=notify, mark_seen=mark_seen,
    )
    logger.info("badges: evaluate_recent %s", counts)
    return counts


def evaluate_everyone(notify=True, batch=500, *, mark_seen=False, user_id=None) -> dict:
    """
    Every active player with at least one session or played match (or the
    one ``user_id``). ``mark_seen`` + ``notify=False`` is the silent backfill.
    """
    users = _with_activity(_players())
    if user_id is not None:
        users = users.filter(pk=user_id)
    counts = _run(users, batch=batch, notify=notify, mark_seen=mark_seen)
    logger.info("badges: evaluate_everyone %s", counts)
    return counts
