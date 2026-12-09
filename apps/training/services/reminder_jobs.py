"""
The two training jobs: the player's own reminders, and Sunday evening's
streak nudge. Both are platform-voiced notifications to the PERSON, opening
``/training``; nothing here reads a plan.

WHO CAN BE TOLD (``_reachable_q``): an active account, no deletion requested,
not locked by the guardian gate (``guardians.permissions.BLOCKING_STATUSES``),
``role = player``. Anyone else is skipped by the query itself.

send_due_reminders — every 10 minutes (``training.send_reminders``)
  Due = ``reminders_enabled`` and ``next_reminder_at`` ≤ now, oldest first, up
  to ``batch``. Each row is CLAIMED by a conditional UPDATE that moves
  ``next_reminder_at`` from the value read to the next one (strictly after
  now), so two runs never both win a row, and a row is always moved on —
  whether or not it is then told. Skipped after the claim: a player who
  already trained on their local today. Told: "{done} of {goal} sessions this
  week" (or "Weekly goal done"), plus the streak when it is 2 weeks or more.
  The notification's dedup key (one per local day) is the belt to the claim's
  braces.

send_streak_nudges — hourly at :10 (``training.streak_nudges``)
  For players whose LOCAL time is Sunday 18:00–18:59, ``streak_nudge`` on,
  an effective streak of 2 weeks or more and nothing yet this local week:
  "Keep your {n}-week streak". The SQL prefilter keeps it cheap: only the
  timezones where it is Sunday 18:xx right now, and only streaks whose last
  active week is within the last two weeks; at most ``limit`` a run. One per
  player per ISO week (the dedup key, by its Monday).
"""

import datetime
import logging
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.guardians.permissions import BLOCKING_STATUSES
from apps.notifications.services.notification_service import NotificationService
from apps.streaks.models import ActivityStreak
from apps.streaks.services.streak_service import StreakService
from apps.training.models import TrainingSession, TrainingSettings
from apps.training.services.settings_service import next_reminder_at

logger = logging.getLogger(__name__)

REMINDER_BATCH = 500
NUDGE_LIMIT = 1000
NUDGE_WEEKDAY = 6  # Sunday
NUDGE_HOUR = 18
NUDGE_MIN_STREAK = 2


def _reachable_q(prefix="user__") -> Q:
    return (
        Q(**{f"{prefix}is_active": True})
        & Q(**{f"{prefix}deletion_requested_at__isnull": True})
        & Q(**{f"{prefix}role": User.Role.PLAYER})
        & ~Q(**{f"{prefix}guardian_consent_status__in": list(BLOCKING_STATUSES)})
    )


def _local(now, tz_name):
    try:
        return now.astimezone(ZoneInfo(tz_name))
    except Exception:  # an unloadable name stored before validation existed
        return timezone.localtime(now)


def _monday(day):
    return day - datetime.timedelta(days=day.weekday())


def send_due_reminders(now=None, batch=REMINDER_BATCH) -> dict:
    now = now or timezone.now()
    counts = {"due": 0, "claimed": 0, "sent": 0, "trained_today": 0, "duplicate": 0, "failed": 0}

    rows = list(
        TrainingSettings.objects
        .filter(_reachable_q(), reminders_enabled=True, next_reminder_at__lte=now)
        .select_related("user")
        .order_by("next_reminder_at", "pk")[:batch]
    )
    counts["due"] = len(rows)

    for row in rows:
        claimed = TrainingSettings.objects.filter(
            pk=row.pk, next_reminder_at=row.next_reminder_at
        ).update(next_reminder_at=next_reminder_at(row, now))
        if not claimed:
            continue
        counts["claimed"] += 1

        try:
            today = _local(now, row.timezone).date()
            live = TrainingSession.objects.filter(user_id=row.user_id, is_deleted=False)
            if live.filter(local_date=today).exists():
                counts["trained_today"] += 1
                continue
            monday = _monday(today)
            done = live.filter(
                local_date__gte=monday, local_date__lte=monday + datetime.timedelta(days=6)
            ).count()
            streak = ActivityStreak.objects.filter(user_id=row.user_id).first()
            notification = NotificationService.training_reminder(
                row.user,
                done=done,
                goal=row.weekly_goal,
                streak_weeks=StreakService.effective_current(streak, today),
                local_date=today,
            )
            counts["sent" if notification is not None else "duplicate"] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception("training reminder failed for settings %s", row.pk)
    return counts


def _nudge_timezones(now) -> list:
    """The stored timezones where it is Sunday, 18:xx right now."""
    names = TrainingSettings.objects.values_list("timezone", flat=True).distinct()
    found = []
    for name in names:
        local = _local(now, name)
        if local.weekday() == NUDGE_WEEKDAY and local.hour == NUDGE_HOUR:
            found.append(name)
    return found


def send_streak_nudges(now=None, limit=NUDGE_LIMIT) -> dict:
    now = now or timezone.now()
    counts = {"candidates": 0, "sent": 0, "duplicate": 0, "failed": 0}

    zones = _nudge_timezones(now)
    if not zones:
        return counts

    # Two weeks back from the earliest local date anywhere: the precise
    # "nothing this week, something last week" test is per row, below.
    earliest = (now - datetime.timedelta(hours=14)).date()
    rows = list(
        TrainingSettings.objects
        .filter(
            _reachable_q(),
            streak_nudge=True,
            timezone__in=zones,
            user__activity_streak__current_weeks__gte=NUDGE_MIN_STREAK,
            user__activity_streak__last_active_week__gte=_monday(earliest) - datetime.timedelta(days=7),
        )
        .select_related("user", "user__activity_streak")
        .order_by("pk")[:limit]
    )
    counts["candidates"] = len(rows)

    for row in rows:
        try:
            today = _local(now, row.timezone).date()
            streak = row.user.activity_streak
            weeks = StreakService.effective_current(streak, today)
            if weeks < NUDGE_MIN_STREAK or not StreakService.at_risk(streak, today):
                continue
            notification = NotificationService.streak_at_risk(
                row.user, streak_weeks=weeks, week_monday=_monday(today)
            )
            counts["sent" if notification is not None else "duplicate"] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception("streak nudge failed for settings %s", row.pk)
    return counts
