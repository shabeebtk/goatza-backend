"""
The scheduled work behind payments. Each function is one job: a beat entry
(core/settings.py), a task (apps/billing/tasks.py) and a management command
for the Render Cron fallback all call it.

* ``reconcile_subscriptions`` — every 30 minutes. Webhooks are an
  optimisation; this is what keeps our rows right when one is lost. Both
  kinds (``Plan.kind``); finishing a switch is membership only.
* ``send_renewal_reminders`` — daily 10:05 IST.
* ``purge_provider_events`` — daily 04:00 IST.

All three are SAFE TO RUN TWICE (each docstring says how), which is why their
tasks are ``acks_late=True``.
"""

import logging
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from apps.billing.catalog import MEMBERSHIP
from apps.billing.models import (
    ACCESS_STATUSES,
    ProviderEvent,
    Subscription,
    SubscriptionStatus,
)
from apps.billing.payments.base import ProviderError
from apps.billing.payments.registry import provider_for
from apps.billing.services.subscription_service import (
    CANCELLABLE_STATUSES,
    SWITCHABLE_STATUSES,
    TERMINAL_STATUSES,
    apply_state,
    finish_switch,
)

logger = logging.getLogger(__name__)

S = SubscriptionStatus

RECONCILE_LIMIT = 200
STALE_CREATED = timedelta(hours=24)
STALE_SYNC = timedelta(hours=12)
REMINDER_FROM = timedelta(days=2)
REMINDER_TO = timedelta(days=3)
EVENT_RETENTION = timedelta(days=180)
PURGE_BATCH = 500


# ---------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------

def _reconcile_candidates(now, limit):
    """
    ``[(reason, Subscription)]``, at most ``limit``, in this order:

    1. ``created`` (checkout never finished) older than 24 h;
    2. scheduled rows (a switch or resume) whose start has come, not synced
       since;
    3. a switch's old subscription not yet cancelled at period end
       (membership only: a credits plan has no switch);
    4. anything not terminal (and not ``created``) not synced for 12 h, or
       still giving access past its period end.
    """
    picked, seen = [], set()

    def take(reason, queryset):
        for row in queryset[: max(0, limit - len(picked))]:
            if row.pk not in seen:
                seen.add(row.pk)
                picked.append((reason, row))

    take(
        "stale_created",
        Subscription.objects
        .filter(status=S.CREATED, created_at__lt=now - STALE_CREATED)
        .order_by("created_at"),
    )
    take(
        "scheduled_start",
        Subscription.objects
        .filter(status__in=ACCESS_STATUSES, starts_at__lte=now)
        .filter(Q(last_synced_at__isnull=True) | Q(last_synced_at__lt=F("starts_at")))
        .order_by("starts_at"),
    )
    take(
        "switch_leftover",
        Subscription.objects
        .filter(
            status__in=CANCELLABLE_STATUSES,
            cancel_at_period_end=False,
            replaced_by__status__in=SWITCHABLE_STATUSES,
            plan__kind=MEMBERSHIP,
        )
        .distinct()
        .order_by("created_at"),
    )
    take(
        "stale",
        Subscription.objects
        .exclude(status__in=TERMINAL_STATUSES)
        .exclude(status=S.CREATED)
        .filter(
            Q(last_synced_at__isnull=True)
            | Q(last_synced_at__lt=now - STALE_SYNC)
            | Q(status__in=ACCESS_STATUSES, current_period_end__lt=now)
        )
        .order_by(F("last_synced_at").asc(nulls_first=True)),
    )
    return picked


