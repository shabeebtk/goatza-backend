"""The Razorpay provider on its own (HTTP mocked), and ensure_plan."""

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase

from apps.billing.models import PlanPrice, ProviderPlan
from apps.billing.payments.base import ProviderError
from apps.billing.payments.razorpay import RazorpayProvider, method_detail
from apps.billing.payments.registry import provider_for, provider_for_new
from apps.billing.tests.payments_base import (
    KEY_ID,
    KEY_SECRET,
    WEBHOOK_SECRET,
    PaymentsTestBase,
    checkout_signature,
    credentials,
    webhook_signature,
)

REQUEST = "apps.billing.payments.razorpay.requests.request"


def provider(configured=True):
    return RazorpayProvider(
        "primary", credentials=credentials() if configured else None
    )


def unconfigured():
    p = RazorpayProvider("primary", credentials=credentials())
    p._credentials = None
    return p


def response(status=200, body=None, request_id="req_123", text=None):
    mocked = MagicMock()
    mocked.status_code = status
    mocked.headers = {"X-Razorpay-Request-Id": request_id}
    if text is not None:
        mocked.json.side_effect = ValueError("not json")
    else:
        mocked.json.return_value = body if body is not None else {}
    return mocked


SUB_ENTITY = {
    "id": "sub_ABC123", "entity": "subscription", "plan_id": "plan_P1",
    "status": "active", "current_start": 1767225600, "current_end": 1769904000,
    "charge_at": 1769904000, "start_at": 1767225600, "ended_at": None,
    "paid_count": 1, "remaining_count": "119", "short_url": "https://rzp.io/x",
}


class SignatureTests(SimpleTestCase):

    def test_checkout_signature_valid(self):
        p = provider()
        self.assertTrue(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="pay_1",
            signature=checkout_signature("pay_1", "sub_ours"),
        ))

    def test_checkout_signature_invalid(self):
        p = provider()
        self.assertFalse(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="pay_1",
            signature="0" * 64,
        ))
        self.assertFalse(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="pay_1",
            signature=checkout_signature("pay_1", "sub_ours", secret="other"),
        ))
        self.assertFalse(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="", signature="x",
        ))

    def test_a_signature_built_with_another_subscription_id_is_invalid(self):
        # What a browser would send if it swapped in a subscription it chose.
        p = provider()
        self.assertFalse(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="pay_1",
            signature=checkout_signature("pay_1", "sub_theirs"),
        ))

    def test_unconfigured_verifies_nothing(self):
        p = unconfigured()
        self.assertFalse(p.verify_checkout(
            provider_subscription_id="sub_ours", payment_id="pay_1",
            signature=checkout_signature("pay_1", "sub_ours"),
        ))

    def test_webhook_signature_over_the_raw_bytes(self):
        p = provider()
        raw = b'{"event":"subscription.charged",  "payload":{}}'
        headers = {"X-Razorpay-Signature": webhook_signature(raw)}
        self.assertTrue(p.verify_webhook(raw, headers))

    def test_a_reserialised_body_fails(self):
        p = provider()
        raw = b'{"event":"subscription.charged",  "payload":{}}'
        signature = webhook_signature(raw)
        reserialised = json.dumps(json.loads(raw)).encode()
        self.assertNotEqual(raw, reserialised)
        self.assertFalse(
            p.verify_webhook(reserialised, {"X-Razorpay-Signature": signature})
        )

    def test_webhook_signature_needs_the_right_secret_and_a_header(self):
        p = provider()
        raw = b'{"event":"x"}'
        self.assertFalse(p.verify_webhook(
            raw, {"X-Razorpay-Signature": webhook_signature(raw, "nope")}
        ))
        self.assertFalse(p.verify_webhook(raw, {}))
        self.assertFalse(p.verify_webhook(raw.decode(), {
            "X-Razorpay-Signature": webhook_signature(raw)
        }))

    def test_headers_from_meta_work_too(self):
        p = provider()
        raw = b'{"event":"x"}'
        self.assertTrue(p.verify_webhook(
            raw, {"HTTP_X_RAZORPAY_SIGNATURE": webhook_signature(raw)}
        ))


