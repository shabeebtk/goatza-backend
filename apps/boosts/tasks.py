# boosts/tasks.py
"""
Celery tasks for boosts — THIN, per CLAUDE.md ("Background jobs"): the work
is in ``services/boost_jobs.py``; the scheduled one is behind a management
command, so the same code runs from beat, from the Render Cron fallback and
from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="boosts.push_trial", acks_late=True)
def push_trial(boost_id):
    """
    A boosted trial's one push to each player it fits, queued after the
    boost's commit (``boost_service.on_boost_started``).

    ``acks_late=True`` because a REDELIVERY SENDS NOTHING TWICE: every push is
    a Notification with the dedup key "promoted_trial:<boost>:<player>", so
    a second run finds each one written and skips it, and ``pushes_sent``
    only grows by the rows really written.
    """
    from apps.boosts.services.boost_jobs import push_trial as push

    push(boost_id)


@shared_task(name="boosts.lifecycle", acks_late=True)
def lifecycle():
    """
    Every 15 minutes: boosts whose time is up → ended (BOOST_ENDED); active
    boosts whose target is no longer eligible → stopped, unused whole days
    back (BOOST_STOPPED). 200 a run.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: ending is claimed by
    a conditional update from active, a stop re-reads the boost under its
    account's lock and does nothing to one no longer active, and both
    notifications are deduplicated per (boost, person).
    """
    call_command("run_boost_lifecycle")
