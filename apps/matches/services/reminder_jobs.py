"""
"How did it go vs {opponent}?" — one nudge per fixture, two hours after it
should have kicked off, so the score gets written down while it is remembered.
Free for everyone; nothing here reads a plan.

DUE: a SCHEDULED, not deleted entry, never reminded, whose date + kick-off time
(18:00 when the player set none) in the ENTRY'S timezone was two hours ago or
more, with the date within the last 3 days there. Older ones are left alone:
the diary still lists them as missing a result, and a push about last month's
match is noise.

WHO CAN BE TOLD is training's rule (``_reachable_q``): an active player, no
deletion requested, not locked by the guardian gate.

SAFE TO RUN TWICE. Each row is locked (``skip_locked``, so a second run walks
past it) and read again, then stamped ``result_reminder_sent_at`` in the same
transaction as its notification. The push goes out after that commit.
"""

import datetime
import logging
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from apps.matches.models import MatchEntry
from apps.notifications.services.notification_service import NotificationService

logger = logging.getLogger(__name__)

REMINDER_LIMIT = 1000
AFTER_KICKOFF = datetime.timedelta(hours=2)
DEFAULT_KICKOFF = datetime.time(18, 0)
MAX_AGE_DAYS = 3


def _zone(name):
    try:
        return ZoneInfo(name)
    except Exception:  # an unloadable name typed in the admin
        return ZoneInfo(MatchEntry._meta.get_field("timezone").default)


def due_at(entry) -> datetime.datetime:
    """When this fixture's reminder is due (an aware datetime)."""
    kickoff = datetime.datetime.combine(
        entry.date, entry.kickoff_time or DEFAULT_KICKOFF, tzinfo=_zone(entry.timezone)
    )
    # Through UTC: adding to a local time would be an hour out across a change
    # of clocks.
    return kickoff.astimezone(datetime.timezone.utc) + AFTER_KICKOFF


def is_due(entry, now) -> bool:
    today = now.astimezone(_zone(entry.timezone)).date()
    return (
        due_at(entry) <= now
        and entry.date >= today - datetime.timedelta(days=MAX_AGE_DAYS)
    )


def _candidates(now):
    from apps.training.services.reminder_jobs import _reachable_q

    today = now.date()
    return MatchEntry.objects.filter(
        _reachable_q(),
        status=MatchEntry.Status.SCHEDULED,
        is_deleted=False,
        result_reminder_sent_at__isnull=True,
        # A day of slack each side for the timezones; is_due is exact.
        date__gte=today - datetime.timedelta(days=MAX_AGE_DAYS + 1),
        date__lte=today + datetime.timedelta(days=1),
    )


def send_result_reminders(now=None, limit=REMINDER_LIMIT) -> dict:
    now = now or timezone.now()
    counts = {"due": 0, "sent": 0, "skipped": 0, "failed": 0}

    due = []
    rows = _candidates(now).order_by("date", "pk").only(
        "id", "date", "kickoff_time", "timezone"
    )
    for entry in rows.iterator(chunk_size=500):
        if is_due(entry, now):
            due.append(entry.pk)
            if len(due) >= limit:
                break
    counts["due"] = len(due)

    for pk in due:
        try:
            with transaction.atomic():
                entry = (
                    MatchEntry.objects
                    .select_for_update(skip_locked=True, of=("self",))
                    .select_related("user")
                    .filter(
                        pk=pk,
                        status=MatchEntry.Status.SCHEDULED,
                        is_deleted=False,
                        result_reminder_sent_at__isnull=True,
                    )
                    .first()
                )
                # Another run has it, or the player logged, moved or deleted it
                # in between.
                if entry is None or not is_due(entry, now):
                    counts["skipped"] += 1
                    continue

                entry.result_reminder_sent_at = now
                entry.save(update_fields=["result_reminder_sent_at"])
                NotificationService.match_result_reminder(entry.user, entry)
            counts["sent"] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception("match result reminder failed for entry %s", pk)

    return counts