class ParseWebhookTests(SimpleTestCase):

    def body(self, payment=None):
        payload = {"subscription": {"entity": SUB_ENTITY}}
        if payment:
            payload["payment"] = {"entity": payment}
        return json.dumps({
            "event": "subscription.charged", "payload": payload,
            "created_at": 1767225700,
        }).encode()

    def test_with_the_event_id_header(self):
        event = provider().parse_webhook(
            self.body(), {"X-Razorpay-Event-Id": "evt_123"}
        )
        self.assertEqual(event.event_id, "evt_123")
        self.assertEqual(event.type, "subscription.charged")
        sub = event.subscription
        self.assertEqual(sub.id, "sub_ABC123")
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.remaining_count, 119)
        self.assertEqual(
            sub.current_start,
            datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
        )
        self.assertEqual(sub.current_start.utcoffset(), timedelta(0))
        self.assertIsNone(sub.ended_at)
        self.assertIsNone(event.payment)

    def test_without_it_the_id_is_the_body_hash(self):
        raw = self.body()
        event = provider().parse_webhook(raw, {})
        self.assertEqual(event.event_id, hashlib.sha256(raw).hexdigest())

    def test_the_payment_is_read_and_tied_to_the_subscription(self):
        event = provider().parse_webhook(self.body(payment={
            "id": "pay_1", "amount": 9900, "currency": "INR",
            "status": "captured", "method": "card",
            "card": {"network": "Visa", "last4": "4242"},
            "created_at": 1767225650,
        }), {})
        self.assertEqual(event.payment.id, "pay_1")
        self.assertEqual(event.payment.subscription_id, "sub_ABC123")
        self.assertEqual(event.payment.method_detail, "Visa •••• 4242")

    def test_junk_is_a_provider_error(self):
        for raw in (b"not json", b"[]", b'{"payload": {}}'):
            with self.assertRaises(ProviderError):
                provider().parse_webhook(raw, {})


class MethodDetailTests(SimpleTestCase):

    def test_masking(self):
        cases = [
            ({"method": "upi", "vpa": "rahul@okhdfcbank"}, "UPI · ra•••@okhdfcbank"),
            ({"method": "upi", "upi": {"vpa": "x@ybl"}}, "UPI · x•••@ybl"),
            ({"method": "upi"}, "UPI"),
            ({"method": "card", "card": {"network": "Visa", "last4": "4242"}},
             "Visa •••• 4242"),
            ({"method": "card", "card": {"network": "Unknown", "last4": "1111"}},
             "Card •••• 1111"),
            ({"method": "netbanking", "bank": "HDFC"}, "HDFC Bank netbanking"),
            ({"method": "emandate", "bank": "ICIC"}, "ICICI Bank eMandate"),
            ({"method": "emandate", "bank": "KVBL"}, "KVBL eMandate"),
            ({"method": "wallet"}, "Wallet"),
            ({"method": "pay_later"}, "Pay Later"),
        ]
        for entity, expected in cases:
            with self.subTest(entity=entity):
                self.assertEqual(method_detail(entity), expected)

    def test_a_full_vpa_never_survives(self):
        self.assertNotIn("rahul", method_detail(
            {"method": "upi", "vpa": "rahul@okhdfcbank"}
        ))


