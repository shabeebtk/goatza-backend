# billing/tasks.py
"""
Celery tasks for billing — THIN, per CLAUDE.md ("Background jobs"): the work is
in ``services/badge_service.py`` and ``services/subscription_jobs.py``, each
behind a management command, so the same code runs from beat, from the Render
Cron fallback and from a shell.
"""

from celery import shared_task
from django.core.management import call_command

from apps.billing.services.badge_service import sync_all_badges


@shared_task(name="billing.sync_badges", acks_late=True)
def sync_badges():
    """
    Put every Pro badge right. Hourly, and after a change to the switchboard, a
    feature or a plan's values.

    The hourly run is what catches a grant that simply ran out, or a cancelled
    subscription whose paid period ended: nothing in the database changes when
    one does, so there is no signal to hear.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: it recomputes the badge
    from Postgres and writes only rows whose value differs, so a redelivery
    finds nothing to change.
    """
    sync_all_badges()


@shared_task(name="billing.reconcile_subscriptions", acks_late=True)
def reconcile_subscriptions():
    """
    Keep our Subscription rows in step with the provider when a webhook is
    lost: expire abandoned checkouts, refresh rows not synced for 12 hours or
    past their period end, start scheduled ones, finish switches. Every 30
    minutes, at most 200 rows.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: fetching and applying
    the provider's state is idempotent (``apply_state``), an expired row is
    never picked again, and a switch's old subscription is cancelled once.
    """
    call_command("reconcile_subscriptions")


@shared_task(name="billing.send_renewal_reminders", acks_late=True)
def send_renewal_reminders():
    """
    "<Plan> renews on <date> for ₹<amount>", two to three days ahead. Daily,
    10:05 IST.

    ``acks_late=True`` although it sends email, because a redelivery CANNOT
    send twice: each subscription is claimed by a conditional update of
    ``reminder_sent_for`` to its charge date before its email goes, and only
    the run that wins the claim sends.
    """
    call_command("send_renewal_reminders")


@shared_task(name="billing.purge_provider_events", acks_late=True)
def purge_provider_events():
    """
    Delete processed webhook events older than 180 days. Daily, 04:00 IST.

    SAFE TO RUN TWICE: it selects on ``received_at`` past the cut-off, so a
    redelivery finds the rows already gone.
    """
    call_command("purge_provider_events")


@shared_task(name="billing.end_for_deleted_account", acks_late=True)
def end_for_deleted_account(user_id):
    """
    Stop every subscription a person who just deleted their account pays for:
    their own (cancelled now, Pro ends now, no email) and any club's they
    paid for (cancelled at period end, the club told why). Queued by
    ``confirm_account_deletion`` after its commit; the nightly purge runs the
    same function again before each purge, as the safety net.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: terminal rows are
    skipped, a cancel the provider refuses is followed by a fetch and
    ``apply_state``, and nothing in it ever raises
    (``services/account_closure.py``).
    """
    from apps.billing.services.account_closure import (
        end_billing_for_deleted_user,
    )

    end_billing_for_deleted_user(user_id)
