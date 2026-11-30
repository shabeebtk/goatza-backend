"""
Razorpay, over plain ``requests`` (no SDK: a dozen endpoints and three HMACs
do not need one, and an SDK is one more thing that can log a body).

Subscriptions (Pro, autopay credits) and, from Phase 4A, ORDERS (a credit
pack: one payment, captured automatically).

THE ONLY CODE THAT SPEAKS RAZORPAY'S HTTP. Everything here turns Razorpay's
JSON into the dataclasses in ``base.py`` and its failures into
``ProviderError``; nothing decides what a status means for a plan.

WHAT IS LOGGED: method, path, HTTP status, Razorpay's request id and error
code. Never a key, a secret, a signature or a body. Ids in paths (``sub_…``,
``pay_…``, ``order_…``) are not secrets.

Statuses are Razorpay's own and our ``Subscription.Status`` uses the same
words: created, authenticated, active, pending, halted, cancelled, completed,
expired, paused (kept although we never pause). One Razorpay adds later comes
through unchanged, with an ERROR in the log; whoever applies it must refuse a
status it does not know.
"""

import hashlib
import hmac
import json
import logging
import re
from dataclasses import replace
from datetime import datetime, timezone as dt_timezone

import requests

from apps.billing.payments.base import (
    NOT_CONFIGURED_MESSAGE,
    PaymentProvider,
    ProviderError,
    ProviderEvent,
    ProviderOrder,
    ProviderPayment,
    ProviderSubscription,
)
from core.settings import razorpay_credentials

logger = logging.getLogger(__name__)

API_BASE = "https://api.razorpay.com/v1"
TIMEOUT_SECONDS = 10

# What the browser's checkout shows as the merchant, and its accent colour.
CHECKOUT_NAME = "Goatza"
CHECKOUT_THEME_COLOR = "#00b562"

# Our interval → Razorpay's period, and the words in the plan's name.
PERIODS = {"month": "monthly", "year": "yearly"}
PERIOD_WORDS = {"month": "Monthly", "year": "Yearly"}

# How many charges a subscription is made for. Razorpay needs a number and caps
# a UPI AutoPay / eMandate subscription at 10 years, so: 120 months, 10 years.
# Nobody is expected to reach the end; one who does buys again.
TOTAL_COUNT = {"month": 120, "year": 10}

# An order's receipt is OUR purchase id; Razorpay takes at most 40 characters
# (a UUID is 36).
ORDER_RECEIPT_MAX = 40

# How an order's payments are captured. Automatic, so a pack is paid the
# moment checkout succeeds; Razorpay requires the expiry period and the refund
# speed with it. 12 minutes is its minimum: a payment authorised later than
# that is left authorised, and ``capture_payment`` (purchase_service) or the
# 5-day manual window takes it from there, after which Razorpay refunds it.
ORDER_PAYMENT = {
    "capture": "automatic",
    "capture_options": {
        "automatic_expiry_period": 12,
        "manual_expiry_period": 7200,
        "refund_speed": "normal",
    },
}

SUBSCRIPTION_STATUSES = {
    status: status
    for status in (
        "created", "authenticated", "active", "pending", "halted",
        "cancelled", "completed", "expired", "paused",
    )
}

# Razorpay's netbanking / eMandate bank codes for the banks most people use.
# Anything else prints its code, which is still recognisable ("KVBL").
BANK_NAMES = {
    "HDFC": "HDFC Bank",
    "ICIC": "ICICI Bank",
    "SBIN": "State Bank of India",
    "UTIB": "Axis Bank",
    "KKBK": "Kotak Mahindra Bank",
    "YESB": "Yes Bank",
    "IDFB": "IDFC FIRST Bank",
    "INDB": "IndusInd Bank",
    "FDRL": "Federal Bank",
    "PUNB_R": "Punjab National Bank",
    "BARB_R": "Bank of Baroda",
    "CNRB": "Canara Bank",
    "UBIN": "Union Bank of India",
    "BKID": "Bank of India",
    "IOBA": "Indian Overseas Bank",
    "CBIN": "Central Bank of India",
    "SIBL": "South Indian Bank",
    "KARB": "Karnataka Bank",
    "CSBK": "CSB Bank",
    "IBKL": "IDBI Bank",
}

# An id that goes into a URL path. Razorpay's are sub_/pay_/plan_ + base62.
_ID_RE = re.compile(r"[A-Za-z0-9_]{1,64}")

UNAVAILABLE_MESSAGE = (
    "We couldn't reach the payment service. Please try again in a moment."
)
TIMEOUT_MESSAGE = (
    "The payment service didn't answer in time. Please try again in a moment."
)
BAD_RESPONSE_MESSAGE = (
    "The payment service sent something we didn't understand. Please try "
    "again in a moment."
)