class RequestTests(SimpleTestCase):

    def test_subscriptions_are_made_for_120_months_or_10_years(self):
        p = provider()
        for interval, count in (("month", 120), ("year", 10)):
            with self.subTest(interval=interval), patch(
                REQUEST, return_value=response(body=dict(SUB_ENTITY, status="created"))
            ) as mocked:
                start = datetime(2027, 1, 1, tzinfo=dt_timezone.utc)
                sub = p.create_subscription(
                    provider_plan_id="plan_P1", interval=interval,
                    start_at=start, notes={"goatza_subscription_id": "x"},
                )
                body = mocked.call_args.kwargs["json"]
                self.assertEqual(body["total_count"], count)
                self.assertEqual(body["quantity"], 1)
                self.assertIs(body["customer_notify"], True)
                self.assertEqual(body["start_at"], int(start.timestamp()))
                self.assertEqual(body["notes"], {"goatza_subscription_id": "x"})
                self.assertEqual(mocked.call_args.args[0], "POST")
                self.assertTrue(mocked.call_args.args[1].endswith("/subscriptions"))
                self.assertEqual(mocked.call_args.kwargs["auth"], (KEY_ID, KEY_SECRET))
                self.assertEqual(mocked.call_args.kwargs["timeout"], 10)
                self.assertEqual(sub.status, "created")

    def test_a_plan(self):
        price = SimpleNamespace(
            pk="p1", interval="year", amount=79900, currency="INR",
            plan=SimpleNamespace(name="Player Pro"),
        )
        with patch(REQUEST, return_value=response(body={"id": "plan_9"})) as mocked:
            self.assertEqual(provider().create_plan(price), "plan_9")
        body = mocked.call_args.kwargs["json"]
        self.assertEqual(body["period"], "yearly")
        self.assertEqual(body["interval"], 1)
        self.assertEqual(body["item"], {
            "name": "Player Pro (Yearly)", "amount": 79900, "currency": "INR",
        })
        self.assertEqual(body["notes"], {"goatza_price_id": "p1"})

    def test_cancel_at_cycle_end(self):
        for at_end, flag in ((True, 1), (False, 0)):
            with patch(REQUEST, return_value=response(body=SUB_ENTITY)) as mocked:
                provider().cancel_subscription("sub_ABC123", at_period_end=at_end)
            self.assertEqual(
                mocked.call_args.kwargs["json"], {"cancel_at_cycle_end": flag}
            )
            self.assertTrue(
                mocked.call_args.args[1].endswith("/subscriptions/sub_ABC123/cancel")
            )

    def test_an_id_that_is_not_an_id_never_reaches_a_path(self):
        with patch(REQUEST) as mocked:
            with self.assertRaises(ProviderError):
                provider().fetch_subscription("../payments")
        mocked.assert_not_called()

    def test_errors_carry_razorpay_s_description_and_status(self):
        body = {"error": {"code": "BAD_REQUEST_ERROR",
                          "description": "The amount is too low."}}
        with patch(REQUEST, return_value=response(400, body)):
            with self.assertRaises(ProviderError) as caught:
                provider().fetch_subscription("sub_1")
        self.assertEqual(caught.exception.code, "BAD_REQUEST_ERROR")
        self.assertEqual(caught.exception.message, "The amount is too low.")
        self.assertEqual(caught.exception.status, 400)

    def test_a_server_error_without_json(self):
        with patch(REQUEST, return_value=response(502, text="<html>")):
            with self.assertRaises(ProviderError) as caught:
                provider().fetch_subscription("sub_1")
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertEqual(caught.exception.status, 502)

    def test_timeouts_and_transport_errors(self):
        for exc, code in ((requests.Timeout(), "timeout"),
                          (requests.ConnectionError("https://x"), "unavailable")):
            with patch(REQUEST, side_effect=exc):
                with self.assertRaises(ProviderError) as caught:
                    provider().fetch_payment("pay_1")
            self.assertEqual(caught.exception.code, code)
            self.assertIsNone(caught.exception.status)

    def test_unconfigured_makes_no_call(self):
        with patch(REQUEST) as mocked:
            with self.assertRaises(ProviderError) as caught:
                unconfigured().fetch_subscription("sub_1")
        self.assertEqual(caught.exception.code, "not_configured")
        mocked.assert_not_called()

    def test_logs_never_carry_a_secret(self):
        body = {"error": {"code": "BAD_REQUEST_ERROR", "description": "No."}}
        with self.assertLogs("apps.billing.payments.razorpay", logging.INFO) as logs, \
                patch(REQUEST, return_value=response(400, body)):
            with self.assertRaises(ProviderError):
                provider().fetch_subscription("sub_1")
        text = "\n".join(logs.output)
        self.assertIn("req_123", text)
        self.assertIn("status=400", text)
        for secret in (KEY_SECRET, WEBHOOK_SECRET):
            self.assertNotIn(secret, text)


