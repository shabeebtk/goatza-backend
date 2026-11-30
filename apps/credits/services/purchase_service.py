"""
Buying a credit pack: a one-time payment (a Razorpay ORDER).

  1. ``start_pack_checkout`` — under the account's lock: an order at the
     provider and our ``CreditPurchase`` row (created), or the same row again
     for a double tap.
  2. The browser runs the provider's checkout for that order.
  3. ``confirm_pack_checkout`` — believed only by the signature over OUR
     stored order id; then the payment is FETCHED and handed to
     ``complete_purchase``.
  4. The webhook (``order.paid`` / ``payment.captured``) and the hourly job
     (stale purchases) hand the same payment to the same function.

``complete_purchase`` IS THE ONE PATH that makes a purchase paid: the receipt
(a billing ``Payment`` with a gapless receipt number), the purchase, the lot
and the receipt email, in one transaction under the account's lock. It is
idempotent, so the confirm, the webhook and the job may all reach it.

Every refusal is a ``BillingError`` (billing's view mixin maps it):
``credits_closed`` 403, ``invalid_pack`` 400, ``wrong_audience`` 400,
``forbidden`` 403, ``payments_unavailable`` 503, ``invalid_signature`` 400,
``not_found`` 404. Nothing here logs a key, a signature or a body.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.billing.entitlements import ORGANIZATION, account_for_actor
from apps.billing.errors import BillingError
from apps.billing.models import Payment, ReceiptCounter
from apps.billing.payments.base import ProviderError, ProviderOrder
from apps.billing.payments.registry import get_provider, provider_for_new
from apps.billing.services import subscription_service as subscriptions
from apps.credits.models import CreditLot, CreditPack, CreditPurchase
from apps.credits.services import credit_service
from apps.organization.models import OrganizationMember
from apps.organization.permissions import OrgPermission, has_org_permission

logger = logging.getLogger(__name__)

P = CreditPurchase.Status

# A checkout opened and not finished is reused for this long (double taps).
REUSE_WINDOW = timedelta(minutes=30)

INVALID_PACK_MESSAGE = "That pack can't be bought."
NOT_FOUND_MESSAGE = "This purchase wasn't found."


def provider_for_purchase(purchase):
    """The provider and account this purchase's order was made on."""
    return get_provider(purchase.provider, purchase.account_label)


def pack_description(purchase_or_pack) -> str:
    """'Credits · 550 (500 + 50 bonus)', or 'Credits · 100' with no bonus:
    what the receipt and the provider's checkout say it was for."""
    credits = purchase_or_pack.credits
    bonus = purchase_or_pack.bonus_credits
    total = credits + bonus
    if bonus:
        return f"Credits · {total:,} ({credits:,} + {bonus:,} bonus)"
    return f"Credits · {total:,}"


def lot_reason(purchase) -> str:
    return f"Pack · {purchase.total:,} credits"


def _wrong_audience_message(pack):
    if pack.audience == ORGANIZATION:
        return (
            f"{pack.name} is for clubs. Switch to your club's account to buy "
            f"it."
        )
    return f"{pack.name} is for people. Switch to your personal account to buy it."


def _require_manager_after_lock(actor):
    """For a club, the acting member again, read after the lock: an owner
    demoted since the request began must not finish a purchase."""
    if not actor.is_org:
        return
    member = OrganizationMember.objects.filter(
        pk=actor.organization_member.pk
    ).first()
    if not has_org_permission(member, OrgPermission.BILLING_MANAGE):
        raise subscriptions._forbidden()


def _order_of(purchase):
    """The order to hand checkout again, rebuilt from our row (no call)."""
    return ProviderOrder(
        id=purchase.provider_order_id,
        amount=purchase.amount,
        currency=purchase.currency,
        status="created",
        receipt=str(purchase.pk),
        created_at=purchase.created_at,
    )


# ---------------------------------------------------------------------
# Checkout and confirm
# ---------------------------------------------------------------------

