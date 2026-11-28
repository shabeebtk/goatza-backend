# profileviews/tasks.py
"""
Celery tasks for profile views — THIN, per CLAUDE.md ("Background jobs"): a
``call_command`` of the management command that does the work, so the same
code runs from beat, from the Render Cron fallback or from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="profileviews.purge_old_views", acks_late=True)
def purge_old_views():
    """
    Delete profile views older than PROFILE_VIEWS_RETENTION_DAYS (90). Daily,
    04:15 IST.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: it selects on
    ``created_at`` past the cut-off, so a redelivery finds the rows already
    gone, and deleting what is gone is a no-op.
    """
    call_command("purge_profile_views")