class CheckoutOptionsTests(SimpleTestCase):

    def test_public_values_only(self):
        sub = SimpleNamespace(pk="our-id", provider_subscription_id="sub_1")
        user = SimpleNamespace(
            email="a@example.com", phone="+919800000000", is_phone_verified=False,
        )
        options = provider().checkout_options(
            sub, user=user, account_name="Asha", description="Player Pro · Monthly",
        )
        self.assertEqual(options, {
            "key": KEY_ID,
            "subscription_id": "sub_1",
            "name": "Goatza",
            "description": "Player Pro · Monthly",
            "prefill": {"name": "Asha", "email": "a@example.com"},
            "notes": {"goatza_subscription_id": "our-id"},
            "theme": {"color": "#00b562"},
        })
        self.assertNotIn(KEY_SECRET, json.dumps(options))

        user.is_phone_verified = True
        options = provider().checkout_options(
            sub, user=user, account_name="Asha", description="x",
        )
        self.assertEqual(options["prefill"]["contact"], "+919800000000")


class EnsurePlanTests(PaymentsTestBase):

    def test_one_provider_plan_per_price_and_amount(self):
        price = self.price("club_pro", "month")
        first = self.fake.ensure_plan(price)
        second = self.fake.ensure_plan(price)
        self.assertEqual(first, second)
        self.assertEqual(len(self.fake.plans_created), 1)
        row = ProviderPlan.objects.get()
        self.assertEqual(
            (row.provider, row.account, row.amount, row.interval, row.currency),
            ("razorpay", "primary", 99900, "month", "INR"),
        )

    def test_an_edited_amount_makes_a_new_one_and_old_subscriptions_keep_theirs(self):
        price = self.price("player_pro", "month")
        old_plan_id = self.fake.ensure_plan(price)
        sub = self.make_sub(self.p1)
        sub.provider_plan_id = old_plan_id
        sub.save()

        PlanPrice.objects.filter(pk=price.pk).update(amount=14900)
        price.refresh_from_db()
        new_plan_id = self.fake.ensure_plan(price)

        self.assertNotEqual(old_plan_id, new_plan_id)
        self.assertEqual(ProviderPlan.objects.filter(price=price).count(), 2)
        sub.refresh_from_db()
        self.assertEqual(sub.provider_plan_id, old_plan_id)
        self.assertEqual(sub.amount, 9900)

    def test_another_account_gets_its_own(self):
        from apps.billing.tests.payments_base import FakeProvider

        price = self.price("club_pro", "year")
        self.fake.ensure_plan(price)
        FakeProvider(account="company").ensure_plan(price)
        self.assertEqual(
            set(ProviderPlan.objects.values_list("account", flat=True)),
            {"primary", "company"},
        )

    def test_an_interval_edited_in_place_is_refused(self):
        price = self.price("club_pro", "month")
        self.fake.ensure_plan(price)
        price.interval = "year"
        with self.assertRaises(ProviderError) as caught:
            self.fake.ensure_plan(price)
        self.assertEqual(caught.exception.code, "price_changed")


class RegistryTests(PaymentsTestBase):

    def test_override_and_the_stored_account(self):
        sub = self.make_sub(self.p1)
        self.assertIs(provider_for(sub), self.fake)
        self.assertIs(provider_for_new(None), self.fake)

    def test_without_override_the_row_s_own_account(self):
        from apps.billing.payments import registry

        sub = self.make_sub(self.p1)
        sub.account = "company"
        with patch.object(registry, "_override", None):
            real = registry.provider_for(sub)
            self.assertIsInstance(real, RazorpayProvider)
            self.assertEqual(real.account, "company")
            with self.settings(RAZORPAY_ACCOUNT="primary"):
                self.assertEqual(registry.provider_for_new(None).account, "primary")
