# training/tasks.py
"""
Celery tasks for training — THIN, per CLAUDE.md ("Background jobs"): each is
a ``call_command`` of the management command that does the work, so the same
code runs from beat or from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="training.send_reminders", acks_late=True)
def send_reminders():
    """
    The players' own training reminders that are due. Every 10 minutes.

    ``acks_late=True`` although it notifies, because a redelivery CANNOT tell
    anyone twice: each settings row is claimed by a conditional UPDATE
    (``next_reminder_at`` from the value read to the next one) before its
    notification is written, and the notification's dedup key (one per local
    day) is the belt to that claim's braces.
    """
    call_command("send_training_reminders")


@shared_task(name="training.streak_nudges", acks_late=True)
def streak_nudges():
    """
    "Keep your {n}-week streak" for players whose local time is Sunday
    18:00–18:59. Hourly at minute 10.

    ``acks_late=True``: a redelivery is a no-op, because the notification's
    dedup key is one per player per ISO week.
    """
    call_command("send_streak_nudges")