def _reconcile_one(reason, row, now):
    if reason == "switch_leftover":
        successor = (
            Subscription.objects
            .filter(replaces=row, status__in=SWITCHABLE_STATUSES)
            .order_by("-created_at").first()
        )
        if successor is not None:
            finish_switch(successor)
        return "switch_finished"

    if not row.provider_subscription_id:
        # Never reached the provider: nothing there to ask.
        if row.status == S.CREATED:
            row.status = S.EXPIRED
            row.ended_at = now
            row.last_synced_at = now
            row.save()
            return "expired"
        return "skipped"

    remote = provider_for(row).fetch_subscription(row.provider_subscription_id)
    if reason == "stale_created" and remote.status == S.CREATED:
        # Opened and abandoned. The provider lets it lapse on its own; ours
        # lapses here, so it is never reused and never counted.
        row.status = S.EXPIRED
        row.ended_at = now
        row.last_synced_at = now
        row.save()
        return "expired"

    apply_state(row, remote, source=f"reconcile:{reason}")
    return "synced"


def reconcile_subscriptions(now=None, limit=RECONCILE_LIMIT) -> dict:
    """
    Fetch and apply, at most ``limit`` rows a run. Returns counts by outcome.

    SAFE TO RUN TWICE: fetching and applying the provider's state is
    idempotent, an expired ``created`` row is never picked again, and a
    switch's old subscription is cancelled at most once (``finish_switch``
    skips one already set to end).
    """
    now = now or timezone.now()
    counts = {}
    for reason, row in _reconcile_candidates(now, limit):
        try:
            outcome = _reconcile_one(reason, row, now)
        except ProviderError as exc:
            logger.warning(
                "[BILLING] reconcile could not fetch | subscription=%s "
                "reason=%s code=%s",
                row.pk, reason, exc.code,
            )
            outcome = "provider_error"
        except Exception:
            logger.exception(
                "[BILLING] reconcile failed | subscription=%s reason=%s",
                row.pk, reason,
            )
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1

    if counts:
        logger.info("[BILLING] reconcile | %s", counts)
    return counts


# ---------------------------------------------------------------------
# Renewal reminders
# ---------------------------------------------------------------------

def send_renewal_reminders(now=None) -> int:
    """
    "<Plan> renews on <date> for ₹<amount>", two to three days before an
    active subscription that isn't cancelled is charged again, either kind
    ("Credits 300 / month renews on 12 Jan for ₹249"). Returns how many went
    out.

    SAFE TO RUN TWICE: each row is CLAIMED first, by a conditional update of
    ``reminder_sent_for`` to the charge date, and only the run that wins the
    claim sends. A charge date that moves (a new period) is a new reminder.
    """
    from utils.transactional_emails import send_billing_renewal_reminder_email

    now = now or timezone.now()
    due = (
        Subscription.objects
        .filter(
            status=S.ACTIVE,
            cancel_at_period_end=False,
            next_charge_at__gte=now + REMINDER_FROM,
            next_charge_at__lte=now + REMINDER_TO,
        )
        .exclude(reminder_sent_for=F("next_charge_at"))
        .select_related("plan", "user", "organization")
        .order_by("next_charge_at")
    )

    sent = 0
    for row in due:
        claimed = (
            Subscription.objects
            .filter(pk=row.pk, next_charge_at=row.next_charge_at)
            .exclude(reminder_sent_for=row.next_charge_at)
            # update(): a reminder decides nothing, so no signal is needed.
            .update(reminder_sent_for=row.next_charge_at)
        )
        if claimed:
            send_billing_renewal_reminder_email(row)
            sent += 1

    if sent:
        logger.info("[BILLING] renewal reminders | sent=%s", sent)
    return sent


# ---------------------------------------------------------------------
# Webhook log retention
# ---------------------------------------------------------------------

def purge_provider_events(now=None, batch_size=PURGE_BATCH) -> int:
    """
    Delete PROCESSED webhook events older than 180 days, in batches. One that
    never processed is kept (it is the evidence of what went wrong).

    SAFE TO RUN TWICE: a second run finds nothing past the cut-off.
    """
    cutoff = (now or timezone.now()) - EVENT_RETENTION
    deleted = 0
    while True:
        ids = list(
            ProviderEvent.objects
            .filter(processed_at__isnull=False, received_at__lt=cutoff)
            .values_list("id", flat=True)[:batch_size]
        )
        if not ids:
            return deleted
        deleted += ProviderEvent.objects.filter(id__in=ids).delete()[0]
