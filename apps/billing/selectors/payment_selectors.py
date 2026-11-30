"""
An account's payments and one receipt — reads only. The views decide who may
ask (a person their own; a club's need ``billing.manage``).

Newest first, 20 a page, by an opaque cursor over ``(created_at, id)``, the
same shape as the enquiry inbox: a page never repeats or skips a row when a
new payment lands while someone scrolls.
"""

import base64
import binascii
import json
from datetime import datetime

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q

from apps.billing.errors import BillingError
from apps.billing.models import Payment
from apps.billing.services.subscription_service import (
    account_fields,
    account_name,
)
from utils.validations import is_valid_uuid

PAGE_SIZE = 20
BAD_CURSOR = "This list changed. Refresh and try again."
NOT_FOUND = "This receipt wasn't found."


def encode_cursor(payment):
    raw = json.dumps([payment.created_at.isoformat(), str(payment.id)])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(value):
    try:
        padded = value + "=" * (-len(value) % 4)
        created_at, payment_id = json.loads(base64.urlsafe_b64decode(padded))
        created_at = datetime.fromisoformat(created_at)
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError):
        raise BillingError("invalid_cursor", BAD_CURSOR)
    if created_at.tzinfo is None or not is_valid_uuid(str(payment_id)):
        raise BillingError("invalid_cursor", BAD_CURSOR)
    return created_at, payment_id


def payment_row(payment) -> dict:
    return {
        "id": str(payment.id),
        "receipt_number": payment.receipt_number,
        "status": payment.status,
        "paid_at": payment.paid_at,
        "created_at": payment.created_at,
        "amount": payment.amount,
        "currency": payment.currency,
        "description": payment.description,
        "method_detail": payment.method_detail,
    }


def payments_page(account, cursor="") -> dict:
    """``{results, next_cursor}`` for GET /billing/payments."""
    rows = Payment.objects.filter(**account_fields(account))
    cursor = (cursor or "").strip()
    if cursor:
        created_at, payment_id = decode_cursor(cursor)
        rows = rows.filter(
            Q(created_at__lt=created_at)
            | Q(created_at=created_at, id__lt=payment_id)
        )
    page = list(rows.order_by("-created_at", "-id")[: PAGE_SIZE + 1])
    has_more = len(page) > PAGE_SIZE
    page = page[:PAGE_SIZE]
    return {
        "results": [payment_row(payment) for payment in page],
        "next_cursor": encode_cursor(page[-1]) if has_more and page else None,
    }


def _payer(payment):
    """Who went through checkout for a club's charge, or None."""
    if payment.subscription is not None:
        return payment.subscription.started_by
    try:
        return payment.credit_purchase.started_by
    except ObjectDoesNotExist:
        return None


def receipt(account, payment_id) -> dict:
    """
    One receipt. Another account's id, or junk, is the same 404. The buyer's
    email is the person's own, or for a club the member who paid: the one who
    went through checkout for the subscription, or for a credit pack.
    """
    if not is_valid_uuid(str(payment_id)):
        raise BillingError("not_found", NOT_FOUND, 404)
    payment = (
        Payment.objects
        .filter(pk=payment_id, **account_fields(account))
        .select_related(
            "user", "subscription__started_by", "credit_purchase__started_by"
        )
        .first()
    )
    if payment is None:
        raise BillingError("not_found", NOT_FOUND, 404)

    if payment.user_id:
        buyer_email = payment.user.email or ""
    else:
        payer = _payer(payment)
        buyer_email = (payer.email or "") if payer else ""

    return {
        **payment_row(payment),
        "period_start": payment.period_start,
        "period_end": payment.period_end,
        "provider_payment_id": payment.provider_payment_id,
        "seller": {
            "name": settings.BILLING_SELLER_NAME,
            "email": settings.BILLING_SUPPORT_EMAIL,
            "phone": settings.BILLING_SUPPORT_PHONE,
        },
        "buyer": {"name": account_name(account), "email": buyer_email},
    }
