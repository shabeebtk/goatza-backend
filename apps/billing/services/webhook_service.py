"""
Provider webhooks: verified, logged once, then applied by FETCHING.

Webhooks arrive twice and out of order, so none of them is trusted for state:

  * de-duplicated by event id (``ProviderEvent``'s unique provider + account +
    event_id, and the row's lock while it is processed);
  * on ANY subscription event the subscription is FETCHED from the provider and
    THAT state is applied (``subscription_service.apply_state``), so a
    ``charged`` that overtakes its ``activated`` ends in the right place;
  * the payment a payload carries is recorded (``record_payment``), which is
    idempotent by the provider's payment id.

A subscription made outside the app, or an event type we don't act on, is
stored and marked processed: 200, nothing to retry. An unexpected exception is
saved on the event's ``error`` and answered 500, so the provider redelivers.

Nothing here logs a body or a signature: the account label, the event id and
type, and our subscription id.
"""

import logging
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.billing.models import ProviderEvent, Subscription
from apps.billing.payments.base import ProviderError
from apps.billing.services.subscription_service import (
    apply_state,
    finish_switch,
    record_payment,
)

logger = logging.getLogger(__name__)

ERROR_MAX_LENGTH = 2000


@dataclass(frozen=True)
class WebhookResult:
    status: int
    data: dict


def _find_subscription(provider, provider_subscription_id):
    if not provider_subscription_id:
        return None
    return (
        Subscription.objects
        .filter(
            provider=provider.name,
            account=provider.account,
            provider_subscription_id=provider_subscription_id,
        )
        .first()
    )


def _apply(provider, event):
    """What one verified event does. Runs inside the event's transaction."""
    kind = event.type

    if kind.startswith("subscription.") and event.subscription is not None:
        row = _find_subscription(provider, event.subscription.id)
        if row is None:
            return "unknown_subscription"
        remote = provider.fetch_subscription(row.provider_subscription_id)
        row = apply_state(row, remote, source=f"webhook:{kind}")
        finish_switch(row)
        if event.payment is not None:
            record_payment(row, event.payment)
        return "applied"

    if kind == "payment.failed" and event.payment is not None:
        row = _find_subscription(provider, event.payment.subscription_id)
        if row is None:
            return "unknown_subscription"
        record_payment(row, event.payment)
        return "applied"

    return "ignored"


def handle_webhook(provider, raw_body: bytes, headers) -> WebhookResult:
    """
    One delivery to ``provider`` (an account's instance). ``raw_body`` is the
    request body EXACTLY as received.
    """
    if not provider.verify_webhook(raw_body, headers):
        event_id = ""
        try:
            event_id = headers.get("X-Razorpay-Event-Id", "") or ""
        except Exception:
            pass
        logger.warning(
            "[BILLING] webhook signature refused | provider=%s account=%s "
            "event_id=%s",
            provider.name, provider.account, event_id[:100] or "-",
        )
        return WebhookResult(400, {"code": "invalid_signature"})

    try:
        event = provider.parse_webhook(raw_body, headers)
    except ProviderError:
        logger.warning(
            "[BILLING] webhook payload unreadable | provider=%s account=%s",
            provider.name, provider.account,
        )
        return WebhookResult(400, {"code": "bad_payload"})

    stored, _ = ProviderEvent.objects.get_or_create(
        provider=provider.name,
        account=provider.account,
        event_id=event.event_id[:100],
        defaults={"event_type": event.type[:64], "payload": event.raw},
    )
    if stored.processed_at is not None:
        return WebhookResult(200, {"duplicate": True})

    try:
        with transaction.atomic():
            locked = ProviderEvent.objects.select_for_update().get(pk=stored.pk)
            if locked.processed_at is not None:
                return WebhookResult(200, {"duplicate": True})
            outcome = _apply(provider, event)
            locked.processed_at = timezone.now()
            locked.error = ""
            locked.save(update_fields=["processed_at", "error"])
    except Exception as exc:
        logger.exception(
            "[BILLING] webhook failed | provider=%s account=%s event_id=%s "
            "type=%s",
            provider.name, provider.account, stored.event_id, event.type,
        )
        ProviderEvent.objects.filter(pk=stored.pk).update(
            error=f"{type(exc).__name__}: {exc}"[:ERROR_MAX_LENGTH]
        )
        return WebhookResult(500, {"code": "processing_failed"})

    logger.info(
        "[BILLING] webhook | provider=%s account=%s event_id=%s type=%s "
        "outcome=%s",
        provider.name, provider.account, stored.event_id, event.type, outcome,
    )
    return WebhookResult(200, {"duplicate": False, "outcome": outcome})
