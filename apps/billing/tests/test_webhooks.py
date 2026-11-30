"""POST /billing/webhooks/razorpay/<account>."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from apps.billing.models import Payment, ProviderEvent, Subscription
from apps.billing.tests.payments_base import PaymentsTestBase, sub_event
from utils.transactional_emails import IST


def ts(value):
    return int(value.timestamp())


class WebhookTests(PaymentsTestBase):

    def setUp(self):
        super().setUp()
        self.sub = self.make_sub(self.p1, status="created", period_end=None)
        Subscription.objects.filter(pk=self.sub.pk).update(
            current_period_start=None, current_period_end=None,
            next_charge_at=None,
        )
        self.sub_id = self.sub.provider_subscription_id
        self.start = timezone.now().replace(microsecond=0)
        self.end = self.start + timedelta(days=30)

    def remote_active(self, **fields):
        self.fake.set_state(
            self.sub_id, "active", current_start=self.start,
            current_end=self.end, charge_at=self.end, **fields,
        )

    def entity(self, status="active"):
        return {"id": self.sub_id, "status": status, "plan_id": "plan_x",
                "current_start": ts(self.start), "current_end": ts(self.end)}

    def payment(self, pay_id="pay_A", status="captured", amount=9900, **fields):
        return {"id": pay_id, "entity": "payment", "amount": amount,
                "currency": "INR", "status": status, "method": "upi",
                "vpa": "rahul@okhdfcbank",
                "created_at": ts(timezone.now()), **fields}

    # ---- trust ----

    def test_a_bad_signature_is_400_and_nothing_is_stored(self):
        payload = sub_event("subscription.activated", self.entity())
        with self.assertLogs("apps.billing.services.webhook_service", "WARNING"):
            response = self.webhook(payload, secret="wrong")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ProviderEvent.objects.exists())
        self.assertEqual(self.fake.fetched, [])

    def test_an_unknown_account_label_is_404(self):
        response = self.webhook(
            sub_event("subscription.activated", self.entity()), account="company"
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ProviderEvent.objects.exists())

    def test_an_account_without_keys_is_404(self):
        self.fake.configured = False
        response = self.webhook(sub_event("subscription.activated", self.entity()))
        self.assertEqual(response.status_code, 404)

    def test_needs_no_login_and_no_csrf(self):
        from django.test import Client

        raw = json.dumps(sub_event("subscription.activated", self.entity())).encode()
        from apps.billing.tests.payments_base import webhook_signature

        self.remote_active()
        client = Client(enforce_csrf_checks=True)
        response = client.generic(
            "POST", "/billing/webhooks/razorpay/primary", raw,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=webhook_signature(raw),
            HTTP_X_RAZORPAY_EVENT_ID="evt_csrf",
        )
        self.assertEqual(response.status_code, 200)

    # ---- once, and in any order ----

    def test_a_duplicate_event_id_is_processed_once(self):
        self.remote_active()
        payload = sub_event("subscription.activated", self.entity())
        first = self.webhook(payload, event_id="evt_1")
        second = self.webhook(payload, event_id="evt_1")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertIs(second.data["data"]["duplicate"], True)
        self.assertEqual(len(self.fake.fetched), 1)
        self.assertEqual(ProviderEvent.objects.count(), 1)
        self.assertIsNotNone(ProviderEvent.objects.get().processed_at)

    def test_charged_before_activated_ends_right_because_the_state_is_fetched(self):
        self.remote_active(paid_count=1)
        # The charged event's own entity is stale ("authenticated"); what is
        # applied is what the provider says now.
        charged = sub_event(
            "subscription.charged", self.entity(status="authenticated"),
            payment=self.payment(),
        )
        self.assertEqual(self.webhook(charged, event_id="evt_c").status_code, 200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "active")
        self.assertEqual(self.sub.current_period_end, self.end)

        activated = sub_event("subscription.activated", self.entity())
        self.assertEqual(self.webhook(activated, event_id="evt_a").status_code, 200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "active")
        self.assertEqual(Payment.objects.count(), 1)
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)

    def test_an_unknown_subscription_is_stored_and_answered_200(self):
        entity = dict(self.entity(), id="sub_made_elsewhere")
        response = self.webhook(sub_event("subscription.activated", entity))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["outcome"], "unknown_subscription")
        event = ProviderEvent.objects.get()
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(event.event_type, "subscription.activated")
        self.assertEqual(event.payload["payload"]["subscription"]["entity"]["id"],
                         "sub_made_elsewhere")

    def test_an_unhandled_event_type_is_stored(self):
        response = self.webhook({"event": "refund.created", "payload": {}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["outcome"], "ignored")
        self.assertIsNotNone(ProviderEvent.objects.get().processed_at)

    def test_an_exception_is_500_with_the_error_saved_and_a_retry_works(self):
        self.remote_active()
        payload = sub_event("subscription.activated", self.entity())
        with patch(
            "apps.billing.services.webhook_service.apply_state",
            side_effect=RuntimeError("boom"),
        ), self.assertLogs("apps.billing.services.webhook_service", "ERROR"):
            response = self.webhook(payload, event_id="evt_x")
        self.assertEqual(response.status_code, 500)
        event = ProviderEvent.objects.get()
        self.assertIsNone(event.processed_at)
        self.assertEqual(event.error, "RuntimeError: boom")

        retry = self.webhook(payload, event_id="evt_x")
        self.assertEqual(retry.status_code, 200)
        self.assertIs(retry.data["data"]["duplicate"], False)
        event.refresh_from_db()
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(event.error, "")
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "active")

    # ---- the state rules ----

    def test_a_terminal_state_never_goes_back_to_active(self):
        for terminal in ("cancelled", "completed", "expired"):
            with self.subTest(terminal=terminal):
                Subscription.objects.filter(pk=self.sub.pk).update(status=terminal)
                self.remote_active()
                self.webhook(
                    sub_event("subscription.activated", self.entity()),
                    event_id=f"evt_{terminal}",
                )
                self.sub.refresh_from_db()
                self.assertEqual(self.sub.status, terminal)

    def test_halted_to_active_works(self):
        Subscription.objects.filter(pk=self.sub.pk).update(status="halted")
        self.remote_active()
        self.webhook(sub_event("subscription.activated", self.entity()))
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "active")
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)

    def test_pending_emails_once_and_halted_emails_pro_ended(self):
        self.remote_active()
        self.webhook(sub_event("subscription.activated", self.entity()), event_id="e1")
        self.fake.set_state(self.sub_id, "pending")
        self.webhook(sub_event("subscription.pending", self.entity("pending")), event_id="e2")
        self.webhook(sub_event("subscription.pending", self.entity("pending")), event_id="e3")
        self.assertEqual(self.sent_subjects(), ["We couldn't renew Player Pro"])
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)  # Pro stays on while retried

        self.fake.set_state(self.sub_id, "halted")
        self.webhook(sub_event("subscription.halted", self.entity("halted")), event_id="e4")
        self.assertEqual(self.sent_subjects()[-1], "Player Pro has ended")
        self.assertEqual(len(self.sent_subjects()), 2)
        self.p1.refresh_from_db()
        self.assertFalse(self.p1.is_pro)

    def test_cancelled_from_the_upi_app_while_paid_emails_once(self):
        self.remote_active()
        self.webhook(sub_event("subscription.activated", self.entity()), event_id="e1")
        self.fake.set_state(self.sub_id, "cancelled", charge_at=None)
        self.webhook(sub_event("subscription.cancelled", self.entity("cancelled")), event_id="e2")
        self.webhook(sub_event("subscription.cancelled", self.entity("cancelled")), event_id="e3")
        self.assertEqual(self.sent_subjects(), ["Player Pro is cancelled"])
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, "cancelled")
        self.assertTrue(self.sub.gives_access())
        self.assertEqual(self.sub.ended_at, self.end)

    # ---- payments ----

    def test_charged_makes_sequential_receipts_and_emails_each_once(self):
        self.remote_active()
        year = timezone.now().astimezone(IST).year
        self.webhook(sub_event("subscription.charged", self.entity(),
                               payment=self.payment("pay_A")), event_id="c1")
        self.webhook(sub_event("subscription.charged", self.entity(),
                               payment=self.payment("pay_B")), event_id="c2")
        # The same payment again, in a different delivery.
        self.webhook(sub_event("subscription.charged", self.entity(),
                               payment=self.payment("pay_A")), event_id="c3")

        receipts = list(
            Payment.objects.order_by("receipt_number")
            .values_list("provider_payment_id", "receipt_number")
        )
        self.assertEqual(receipts, [
            ("pay_A", f"GZ-{year}-000001"), ("pay_B", f"GZ-{year}-000002"),
        ])
        first = Payment.objects.get(provider_payment_id="pay_A")
        self.assertEqual(first.status, "captured")
        self.assertEqual(first.subscription, self.sub)
        self.assertEqual(first.user, self.p1)
        self.assertEqual(first.description, "Player Pro · Monthly")
        self.assertEqual(first.method_detail, "UPI · ra•••@okhdfcbank")
        self.assertEqual((first.period_start, first.period_end), (self.start, self.end))
        self.assertIsNotNone(first.paid_at)
        self.assertEqual(
            self.sent_subjects(),
            ["Payment received · ₹99 · Player Pro (Monthly)"] * 2,
        )
        self.assertEqual(self.sent_to("Payment received"), [[self.p1.email]] * 2)

    def test_an_authorisation_charge_is_not_a_receipt(self):
        self.remote_active()
        self.webhook(sub_event("subscription.authenticated", self.entity(),
                               payment=self.payment("pay_auth", amount=500)))
        self.assertFalse(Payment.objects.exists())

    def test_payment_failed_stores_a_failed_payment_without_a_receipt(self):
        payload = {"event": "payment.failed", "payload": {"payment": {
            "entity": self.payment("pay_F", status="failed",
                                   subscription_id=self.sub_id),
        }}}
        response = self.webhook(payload)
        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get()
        self.assertEqual(payment.status, "failed")
        self.assertIsNone(payment.receipt_number)
        self.assertEqual(self.sent_subjects(), [])

    def test_a_failed_payment_that_is_later_captured_gets_its_receipt(self):
        self.remote_active()
        failed = {"event": "payment.failed", "payload": {"payment": {
            "entity": self.payment("pay_F", status="failed",
                                   subscription_id=self.sub_id),
        }}}
        self.webhook(failed, event_id="f1")
        self.webhook(sub_event("subscription.charged", self.entity(),
                               payment=self.payment("pay_F")), event_id="f2")
        payment = Payment.objects.get()
        self.assertEqual(payment.status, "captured")
        self.assertIsNotNone(payment.receipt_number)
