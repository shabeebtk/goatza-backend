# badges/tasks.py
"""
Celery tasks for badges — THIN, per CLAUDE.md ("Background jobs"): each is a
``call_command`` of ``evaluate_badges``, so the same code runs from beat, the
admin or a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="badges.evaluate_recent", acks_late=True)
def evaluate_recent():
    """
    The nightly catch-up: players with a session or a played match created or
    updated in the last 48 hours. Daily at 03:40 IST.

    ``acks_late=True``: a redelivery re-evaluates, and that is a no-op — an
    earned tier is never earned again (the stored-tier check under the
    player's lock), and the notification's dedup key is one per (player,
    badge, tier).
    """
    call_command("evaluate_badges", "--recent")


@shared_task(name="badges.evaluate_everyone", acks_late=True)
def evaluate_everyone():
    """
    Every active player with a session or a played match, notify on. Queued by
    the admin's "Evaluate everyone now" (a badge just added or changed), never
    scheduled.

    ``acks_late=True`` for the same reason: a redelivery re-evaluates, the
    earned-tier check and the dedup key make it a no-op.
    """
    call_command("evaluate_badges")