_warned = set()


def _warn_once(what, message, *args, level=logging.WARNING):
    if what in _warned:
        return
    _warned.add(what)
    logger.log(level, message, *args)


# ---------------------------------------------------------------------
# Reading Razorpay's JSON
# ---------------------------------------------------------------------

def _ts(value):
    """A unix timestamp → aware UTC datetime. None, 0 and junk are None."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, tz=dt_timezone.utc)


def _int(value, default=None):
    """Razorpay sends some counts as strings ("5")."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _status(value) -> str:
    raw = _text(value).lower()
    status = SUBSCRIPTION_STATUSES.get(raw)
    if status is None:
        _warn_once(
            f"status:{raw}",
            "[BILLING] razorpay sent a subscription status we don't know | "
            "status=%s",
            raw,
            level=logging.ERROR,
        )
        return raw
    return status


def _subscription(entity) -> ProviderSubscription:
    if not isinstance(entity, dict) or not _text(entity.get("id")):
        raise ProviderError("bad_response", BAD_RESPONSE_MESSAGE)
    return ProviderSubscription(
        id=_text(entity["id"]),
        status=_status(entity.get("status")),
        plan_id=_text(entity.get("plan_id")),
        current_start=_ts(entity.get("current_start")),
        current_end=_ts(entity.get("current_end")),
        charge_at=_ts(entity.get("charge_at")),
        start_at=_ts(entity.get("start_at")),
        ended_at=_ts(entity.get("ended_at")),
        paid_count=_int(entity.get("paid_count"), 0),
        remaining_count=_int(entity.get("remaining_count")),
        short_url=_text(entity.get("short_url")),
        raw=entity,
    )


def _mask_vpa(vpa) -> str:
    """"rahul@okhdfcbank" → "ra•••@okhdfcbank". No "@": nothing is shown."""
    vpa = _text(vpa)
    handle, at, bank = vpa.partition("@")
    if not at or not handle or not bank:
        return ""
    return f"{handle[:2]}•••@{bank}"


def _bank_name(code) -> str:
    code = _text(code).upper()
    return BANK_NAMES.get(code, code)


def method_detail(entity) -> str:
    """
    The receipt's one line about how they paid, already masked.

    upi → "UPI · ra•••@okhdfcbank"; card → "Visa •••• 4242"; netbanking →
    "HDFC Bank netbanking"; emandate → "HDFC Bank eMandate"; anything else →
    the method title-cased.

    The card's network and last four come with a card payment in a webhook.
    ``GET /payments/{id}`` is not asked to ``expand[]=card``, so a payment
    fetched by hand may say only "Card".
    """
    method = _text(entity.get("method")).lower()

    if method == "upi":
        upi = entity.get("upi") if isinstance(entity.get("upi"), dict) else {}
        masked = _mask_vpa(entity.get("vpa") or upi.get("vpa"))
        return f"UPI · {masked}" if masked else "UPI"

    if method == "card":
        card = entity.get("card") if isinstance(entity.get("card"), dict) else {}
        network = _text(card.get("network"))
        last4 = _text(card.get("last4"))[-4:]
        if network.lower() in ("", "unknown"):
            network = "Card"
        return f"{network} •••• {last4}" if last4 else network

    if method in ("netbanking", "emandate"):
        word = "netbanking" if method == "netbanking" else "eMandate"
        bank = _bank_name(entity.get("bank"))
        return f"{bank} {word}" if bank else word[0].upper() + word[1:]

    return method.replace("_", " ").title()


def _payment(entity) -> ProviderPayment:
    if not isinstance(entity, dict) or not _text(entity.get("id")):
        raise ProviderError("bad_response", BAD_RESPONSE_MESSAGE)
    return ProviderPayment(
        id=_text(entity["id"]),
        subscription_id=_text(entity.get("subscription_id")) or None,
        amount=_int(entity.get("amount"), 0),
        currency=_text(entity.get("currency")).upper() or "INR",
        status=_text(entity.get("status")).lower(),
        method=_text(entity.get("method")).lower(),
        method_detail=method_detail(entity),
        created_at=_ts(entity.get("created_at")),
        order_id=_text(entity.get("order_id")) or None,
        raw=entity,
    )


