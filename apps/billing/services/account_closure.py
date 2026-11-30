"""
Stopping the money when a person deletes their account.

A deleted account must not keep being charged. Two kinds of subscription can
point at the person:

  a) THEIR OWN (``user`` = them). Every one that is not terminal and reached
     the provider is cancelled there NOW (``at_period_end=False``) and applied
     with ``apply_state``, which ends a deleted person's Pro at once (no
     refund) and is told not to email. A ``created`` row that never reached
     the provider is expired here. A cancelled one still inside its paid
     period charges nothing, so the provider is not asked; its period is
     closed so Pro ends now there too.

  b) A CLUB'S THAT THEY PAID FOR (``started_by`` = them, ``organization``
     set). The club did nothing wrong, so it keeps Pro until the paid period
     ends; only the person's card or UPI mandate must stop. The current one
     is cancelled at period end, a switch or resume waiting to start is
     cancelled now, and the club's billing recipients get the usual
     "cancelled" email with one extra line saying why. The sole-owner rule
     (``account_deletion_service``) already guarantees the club still has an
     owner to start Pro again.

BOTH KINDS (``Plan.kind``). A membership and a credits subscription are
handled alike: a person's own credits autopay is cancelled now, and a club's
they paid for runs to its period end, its billing recipients told once per
kind with the same extra line.

CALLED FROM TWO PLACES:

  * ``confirm_account_deletion`` enqueues ``billing.end_for_deleted_account``
    after its commit;
  * ``purge_deleted_accounts`` calls it for each account right BEFORE that
    account's purge transaction, never inside it (it makes HTTP calls): the
    safety net for a task that never ran.

IDEMPOTENT, AND NEVER RAISES. Terminal rows are skipped (a second run finds
nothing to cancel). A cancel the provider refuses (already cancelled there,
say) is followed by a fetch and ``apply_state``; one still live after that is
logged at ERROR with its id and the run carries on. Every failure is logged
and counted, never raised.
"""

import logging

from django.db import transaction
from django.utils import timezone

from apps.billing.entitlements import account_for_org
from apps.billing.models import ACCESS_STATUSES, Subscription, SubscriptionStatus
from apps.billing.payments.base import ProviderError
from apps.billing.payments.registry import provider_for
from apps.billing.services.subscription_service import (
    CANCELLABLE_STATUSES,
    TERMINAL_STATUSES,
    _has_successor,
    _is_flagged,
    apply_state,
    current_subscription,
)

logger = logging.getLogger(__name__)

S = SubscriptionStatus

SOURCE = "account_deleted"


def _new_counts():
    return {
        "own_cancelled": 0,
        "own_expired": 0,
        "own_closed": 0,
        "org_ending": 0,
        "org_cancelled": 0,
        "org_expired": 0,
        "club_emails": 0,
        "still_live": 0,
        "failed": 0,
    }


def end_billing_for_deleted_user(user_id) -> dict:
    """
    Stop every subscription a deleted person's money is behind (module
    docstring). Returns counts by outcome. Never raises.
    """
    counts = _new_counts()
    now = timezone.now()

    for part in (_end_own, _end_club):
        try:
            part(user_id, counts, now)
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "[BILLING] account closure failed | user=%s part=%s",
                user_id, part.__name__,
            )

    if any(counts.values()):
        logger.info("[BILLING] account closure | user=%s %s", user_id, counts)
    return counts


# ---------------------------------------------------------------------
# The person's own subscriptions
# ---------------------------------------------------------------------

def _end_own(user_id, counts, now):
    rows = list(
        Subscription.objects
        .filter(user_id=user_id)
        .exclude(status__in=TERMINAL_STATUSES)
        .order_by("created_at", "id")
    )
    for row in rows:
        _guard(row, counts, lambda r=row: _stop_now(r, counts, "own", now))

    # Cancelled already (from the UPI app, say) and still inside its paid
    # period: nothing to stop at the provider, but Pro ends now. A fresh
    # clock, so the rows apply_state just closed above are not taken again.
    cutoff = timezone.now()
    for row in Subscription.objects.filter(
        user_id=user_id, status=S.CANCELLED, current_period_end__gt=cutoff
    ):
        _guard(row, counts, lambda r=row: _close_period(r, counts, cutoff))


def _close_period(row, counts, now):
    row.current_period_end = now
    row.ended_at = now
    row.next_charge_at = None
    # save(), not update(): the signals clear the account's cache and
    # re-sync its badge.
    row.save(update_fields=[
        "current_period_end", "ended_at", "next_charge_at", "updated_at",
    ])
    counts["own_closed"] += 1


# ---------------------------------------------------------------------
# Clubs' subscriptions this person paid for
# ---------------------------------------------------------------------

def _end_club(user_id, counts, now):
    rows = list(
        Subscription.objects
        .filter(started_by_id=user_id, organization__isnull=False)
        .exclude(status__in=TERMINAL_STATUSES)
        .select_related("organization", "plan")
        .order_by("created_at", "id")
    )

    # Which clubs had something of ours changed, per kind, so each club hears
    # once about its membership and once about its credits autopay.
    touched = {}
    for row in rows:
        changed = _guard(
            row, counts, lambda r=row: _end_club_row(r, counts, now)
        )
        if changed:
            touched.setdefault(
                (row.organization_id, row.plan.kind),
                (row.organization, row.plan.kind),
            )

    for organization, kind in touched.values():
        _guard(
            organization, counts,
            lambda o=organization, k=kind: _tell_club(o, k, counts),
        )