def start_pack_checkout(actor, pack_key):
    """``{purchase_id, checkout}``: the provider's order checkout options."""
    account = account_for_actor(actor)
    user = subscriptions.paying_user(actor)
    now = timezone.now()

    with transaction.atomic():
        credit_service.lock_account(account)
        subscriptions.require_credits_open()

        pack = CreditPack.objects.filter(
            key=str(pack_key or "").strip(), is_active=True
        ).first()
        if pack is None:
            raise BillingError("invalid_pack", INVALID_PACK_MESSAGE)
        if not pack.is_for(account.kind):
            raise BillingError("wrong_audience", _wrong_audience_message(pack))
        if not subscriptions.can_manage(actor):
            raise subscriptions._forbidden()
        _require_manager_after_lock(actor)

        row = (
            CreditPurchase.objects
            .filter(
                status=P.CREATED,
                pack=pack,
                amount=pack.amount,
                currency=pack.currency,
                created_at__gte=now - REUSE_WINDOW,
                provider_order_id__isnull=False,
                **credit_service.account_fields(account),
            )
            .order_by("-created_at", "-id")
            .first()
        )
        try:
            if row is not None:
                provider = subscriptions._configured(provider_for_purchase(row))
                order = _order_of(row)
            else:
                provider = subscriptions._configured(
                    provider_for_new(account, pack.currency)
                )
                row = CreditPurchase(
                    **credit_service.account_fields(account),
                    pack=pack,
                    pack_key=pack.key,
                    pack_name=pack.name,
                    credits=pack.credits,
                    bonus_credits=pack.bonus_credits,
                    amount=pack.amount,
                    currency=pack.currency,
                    provider=provider.name,
                    account_label=provider.account,
                    status=P.CREATED,
                    started_by=user,
                )
                # Our id is chosen at construction (UUIDv7), so it goes into
                # the order as its receipt before the row is saved.
                order = provider.create_order(
                    amount=row.amount,
                    currency=row.currency,
                    receipt=str(row.pk),
                    notes={
                        "goatza_purchase_id": str(row.pk),
                        "account_type": account.kind,
                        "account_id": str(account.id),
                        "pack_key": pack.key,
                    },
                )
                row.provider_order_id = order.id
                row.save()
                logger.info(
                    "[CREDITS] purchase created | id=%s pack=%s provider=%s:%s "
                    "account=%s:%s",
                    row.pk, pack.key, row.provider, row.account_label,
                    account.kind, account.id,
                )
            options = provider.order_checkout_options(
                order,
                user=user,
                account_name=subscriptions.account_name(account),
                description=pack_description(row),
            )
        except ProviderError as exc:
            if exc.code == "not_configured":
                raise subscriptions._unavailable()
            raise subscriptions._unavailable(exc.message)

    return {"purchase_id": str(row.pk), "checkout": options}


def _own_purchase(account, purchase_id):
    from utils.validations import is_valid_uuid

    if not purchase_id or not is_valid_uuid(str(purchase_id)):
        raise BillingError("not_found", NOT_FOUND_MESSAGE, 404)
    row = CreditPurchase.objects.filter(
        pk=purchase_id, **credit_service.account_fields(account)
    ).first()
    if row is None:
        raise BillingError("not_found", NOT_FOUND_MESSAGE, 404)
    return row


def confirm_pack_checkout(actor, purchase_id, payment_id, signature):
    """
    The browser says the order was paid. Believed only by the signature,
    checked against OUR stored order id — never one the browser sends. Then
    the payment is FETCHED and completed. A repeat answers the same. A fetch
    that fails still answers 200 with the purchase still "created": the
    webhook or the hourly job completes it.

    Returns the purchase (refreshed).
    """
    subscriptions._require_manage(actor)
    account = account_for_actor(actor)
    row = _own_purchase(account, purchase_id)

    provider = provider_for_purchase(row)
    verified = bool(row.provider_order_id) and provider.verify_order_payment(
        order_id=row.provider_order_id,
        payment_id=payment_id,
        signature=signature,
    )
    if not verified:
        logger.warning(
            "[CREDITS] checkout signature refused | purchase=%s provider=%s:%s",
            row.pk, row.provider, row.account_label,
        )
        raise BillingError(
            "invalid_signature", subscriptions.INVALID_SIGNATURE_MESSAGE
        )

    if row.status == P.PAID:
        return row
    try:
        payment = provider.fetch_payment(payment_id)
    except ProviderError as exc:
        logger.warning(
            "[CREDITS] confirm could not fetch | purchase=%s code=%s",
            row.pk, exc.code,
        )
        return row
    return complete_purchase(row, payment, source="confirm")


# ---------------------------------------------------------------------
# THE one path to "paid"
# ---------------------------------------------------------------------

def _receipt_payment(purchase, provider_payment, status, now):
    """
    The billing ``Payment`` for this charge, upserted by the provider's
    payment id, as ``record_payment`` does for a subscription. The FIRST
    capture gets its receipt number (gapless, in this transaction), its
    description and ``paid_at``; there is no period. A failed one has none.
    """
    payment, created = Payment.objects.select_for_update().get_or_create(
        provider_payment_id=provider_payment.id,
        defaults={
            "user_id": purchase.user_id,
            "organization_id": purchase.organization_id,
            "subscription": None,
            "provider": purchase.provider,
            "account": purchase.account_label,
            "amount": provider_payment.amount,
            "currency": provider_payment.currency or purchase.currency,
            "status": status,
            "method": provider_payment.method[:20],
            "method_detail": provider_payment.method_detail[:80],
            "description": pack_description(purchase),
        },
    )
    if not created:
        # A captured charge never goes back to failed; refunded is final.
        if payment.status == Payment.Status.FAILED:
            payment.status = status
        if provider_payment.method_detail:
            payment.method = provider_payment.method[:20]
            payment.method_detail = provider_payment.method_detail[:80]

    first_capture = (
        payment.status == Payment.Status.CAPTURED
        and payment.receipt_number is None
    )
    if first_capture:
        payment.paid_at = provider_payment.created_at or now
        payment.receipt_number = ReceiptCounter.next_receipt_number(
            subscriptions._receipt_year(payment.paid_at)
        )
        payment.description = pack_description(purchase)
    payment.save()
    return payment