def _order(entity) -> ProviderOrder:
    if not isinstance(entity, dict) or not _text(entity.get("id")):
        raise ProviderError("bad_response", BAD_RESPONSE_MESSAGE)
    return ProviderOrder(
        id=_text(entity["id"]),
        amount=_int(entity.get("amount"), 0),
        currency=_text(entity.get("currency")).upper() or "INR",
        status=_text(entity.get("status")).lower(),
        receipt=_text(entity.get("receipt")),
        created_at=_ts(entity.get("created_at")),
        raw=entity,
    )


def _header(headers, name) -> str:
    """
    One header from Django's ``request.headers`` (case-insensitive), a plain
    dict of any case, or ``request.META`` (``HTTP_X_…``).
    """
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        value = next(
            (v for k, v in headers.items() if str(k).lower() == lowered), None
        )
    if value is None:
        value = headers.get("HTTP_" + name.upper().replace("-", "_"))
    return _text(value)


def _request_id(response) -> str:
    for name in ("X-Razorpay-Request-Id", "Request-Id", "X-Request-Id"):
        value = response.headers.get(name)
        if value:
            return value
    return "-"


def _path_id(value, what) -> str:
    value = _text(value)
    if not _ID_RE.fullmatch(value):
        raise ProviderError(
            "bad_request", f"That {what} reference isn't valid.", status=None
        )
    return value


# ---------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------

