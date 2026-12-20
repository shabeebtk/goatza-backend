# matches/tasks.py
"""
Celery tasks for the Match diary — THIN, per CLAUDE.md ("Background jobs"): a
``call_command`` of the management command that does the work, so the same code
runs from beat or from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="matches.send_result_reminders", acks_late=True)
def send_result_reminders():
    """
    "How did it go vs {opponent}?" for fixtures two hours past kick-off. Every
    15 minutes.

    ``acks_late=True`` although it notifies, because a redelivery CANNOT tell
    anyone twice: each fixture is locked and stamped
    (``result_reminder_sent_at``) in the transaction that writes its
    notification, and a stamped one is never picked again.
    """
    call_command("send_match_result_reminders")