def complete_purchase(purchase, provider_payment, *, source):
    """
    Make a purchase paid from ``provider_payment`` (a ``ProviderPayment``
    just fetched), or record that it failed. Returns the purchase.

    * Under the account's lock, then the purchase row's.
    * Already paid (or refunded) → returned as it is: idempotent.
    * The payment must be for THIS order, its amount and its currency; any
      other is logged at ERROR and the purchase is left alone.
    * ``authorized`` → captured for OUR stored amount, then used.
    * ``captured`` → the receipt (``Payment`` + receipt number), the
      purchase paid, ``add_lot`` (credits + bonus, 12 months), and after
      commit the receipt email. A captured payment completes a purchase
      that was marked failed or expired too: the money was taken.
    * ``failed`` → the purchase failed and the payment kept with no receipt
      (a later capture on the same order still completes it).
    """
    now = timezone.now()
    account = credit_service.account_of(purchase)

    with transaction.atomic():
        credit_service.lock_account(account)
        row = CreditPurchase.objects.select_for_update().get(pk=purchase.pk)
        if row.status in (P.PAID, P.REFUNDED):
            return row

        currency = (provider_payment.currency or "").upper()
        if (
            not row.provider_order_id
            or provider_payment.order_id != row.provider_order_id
            or provider_payment.amount != row.amount
            or currency != row.currency
        ):
            logger.error(
                "[CREDITS] payment does not match its purchase, left alone | "
                "purchase=%s payment=%s amount=%s currency=%s source=%s",
                row.pk, provider_payment.id, provider_payment.amount,
                currency, source,
            )
            return row

        payment = provider_payment
        if payment.status == "authorized":
            payment = provider_for_purchase(row).capture_payment(
                payment.id, amount=row.amount, currency=row.currency
            )

        if payment.status == "captured":
            receipt = _receipt_payment(row, payment, Payment.Status.CAPTURED, now)
            row.status = P.PAID
            row.paid_at = receipt.paid_at
            row.payment = receipt
            row.save()
            credit_service.add_lot(
                account,
                source=CreditLot.Source.PACK,
                credits=row.total,
                expires_at=credit_service.purchased_expiry(now),
                reason=lot_reason(row),
                purchase=row,
                payment=receipt,
                now=now,
            )
            logger.info(
                "[CREDITS] purchase paid | id=%s receipt=%s credits=%s "
                "source=%s",
                row.pk, receipt.receipt_number, row.total, source,
            )
            payment_id = receipt.pk

            def send():
                from utils.transactional_emails import send_credits_receipt_email

                fresh = (
                    Payment.objects
                    .select_related("user", "organization")
                    .filter(pk=payment_id)
                    .first()
                )
                if fresh is not None:
                    send_credits_receipt_email(fresh)

            transaction.on_commit(send, robust=True)
            return row

        if payment.status == "failed":
            _receipt_payment(row, payment, Payment.Status.FAILED, now)
            if row.status == P.CREATED:
                row.status = P.FAILED
                row.save()
            logger.info(
                "[CREDITS] purchase payment failed | id=%s payment=%s "
                "source=%s",
                row.pk, payment.id, source,
            )
            return row

        logger.info(
            "[CREDITS] purchase payment not final | id=%s payment=%s "
            "status=%s source=%s",
            row.pk, payment.id, payment.status, source,
        )
        return row


def captured_payment_of_order(provider, order_id):
    """The order's captured payment (else an authorised one), or None."""
    payments = provider.fetch_order_payments(order_id)
    for status in ("captured", "authorized"):
        for payment in payments:
            if payment.status == status:
                return payment
    return None


# ---------------------------------------------------------------------
# Admin: a refunded duplicate charge
# ---------------------------------------------------------------------

def mark_refunded(purchase, *, by=None):
    """
    A paid purchase whose money was refunded from the provider's dashboard
    (a duplicate charge, the one refund there is): what is LEFT of its lot is
    reversed (credits already spent are not taken back), the purchase and its
    receipt become refunded. Returns True when it changed anything.
    """
    account = credit_service.account_of(purchase)
    with transaction.atomic():
        credit_service.lock_account(account)
        row = CreditPurchase.objects.select_for_update().get(pk=purchase.pk)
        if row.status != P.PAID:
            return False
        lot = CreditLot.objects.filter(purchase=row).first()
        if lot is not None:
            credit_service.reverse_lot(
                lot, reason="Refunded · duplicate charge", by=by
            )
        row.status = P.REFUNDED
        row.save()
        if row.payment_id:
            receipt = Payment.objects.select_for_update().get(pk=row.payment_id)
            if receipt.status == Payment.Status.CAPTURED:
                receipt.status = Payment.Status.REFUNDED
                receipt.save()
    logger.info(
        "[CREDITS] purchase marked refunded | id=%s by=%s",
        purchase.pk, getattr(by, "pk", None),
    )
    return True