def _end_club_row(row, counts, now):
    """True when this row was changed in a way the club should hear about."""
    starts_later = row.starts_at is not None and row.starts_at > now

    if row.status in ACCESS_STATUSES and starts_later:
        # A switch or a resume waiting to start: it hasn't charged for any
        # time yet, so it goes now.
        _stop_now(row, counts, "org", now)
        return True

    if row.status in CANCELLABLE_STATUSES:
        if _is_flagged(row):
            return False
        return _end_at_period_end(row, counts)

    # created (a checkout never finished), halted, paused: none gives the
    # club anything, and none may charge again.
    _stop_now(row, counts, "org", now)
    return False


def _end_at_period_end(row, counts):
    """The club's current plan: it stays until its paid period ends and is
    never charged again."""
    provider = provider_for(row)
    try:
        remote = provider.cancel_subscription(
            row.provider_subscription_id, at_period_end=True
        )
    except ProviderError as exc:
        remote = _fetch_after_refusal(row, provider, exc, counts)
        if remote is None:
            return False
        row = apply_state(row, remote, source=SOURCE, notify=False)
    else:
        row = apply_state(
            row, remote, source=SOURCE, mark_cancel=True, notify=False
        )

    if row.status in ACCESS_STATUSES and not _is_flagged(row):
        counts["still_live"] += 1
        logger.error(
            "[BILLING] account closure: club subscription still renews | "
            "subscription=%s status=%s",
            row.pk, row.status,
        )
        return False
    counts["org_ending"] += 1
    return True


def _tell_club(organization, kind, counts):
    """
    The usual "cancelled" email, with the line that says why, once this
    ``kind``'s subscription is really set to end for the club: it ends at the
    period end and nothing carries on after it. A club that still has one
    carrying on (another owner's) hears nothing.
    """
    now = timezone.now()
    current = current_subscription(
        account_for_org(organization), now, kind=kind
    )
    if (
        current is None
        or not _is_flagged(current)
        or not current.gives_access(now)
        or _has_successor(current)
    ):
        return
    subscription_id = current.pk

    def send():
        from utils.transactional_emails import send_billing_cancelled_email

        row = (
            Subscription.objects
            .select_related("plan", "organization")
            .filter(pk=subscription_id)
            .first()
        )
        if row is not None:
            send_billing_cancelled_email(row, paid_by_deleted_account=True)

    transaction.on_commit(send, robust=True)
    counts["club_emails"] += 1


# ---------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------

def _guard(subject, counts, step):
    """Run one row's step; a failure is logged and counted, never raised."""
    try:
        return step()
    except Exception:
        counts["failed"] += 1
        logger.exception(
            "[BILLING] account closure step failed | %s=%s",
            type(subject).__name__.lower(), subject.pk,
        )
        return False


def _expire_locally(row, now):
    """A checkout that never finished: it lapses here, as the reconcile job
    lets one lapse after 24 hours. It never charged and never will."""
    row.status = S.EXPIRED
    row.ended_at = now
    row.last_synced_at = now
    row.save()


def _stop_now(row, counts, whose, now):
    """
    Cancel at the provider NOW and apply what it says, emails off. True when
    the row ends up terminal (nothing can charge again).
    """
    if not row.provider_subscription_id:
        if row.status == S.CREATED:
            _expire_locally(row, now)
            counts[f"{whose}_expired"] += 1
            return True
        counts["still_live"] += 1
        logger.error(
            "[BILLING] account closure: live subscription with no provider "
            "id | subscription=%s status=%s",
            row.pk, row.status,
        )
        return False

    provider = provider_for(row)
    try:
        remote = provider.cancel_subscription(
            row.provider_subscription_id, at_period_end=False
        )
    except ProviderError as exc:
        remote = _fetch_after_refusal(row, provider, exc, counts)
        if remote is None:
            return False
        if remote.status == S.CREATED:
            # Abandoned at checkout and not cancellable: nothing was ever
            # authorised, so it lapses here.
            _expire_locally(row, now)
            counts[f"{whose}_expired"] += 1
            return True

    row = apply_state(row, remote, source=SOURCE, notify=False)
    if row.status not in TERMINAL_STATUSES:
        counts["still_live"] += 1
        logger.error(
            "[BILLING] account closure: subscription still live after cancel "
            "| subscription=%s status=%s",
            row.pk, row.status,
        )
        return False
    counts[f"{whose}_cancelled"] += 1
    return True


def _fetch_after_refusal(row, provider, exc, counts):
    """
    The provider refused the cancel (it may already be cancelled there).
    Fetch its state instead; None when even that fails, logged at ERROR.
    """
    logger.warning(
        "[BILLING] account closure: cancel refused | subscription=%s code=%s",
        row.pk, exc.code,
    )
    try:
        return provider.fetch_subscription(row.provider_subscription_id)
    except ProviderError as fetch_exc:
        counts["still_live"] += 1
        logger.error(
            "[BILLING] account closure: could not cancel or fetch | "
            "subscription=%s cancel_code=%s fetch_code=%s",
            row.pk, exc.code, fetch_exc.code,
        )
        return None