class RazorpayProvider(PaymentProvider):
    """
    One Razorpay account. Its keys come from ``razorpay_credentials(account)``
    (core/settings.py) unless ``credentials`` is handed in (tests).
    """

    name = "razorpay"

    def __init__(self, account, credentials=None):
        super().__init__(account)
        self._credentials = (
            credentials if credentials is not None
            else razorpay_credentials(account)
        )

    def is_configured(self) -> bool:
        return self._credentials is not None

    def _keys(self):
        if self._credentials is None:
            _warn_once(
                f"keys:{self.account}",
                "[BILLING] razorpay account %r has no keys (needs KEY_ID, "
                "KEY_SECRET and WEBHOOK_SECRET); payments are off for it",
                self.account,
            )
            raise ProviderError("not_configured", NOT_CONFIGURED_MESSAGE)
        return self._credentials

    # ---- HTTP ----

    def _request(self, method, path, *, body=None):
        keys = self._keys()
        try:
            response = requests.request(
                method,
                f"{API_BASE}{path}",
                auth=(keys.key_id, keys.key_secret),
                json=body,
                headers={"Accept": "application/json"},
                timeout=TIMEOUT_SECONDS,
            )
        except requests.Timeout:
            logger.warning(
                "[BILLING] razorpay timeout | %s %s | account=%s after=%ss",
                method, path, self.account, TIMEOUT_SECONDS,
            )
            raise ProviderError("timeout", TIMEOUT_MESSAGE)
        except requests.RequestException as exc:
            # The exception's own text can carry the URL; its type is enough.
            logger.error(
                "[BILLING] razorpay transport error | %s %s | account=%s %s",
                method, path, self.account, type(exc).__name__,
            )
            raise ProviderError("unavailable", UNAVAILABLE_MESSAGE)

        status = response.status_code
        request_id = _request_id(response)
        try:
            data = response.json()
        except ValueError:
            data = None

        if status >= 400 or not isinstance(data, dict):
            error = data.get("error") if isinstance(data, dict) else None
            error = error if isinstance(error, dict) else {}
            code = _text(error.get("code")) or (
                "unavailable" if status >= 500 else "bad_response"
            )
            description = _text(error.get("description"))
            logger.log(
                logging.WARNING if 400 <= status < 500 else logging.ERROR,
                "[BILLING] razorpay error | %s %s | status=%s request_id=%s "
                "code=%s account=%s",
                method, path, status, request_id, code, self.account,
            )
            fallback = (
                UNAVAILABLE_MESSAGE if status >= 500 else BAD_RESPONSE_MESSAGE
            )
            raise ProviderError(code, description or fallback, status=status)

        logger.info(
            "[BILLING] razorpay | %s %s | status=%s request_id=%s account=%s",
            method, path, status, request_id, self.account,
        )
        return data

    # ---- plans ----

    def create_plan(self, price) -> str:
        interval = price.interval
        if interval not in PERIODS:
            raise ProviderError(
                "bad_request", "This price can't be bought right now."
            )
        data = self._request("POST", "/plans", body={
            "period": PERIODS[interval],
            "interval": 1,
            "item": {
                "name": f"{price.plan.name} ({PERIOD_WORDS[interval]})",
                "amount": price.amount,
                "currency": price.currency,
            },
            "notes": {"goatza_price_id": str(price.pk)},
        })
        plan_id = _text(data.get("id"))
        if not plan_id:
            raise ProviderError("bad_response", BAD_RESPONSE_MESSAGE)
        return plan_id

    # ---- subscriptions ----

    def create_subscription(self, *, provider_plan_id, interval, start_at=None,
                            notes) -> ProviderSubscription:
        if interval not in TOTAL_COUNT:
            raise ProviderError(
                "bad_request", "This price can't be bought right now."
            )
        body = {
            "plan_id": _path_id(provider_plan_id, "plan"),
            "total_count": TOTAL_COUNT[interval],
            "quantity": 1,
            "customer_notify": True,
            # Razorpay's notes are strings: at most 15, 256 characters each.
            "notes": {str(k): str(v)[:256] for k, v in (notes or {}).items()},
        }
        if start_at is not None:
            body["start_at"] = int(start_at.timestamp())
        return _subscription(
            self._request("POST", "/subscriptions", body=body)
        )

    def fetch_subscription(self, id) -> ProviderSubscription:
        sub_id = _path_id(id, "subscription")
        return _subscription(self._request("GET", f"/subscriptions/{sub_id}"))

    def cancel_subscription(self, id, *, at_period_end=True) -> ProviderSubscription:
        sub_id = _path_id(id, "subscription")
        return _subscription(self._request(
            "POST",
            f"/subscriptions/{sub_id}/cancel",
            body={"cancel_at_cycle_end": 1 if at_period_end else 0},
        ))

    # ---- payments ----

    def fetch_payment(self, id) -> ProviderPayment:
        pay_id = _path_id(id, "payment")
        return _payment(self._request("GET", f"/payments/{pay_id}"))

    def capture_payment(self, id, *, amount, currency) -> ProviderPayment:
        pay_id = _path_id(id, "payment")
        return _payment(self._request(
            "POST",
            f"/payments/{pay_id}/capture",
            body={"amount": int(amount), "currency": str(currency).upper()},
        ))

    # ---- orders ----

    def create_order(self, *, amount, currency, receipt, notes) -> ProviderOrder:
        return _order(self._request("POST", "/orders", body={
            "amount": int(amount),
            "currency": str(currency).upper(),
            "receipt": str(receipt)[:ORDER_RECEIPT_MAX],
            # Razorpay's notes are strings: at most 15, 256 characters each.
            "notes": {str(k): str(v)[:256] for k, v in (notes or {}).items()},
            "payment": ORDER_PAYMENT,
        }))

    def fetch_order(self, id) -> ProviderOrder:
        order_id = _path_id(id, "order")
        return _order(self._request("GET", f"/orders/{order_id}"))

    def fetch_order_payments(self, id) -> list:
        order_id = _path_id(id, "order")
        data = self._request("GET", f"/orders/{order_id}/payments")
        items = data.get("items")
        if not isinstance(items, list):
            raise ProviderError("bad_response", BAD_RESPONSE_MESSAGE)
        return [_payment(item) for item in items]

    # ---- signatures ----

    def verify_checkout(self, *, provider_subscription_id, payment_id,
                        signature) -> bool:
        """
        Razorpay's subscription checkout signature:
        HMAC-SHA256(key_secret, "<payment_id>|<subscription_id>").

        ``provider_subscription_id`` is OURS, from the stored row, never the
        one checkout sends back (Razorpay's own docs say the same).
        """
        if not self.is_configured():
            self._warn_unconfigured()
            return False
        payment_id = _text(payment_id)
        provider_subscription_id = _text(provider_subscription_id)
        signature = _text(signature)
        if not (payment_id and provider_subscription_id and signature):
            return False

        expected = hmac.new(
            self._credentials.key_secret.encode(),
            f"{payment_id}|{provider_subscription_id}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected.encode(), signature.encode())

    def verify_order_payment(self, *, order_id, payment_id, signature) -> bool:
        """
        Razorpay's order checkout signature:
        HMAC-SHA256(key_secret, "<order_id>|<payment_id>").

        ``order_id`` is OURS, from the stored purchase, never the one checkout
        sends back: a signature over an order the browser chose proves nothing
        about ours.
        """
        if not self.is_configured():
            self._warn_unconfigured()
            return False
        order_id = _text(order_id)
        payment_id = _text(payment_id)
        signature = _text(signature)
        if not (order_id and payment_id and signature):
            return False

        expected = hmac.new(
            self._credentials.key_secret.encode(),
            f"{order_id}|{payment_id}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected.encode(), signature.encode())

    def verify_webhook(self, raw_body: bytes, headers) -> bool:
        """
        X-Razorpay-Signature == HMAC-SHA256(webhook_secret, raw body), over the
        bytes EXACTLY as received: re-serialised JSON is not the same bytes.
        """
        if not self.is_configured():
            self._warn_unconfigured()
            return False
        if not isinstance(raw_body, (bytes, bytearray, memoryview)):
            logger.error(
                "[BILLING] verify_webhook needs the raw bytes, got %s",
                type(raw_body).__name__,
            )
            return False
        signature = _header(headers, "X-Razorpay-Signature")
        if not signature:
            return False

        expected = hmac.new(
            self._credentials.webhook_secret.encode(),
            bytes(raw_body),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected.encode(), signature.encode())

    def _warn_unconfigured(self):
        try:
            self._keys()
        except ProviderError:
            pass

    def parse_webhook(self, raw_body: bytes, headers) -> ProviderEvent:
        """
        The event id is the X-Razorpay-Event-Id header (what Razorpay repeats
        on a redelivery), or the body's sha256 when it is missing. The
        subscription, payment and order come from ``payload.<name>.entity``;
        a payment's order is also its own ``order_id``.
        """
        body = (
            raw_body.encode("utf-8") if isinstance(raw_body, str)
            else bytes(raw_body)
        )
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ProviderError("bad_payload", BAD_RESPONSE_MESSAGE)
        if not isinstance(data, dict) or not _text(data.get("event")):
            raise ProviderError("bad_payload", BAD_RESPONSE_MESSAGE)

        payload = data.get("payload")
        payload = payload if isinstance(payload, dict) else {}

        def entity(name):
            wrapper = payload.get(name)
            if isinstance(wrapper, dict) and isinstance(wrapper.get("entity"), dict):
                return wrapper["entity"]
            return None

        sub_entity = entity("subscription")
        pay_entity = entity("payment")
        order_entity = entity("order")
        subscription = _subscription(sub_entity) if sub_entity else None
        payment = _payment(pay_entity) if pay_entity else None
        order = _order(order_entity) if order_entity else None

        # A subscription's payment does not always name its subscription; the
        # event it came in does. The same for an order's payment.
        if payment and subscription and not payment.subscription_id:
            payment = replace(payment, subscription_id=subscription.id)
        if payment and order and not payment.order_id:
            payment = replace(payment, order_id=order.id)

        return ProviderEvent(
            event_id=(
                _header(headers, "X-Razorpay-Event-Id")
                or hashlib.sha256(body).hexdigest()
            ),
            type=_text(data["event"]),
            subscription=subscription,
            payment=payment,
            created_at=_ts(data.get("created_at")),
            order=order,
            raw=data,
        )

    # ---- the browser ----

    def checkout_options(self, subscription, *, user, account_name,
                         description) -> dict:
        """
        Razorpay Checkout's options for our ``Subscription`` row. ``key`` is the
        PUBLIC key id; the secret never leaves the server. The phone is
        prefilled only when it is verified: a wrong one sends the mandate's
        texts to a stranger.
        """
        keys = self._keys()
        if not subscription.provider_subscription_id:
            raise ProviderError(
                "not_ready", "This checkout isn't ready yet. Please try again."
            )

        return {
            "key": keys.key_id,
            "subscription_id": subscription.provider_subscription_id,
            "name": CHECKOUT_NAME,
            "description": description,
            "prefill": _prefill(user, account_name),
            "notes": {"goatza_subscription_id": str(subscription.pk)},
            "theme": {"color": CHECKOUT_THEME_COLOR},
        }

    def order_checkout_options(self, order, *, user, account_name,
                               description) -> dict:
        """
        Razorpay Checkout's options for one order (a credit pack). ``key`` is
        the PUBLIC key id; ``order.receipt`` is our purchase id. The same
        prefill rule as a subscription: a phone only when it is verified.
        """
        keys = self._keys()
        if not _text(getattr(order, "id", None)):
            raise ProviderError(
                "not_ready", "This checkout isn't ready yet. Please try again."
            )
        return {
            "key": keys.key_id,
            "order_id": order.id,
            "amount": order.amount,
            "currency": order.currency,
            "name": CHECKOUT_NAME,
            "description": description,
            "prefill": _prefill(user, account_name),
            "notes": {"goatza_purchase_id": str(order.receipt)},
            "theme": {"color": CHECKOUT_THEME_COLOR},
        }


def _prefill(user, account_name) -> dict:
    """Name and email; the phone only when it is verified: a wrong one sends
    the payment's texts to a stranger."""
    prefill = {}
    if account_name:
        prefill["name"] = account_name
    email = _text(getattr(user, "email", None))
    if email:
        prefill["email"] = email
    phone = _text(getattr(user, "phone", None))
    if phone and getattr(user, "is_phone_verified", False):
        prefill["contact"] = phone
    return prefill
