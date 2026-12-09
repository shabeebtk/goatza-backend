# admin_mcp/tasks.py
"""
Celery tasks for the admin connector — THIN, per CLAUDE.md ("Background
jobs"): a ``call_command`` of the management command that does the work, so
the same code runs from beat, from the Render Cron fallback or from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="admin_mcp.cleanup_oauth", acks_late=True)
def cleanup_oauth():
    """
    Delete expired OAuth codes, and tokens whose refresh expired more than 7
    days ago. Daily, 04:30 IST.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: it selects on
    expiry past a cut-off, so a redelivery finds the rows already gone.
    """
    call_command("cleanup_oauth")


@shared_task(name="admin_mcp.sweep_inbox", acks_late=True)
def sweep_inbox():
    """
    The media inbox's daily sweep, 04:40 IST: unused items older than 7 days
    (objects + rows), used rows older than 30 days.

    ``acks_late=True``: SAFE TO RUN TWICE — it selects on age past a
    cut-off, and deleting an object that is already gone is not an error.
    """
    call_command("sweep_admin_inbox")
