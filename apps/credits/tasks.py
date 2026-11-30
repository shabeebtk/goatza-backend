# credits/tasks.py
"""
Celery tasks for credits — THIN, per CLAUDE.md ("Background jobs"): the work
is in ``services/credit_jobs.py``, each scheduled job behind a management
command, so the same code runs from beat, from the Render Cron fallback and
from a shell.
"""

from celery import shared_task
from django.core.management import call_command


@shared_task(name="credits.expire", acks_late=True)
def expire():
    """
    Hourly at :35: every account's due lots → 0, one "expire" ledger row per
    account; then purchases whose checkout was never finished (24 h): paid at
    the provider → completed, else expired.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: an expired lot has
    nothing left to expire, completing a purchase is idempotent
    (``complete_purchase``), and a purchase is expired by a conditional
    update from ``created``.
    """
    call_command("expire_credits")


@shared_task(name="credits.grant_monthly", acks_late=True)
def grant_monthly():
    """
    Hourly at :40: Pro's monthly credits to every eligible account that is
    due, while ``credits_open`` is on.

    ``acks_late=True`` because it is SAFE TO RUN TWICE: under the account's
    lock, ``next_grant_at`` moves a month ahead in the same transaction as
    the lot, so a redelivery finds nothing due.
    """
    call_command("grant_monthly_credits")


@shared_task(name="credits.grant_for_account", acks_late=True)
def grant_for_account(kind, account_id):
    """
    One account's Pro monthly credits, queued after commit when a membership
    subscription starts giving access, so a new Pro member sees them at once.
    The same rules as the hourly job, and a no-op when not due.

    ``acks_late=True`` for the same reason as ``grant_monthly``.
    """
    from apps.billing.entitlements import Account
    from apps.credits.services.credit_jobs import grant_for_account as grant

    grant(Account(kind=kind, id=account_id))


@shared_task(name="credits.expiry_reminders", acks_late=True)
def expiry_reminders():
    """
    Daily 10:15 IST: "{n} credits expire on {date}", for bought or given
    credits expiring within 7 days.

    ``acks_late=True`` although it sends email, because a redelivery CANNOT
    send twice: each lot is claimed by a conditional update of
    ``reminded_at`` before its email goes, and an account is mailed only for
    the lots its run claimed.
    """
    call_command("send_credit_expiry_reminders")
