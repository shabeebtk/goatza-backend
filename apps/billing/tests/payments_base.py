"""
Fixtures for the payment tests. NOTHING HERE TOUCHES THE NETWORK.

``FakeProvider`` is an in-memory payment provider installed with
``registry.provider_override``. Its signatures, webhook parsing and checkout
options are the REAL Razorpay code (a ``RazorpayProvider`` with test secrets),
so every HMAC in these tests is a real one; only the HTTP calls are faked.
"""

import hashlib
import hmac
import json
from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from apps.billing.models import PlanPrice, Subscription
from apps.billing.payments.base import (
    PaymentProvider,
    ProviderError,
    ProviderOrder,
    ProviderPayment,
    ProviderSubscription,
)
from apps.billing.payments.razorpay import RazorpayProvider
from apps.billing.payments.registry import provider_override
from apps.billing.tests.base import BillingTestBase
from core.settings import RazorpayCredentials

KEY_ID = "rzp_test_publickey"
KEY_SECRET = "test_key_secret"
WEBHOOK_SECRET = "test_webhook_secret"


def credentials(label="primary"):
    return RazorpayCredentials(
        label=label, key_id=KEY_ID, key_secret=KEY_SECRET,
        webhook_secret=WEBHOOK_SECRET,
    )


def checkout_signature(payment_id, provider_subscription_id, secret=KEY_SECRET):
    return hmac.new(
        secret.encode(),
        f"{payment_id}|{provider_subscription_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def order_signature(provider_order_id, payment_id, secret=KEY_SECRET):
    """Razorpay's order checkout signature: "<order_id>|<payment_id>"."""
    return hmac.new(
        secret.encode(),
        f"{provider_order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def webhook_signature(raw_body, secret=WEBHOOK_SECRET):
    return hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def remote_subscription(sub_id, status="active", **fields):
    defaults = dict(
        id=sub_id, status=status, plan_id="plan_x", current_start=None,
        current_end=None, charge_at=None, start_at=None, ended_at=None,
        paid_count=0, remaining_count=None, short_url="", raw={},
    )
    defaults.update(fields)
    return ProviderSubscription(**defaults)


def remote_payment(pay_id, subscription_id, amount, status="captured", **fields):
    defaults = dict(
        id=pay_id, subscription_id=subscription_id, amount=amount,
        currency="INR", status=status, method="upi",
        method_detail="UPI · ra•••@okhdfcbank", created_at=timezone.now(),
        raw={},
    )
    defaults.update(fields)
    return ProviderPayment(**defaults)


class FakeProvider(PaymentProvider):
    """In-memory Razorpay. ``remote`` is the provider's view of each subscription."""

    name = "razorpay"

    def __init__(self, account="primary", configured=True):
        super().__init__(account)
        self.configured = configured
        self.real = RazorpayProvider(account, credentials=credentials(account))
        self.remote = {}
        self.plans_created = []
        self.created = []
        self.cancelled = []
        self.fetched = []
        self.fail_next = None
        self._n = 0
        # Orders (credit packs): the provider's view of each order, the
        # payments made against it, and every payment by id.
        self.orders = {}
        self.order_payments = {}
        self.payments = {}
        self.orders_created = []
        self.captured = []

    def _next(self, prefix):
        self._n += 1
        return f"{prefix}_fake{self._n:04d}"

    def _maybe_fail(self):
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error

    def is_configured(self):
        return self.configured

    def create_plan(self, price):
        self._maybe_fail()
        plan_id = self._next("plan")
        self.plans_created.append((price.pk, price.amount, plan_id))
        return plan_id

    def create_subscription(self, *, provider_plan_id, interval, start_at=None,
                            notes):
        self._maybe_fail()
        sub = remote_subscription(
            self._next("sub"), status="created", plan_id=provider_plan_id,
            start_at=start_at, raw={"notes": notes},
        )
        self.remote[sub.id] = sub
        self.created.append({
            "id": sub.id, "plan_id": provider_plan_id, "interval": interval,
            "start_at": start_at, "notes": notes,
        })
        return sub

    def fetch_subscription(self, id):
        self._maybe_fail()
        self.fetched.append(id)
        return self.remote[id]

    def cancel_subscription(self, id, *, at_period_end=True):
        self._maybe_fail()
        self.cancelled.append((id, at_period_end))
        if not at_period_end:
            self.remote[id] = replace(
                self.remote[id], status="cancelled", ended_at=timezone.now(),
                charge_at=None,
            )
        return self.remote[id]

    def fetch_payment(self, id):
        self._maybe_fail()
        if id not in self.payments:
            raise ProviderError("not_found", "No such payment.")
        return self.payments[id]

    def capture_payment(self, id, *, amount, currency):
        self._maybe_fail()
        self.captured.append((id, amount, currency))
        payment = replace(self.payments[id], status="captured")
        self._store_payment(payment)
        return payment

    def create_order(self, *, amount, currency, receipt, notes):
        self._maybe_fail()
        order = ProviderOrder(
            id=self._next("order"), amount=amount, currency=currency,
            status="created", receipt=receipt, created_at=timezone.now(),
            raw={"notes": notes},
        )
        self.orders[order.id] = order
        self.orders_created.append({
            "id": order.id, "amount": amount, "currency": currency,
            "receipt": receipt, "notes": notes,
        })
        return order

    def fetch_order(self, id):
        self._maybe_fail()
        return self.orders[id]

    def fetch_order_payments(self, id):
        self._maybe_fail()
        return list(self.order_payments.get(id, []))

    def verify_order_payment(self, **kwargs):
        return self.configured and self.real.verify_order_payment(**kwargs)

    def order_checkout_options(self, order, **kwargs):
        return self.real.order_checkout_options(order, **kwargs)

    def verify_checkout(self, **kwargs):
        return self.configured and self.real.verify_checkout(**kwargs)

    def verify_webhook(self, raw_body, headers):
        return self.configured and self.real.verify_webhook(raw_body, headers)

    def parse_webhook(self, raw_body, headers):
        return self.real.parse_webhook(raw_body, headers)

    def checkout_options(self, subscription, **kwargs):
        return self.real.checkout_options(subscription, **kwargs)

    # ---- moving the provider's state, as Razorpay would ----

    def set_state(self, sub_id, status, **fields):
        self.remote[sub_id] = replace(self.remote[sub_id], status=status, **fields)

    def _store_payment(self, payment):
        self.payments[payment.id] = payment
        if payment.order_id:
            others = [
                p for p in self.order_payments.get(payment.order_id, [])
                if p.id != payment.id
            ]
            self.order_payments[payment.order_id] = others + [payment]

    def pay_order(self, order_id, pay_id="pay_order0001", status="captured",
                  **fields):
        """A payment against one order, as Razorpay would record it. A
        captured one marks the order paid."""
        order = self.orders[order_id]
        payment = remote_payment(
            pay_id, None, fields.pop("amount", order.amount), status=status,
            order_id=order_id, **fields,
        )
        self._store_payment(payment)
        if status == "captured":
            self.orders[order_id] = replace(order, status="paid")
        elif order.status == "created":
            self.orders[order_id] = replace(order, status="attempted")
        return payment


class PaymentsTestBase(BillingTestBase):
    """The academy + players of BillingTestBase, plans live, checkout open,
    and a FakeProvider behind every provider lookup."""

    def setUp(self):
        super().setUp()
        self.switch(
            plans_live=True, pricing_visible=True, subscriptions_open=True
        )
        self.fake = FakeProvider()
        override = provider_override(self.fake)
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)
        self.now = timezone.now()

    # ---- rows ----

    def price(self, plan_key="player_pro", interval="month"):
        return PlanPrice.objects.get(
            plan__key=plan_key, interval=interval, currency="INR",
            is_active=True,
        )

    def make_sub(self, owner=None, plan_key=None, interval="month",
                 status="active", period_end=None, starts_at=None,
                 period_start=None, register=True, **fields):
        """A Subscription row, and the same state at the fake provider."""
        from apps.organization.models import Organization

        owner = owner or self.p1
        is_org = isinstance(owner, Organization)
        plan_key = plan_key or ("club_pro" if is_org else "player_pro")
        price = self.price(plan_key, interval)
        period_end = (
            period_end if period_end is not None
            else self.now + timedelta(days=30)
        )
        period_start = period_start or (period_end - timedelta(days=30))
        if starts_at is not None and starts_at > self.now:
            # Not started: the provider has no period for it yet.
            period_start = period_end = None
        provider_id = fields.pop("provider_subscription_id", None) or (
            f"sub_row{Subscription.objects.count() + 1:04d}"
        )
        with self.captureOnCommitCallbacks(execute=True):
            row = Subscription.objects.create(
                user=None if is_org else owner,
                organization=owner if is_org else None,
                plan=price.plan, price=price, interval=interval,
                amount=price.amount, currency="INR", provider="razorpay",
                account="primary", provider_plan_id="plan_x",
                provider_subscription_id=provider_id, status=status,
                current_period_start=period_start,
                current_period_end=period_end,
                next_charge_at=period_end if status == "active" else None,
                starts_at=starts_at, last_synced_at=self.now, **fields,
            )
        if register:
            self.fake.remote[provider_id] = remote_subscription(
                provider_id, status=status, current_start=period_start,
                current_end=period_end,
                charge_at=period_end if status == "active" else None,
                start_at=starts_at,
            )
        return row

    # ---- requests ----

    def person(self, user, method, path, data=None):
        self.client.force_authenticate(user=user)
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(
                f"/billing/{path}", data if data is not None else {},
                format="json",
            )

    def club(self, user, method, path, data=None, org=None):
        headers = self._org_headers(user, org)
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(
                f"/billing/{path}", data if data is not None else {},
                format="json", **headers,
            )

    def confirm_body(self, subscription_id, provider_subscription_id=None,
                     payment_id="pay_test0001"):
        row = Subscription.objects.get(pk=subscription_id)
        signed = provider_subscription_id or row.provider_subscription_id
        return {
            "subscription_id": str(subscription_id),
            "payment_id": payment_id,
            "signature": checkout_signature(payment_id, signed),
        }

    def webhook(self, payload, *, event_id="evt_test0001", account="primary",
                secret=WEBHOOK_SECRET, raw=None):
        raw_body = raw if raw is not None else json.dumps(payload).encode()
        headers = {"HTTP_X_RAZORPAY_SIGNATURE": webhook_signature(raw_body, secret)}
        if event_id:
            headers["HTTP_X_RAZORPAY_EVENT_ID"] = event_id
        self.client.force_authenticate(user=None)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.generic(
                "POST", f"/billing/webhooks/razorpay/{account}", raw_body,
                content_type="application/json", **headers,
            )

    # ---- emails ----

    def sent_subjects(self):
        return [
            call.kwargs.get("subject") for call in self.emails.call_args_list
        ]

    def sent_to(self, subject_start):
        return [
            call.kwargs.get("to_email") for call in self.emails.call_args_list
            if str(call.kwargs.get("subject", "")).startswith(subject_start)
        ]

    def assert_code(self, response, code, status):
        self.assertEqual(response.status_code, status, response.data)
        self.assertFalse(response.data["success"])
        self.assertEqual(response.data["data"]["code"], code, response.data)


def sub_event(event, entity, payment=None):
    payload = {"subscription": {"entity": entity}}
    if payment is not None:
        payload["payment"] = {"entity": payment}
    return {"entity": "event", "event": event, "payload": payload,
            "created_at": int(timezone.now().timestamp())}
