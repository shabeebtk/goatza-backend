"""Buying a pack: checkout, confirm, the webhook, complete_purchase."""

from datetime import timedelta
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from apps.billing.models import Payment, ProviderEvent
from apps.billing.payments.base import ProviderError
from apps.credits.models import CreditLot, CreditPack, CreditPurchase
from apps.credits.services import credit_service
from apps.credits.tests.base import CreditsTestBase


class PackCheckoutTests(CreditsTestBase):

    def test_opens_an_order_and_a_purchase(self):
        response = self.pack_checkout("credits_550")
        purchase = self.purchase(response)
        checkout = response.data["data"]["checkout"]

        self.assertEqual(
            (purchase.status, purchase.pack_key, purchase.credits,
             purchase.bonus_credits, purchase.amount, purchase.currency),
            ("created", "credits_550", 500, 50, 49900, "INR"),
        )
        self.assertEqual(purchase.user, self.p1)
        self.assertEqual(purchase.started_by, self.p1)
        created = self.fake.orders_created[-1]
        self.assertEqual(created["receipt"], str(purchase.pk))
        self.assertEqual(created["amount"], 49900)
        self.assertEqual(checkout["order_id"], purchase.provider_order_id)
        self.assertEqual(checkout["amount"], 49900)
        self.assertEqual(checkout["key"], "rzp_test_publickey")
        self.assertEqual(checkout["notes"], {"goatza_purchase_id": str(purchase.pk)})
        self.assertEqual(checkout["description"], "Credits · 550 (500 + 50 bonus)")
        self.assertNotIn("subscription_id", checkout)

    def test_refusals(self):
        self.assert_code(self.pack_checkout("credits_nope"), "invalid_pack", 400)
        CreditPack.objects.filter(key="credits_100").update(is_active=False)
        self.assert_code(self.pack_checkout("credits_100"), "invalid_pack", 400)
        self.assert_code(self.pack_checkout("credits_3000"), "wrong_audience", 400)
        self.assert_code(
            self.pack_checkout("credits_550", user=self.staff, org=self.org),
            "forbidden", 403,
        )
        self.switch(credits_open=False)
        response = self.pack_checkout("credits_550")
        self.assert_code(response, "credits_closed", 403)
        self.assertFalse(CreditPurchase.objects.exists())

    def test_payments_unavailable(self):
        self.fake.configured = False
        self.assert_code(self.pack_checkout(), "payments_unavailable", 503)
        self.fake.configured = True
        self.fake.fail_next = ProviderError("timeout", "The provider is slow.")
        response = self.pack_checkout()
        self.assert_code(response, "payments_unavailable", 503)
        self.assertEqual(response.data["message"], "The provider is slow.")
        self.assertFalse(CreditPurchase.objects.exists())

    def test_a_double_tap_reuses_the_order_for_30_minutes(self):
        first = self.purchase(self.pack_checkout())
        second = self.purchase(self.pack_checkout())
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(len(self.fake.orders_created), 1)

        CreditPurchase.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(minutes=31)
        )
        third = self.purchase(self.pack_checkout())
        self.assertNotEqual(third.pk, first.pk)
        self.assertEqual(len(self.fake.orders_created), 2)

    def test_a_club_owner_buys_for_the_club(self):
        purchase = self.purchase(self.pack_checkout("credits_3000", org=self.org))
        self.assertEqual((purchase.organization, purchase.user), (self.org, None))
        self.assertEqual(purchase.started_by, self.owner)


class PackConfirmTests(CreditsTestBase):

    def setUp(self):
        super().setUp()
        self.order_purchase = self.purchase(self.pack_checkout("credits_550"))
        self.order_id = self.order_purchase.provider_order_id

    def test_the_happy_path(self):
        self.fake.pay_order(self.order_id, "pay_pack0001")
        before = timezone.now()

        response = self.confirm_pack(self.order_purchase)

        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        purchase = CreditPurchase.objects.get()
        lot = CreditLot.objects.get()
        payment = Payment.objects.get()
        self.assertEqual(purchase.status, "paid")
        self.assertEqual(purchase.payment, payment)
        self.assertEqual((lot.source, lot.credits_total, lot.purchase, lot.payment),
                         ("pack", 550, purchase, payment))
        expected = before + relativedelta(months=12)
        self.assertLess(abs((lot.expires_at - expected).total_seconds()), 60)
        self.assertEqual(payment.status, "captured")
        self.assertIsNone(payment.subscription)
        self.assertTrue(payment.receipt_number.startswith("GZ-"))
        self.assertEqual(payment.description, "Credits · 550 (500 + 50 bonus)")
        self.assertIsNone(payment.period_start)
        self.assertEqual(data["balance"], 550)
        self.assertEqual(data["lot"]["credits_total"], 550)
        self.assertEqual(data["purchase"]["status"], "paid")
        self.assertEqual(
            self.sent_subjects(), ["Payment received · ₹499 · 550 credits"]
        )
        self.assertEqual(credit_service.ledger_total(self.me), 550)

    def test_a_bad_signature(self):
        self.fake.pay_order(self.order_id, "pay_pack0001")
        body = self.pack_confirm_body(self.order_purchase)
        body["signature"] = "0" * 64
        with self.assertLogs("apps.credits.services.purchase_service", "WARNING"):
            response = self.person(self.p1, "post", "credits/checkout/confirm", body)
        self.assert_code(response, "invalid_signature", 400)
        self.assertFalse(CreditLot.objects.exists())

    def test_a_signature_over_the_browsers_order_id_is_refused(self):
        other = self.purchase(self.pack_checkout("credits_100"))
        self.fake.pay_order(other.provider_order_id, "pay_other")
        with self.assertLogs("apps.credits.services.purchase_service", "WARNING"):
            response = self.confirm_pack(
                self.order_purchase, payment_id="pay_other",
                order_id=other.provider_order_id,
            )
        self.assert_code(response, "invalid_signature", 400)
        self.assertFalse(CreditLot.objects.exists())

    def test_someone_elses_purchase_is_404(self):
        body = self.pack_confirm_body(self.order_purchase)
        response = self.person(self.p2, "post", "credits/checkout/confirm", body)
        self.assert_code(response, "not_found", 404)

    def test_a_repeat_confirm_answers_the_same(self):
        self.fake.pay_order(self.order_id, "pay_pack0001")
        first = self.confirm_pack(self.order_purchase)
        second = self.confirm_pack(self.order_purchase)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data["data"]["lot"], first.data["data"]["lot"])
        self.assertEqual(CreditLot.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(len(self.sent_subjects()), 1)

    def test_an_authorised_payment_is_captured(self):
        self.fake.pay_order(self.order_id, "pay_pack0001", status="authorized")
        response = self.confirm_pack(self.order_purchase)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.fake.captured, [("pay_pack0001", 49900, "INR")])
        self.assertEqual(CreditPurchase.objects.get().status, "paid")
        self.assertEqual(CreditLot.objects.get().credits_total, 550)

    def test_an_amount_that_isnt_the_purchases_is_left_alone(self):
        self.fake.pay_order(self.order_id, "pay_pack0001", amount=100)
        with self.assertLogs("apps.credits.services.purchase_service", "ERROR"):
            response = self.confirm_pack(self.order_purchase)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CreditPurchase.objects.get().status, "created")
        self.assertFalse(CreditLot.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertIsNone(response.data["data"]["lot"])

    def test_a_failed_payment_then_a_good_one(self):
        self.fake.pay_order(self.order_id, "pay_fail", status="failed")
        self.confirm_pack(self.order_purchase, payment_id="pay_fail")
        purchase = CreditPurchase.objects.get()
        self.assertEqual(purchase.status, "failed")
        failed = Payment.objects.get()
        self.assertEqual((failed.status, failed.receipt_number), ("failed", None))

        self.fake.pay_order(self.order_id, "pay_good")
        self.confirm_pack(self.order_purchase, payment_id="pay_good")
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, "paid")
        self.assertEqual(CreditLot.objects.get().credits_total, 550)

    def test_a_fetch_that_fails_still_answers_200(self):
        self.fake.pay_order(self.order_id, "pay_pack0001")
        self.fake.fail_next = ProviderError("timeout", "slow")
        with self.assertLogs("apps.credits.services.purchase_service", "WARNING"):
            response = self.confirm_pack(self.order_purchase)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["purchase"]["status"], "created")
        self.assertIsNone(response.data["data"]["lot"])

    def test_a_clubs_receipt_names_the_member_who_paid(self):
        purchase = self.purchase(self.pack_checkout("credits_3000", org=self.org))
        self.fake.pay_order(purchase.provider_order_id, "pay_club", amount=249900)
        response = self.confirm_pack(purchase, payment_id="pay_club", org=self.org)
        self.assertEqual(response.status_code, 200, response.data)
        payment = Payment.objects.get(provider_payment_id="pay_club")
        receipt = self.club(self.owner, "get", f"payments/{payment.pk}")
        self.assertEqual(receipt.data["data"]["buyer"]["email"], self.owner.email)
        self.assertEqual(receipt.data["data"]["description"],
                         "Credits · 3,000 (2,500 + 500 bonus)")
        self.assertEqual(credit_service.balance(self.club_account), 3000)


class PackWebhookTests(CreditsTestBase):

    def setUp(self):
        super().setUp()
        self.order_purchase = self.purchase(self.pack_checkout("credits_550"))
        self.order_id = self.order_purchase.provider_order_id

    def test_order_paid_alone_completes_the_purchase(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.order_event(
            "order.paid", self.order_id,
            payment=self.payment_entity("pay_hook", self.order_id),
        )
        response = self.webhook(event, event_id="evt_order1")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["outcome"], "applied")
        self.assertEqual(CreditPurchase.objects.get().status, "paid")
        self.assertEqual(CreditLot.objects.get().credits_total, 550)

    def test_payment_captured_alone_completes_it(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.payment_event(
            "payment.captured", self.payment_entity("pay_hook", self.order_id)
        )
        self.assertEqual(self.webhook(event, event_id="evt_cap").status_code, 200)
        self.assertEqual(CreditPurchase.objects.get().status, "paid")

    def test_an_order_event_without_a_payment_fetches_the_orders(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.order_event("order.paid", self.order_id)
        self.assertEqual(self.webhook(event, event_id="evt_np").status_code, 200)
        self.assertEqual(CreditLot.objects.count(), 1)

    def test_webhook_and_confirm_give_one_lot(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.order_event(
            "order.paid", self.order_id,
            payment=self.payment_entity("pay_hook", self.order_id),
        )
        self.webhook(event, event_id="evt_order1")
        self.webhook(event, event_id="evt_order2")  # a different delivery
        response = self.confirm_pack(self.order_purchase, payment_id="pay_hook")
        self.assertEqual(response.data["data"]["balance"], 550)
        self.assertEqual(CreditLot.objects.count(), 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(len(self.sent_subjects()), 1)

    def test_a_duplicate_delivery_is_a_no_op(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.order_event(
            "order.paid", self.order_id,
            payment=self.payment_entity("pay_hook", self.order_id),
        )
        self.webhook(event, event_id="evt_same")
        again = self.webhook(event, event_id="evt_same")
        self.assertEqual(again.data["data"], {"duplicate": True})
        self.assertEqual(CreditLot.objects.count(), 1)

    def test_an_unknown_order_is_stored_and_200(self):
        event = self.order_event("order.paid", "order_notours")
        response = self.webhook(event, event_id="evt_x")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["outcome"], "unknown_order")
        self.assertIsNotNone(ProviderEvent.objects.get().processed_at)

    def test_a_failure_while_fetching_is_retried(self):
        self.fake.pay_order(self.order_id, "pay_hook")
        event = self.payment_event(
            "payment.captured", self.payment_entity("pay_hook", self.order_id)
        )
        self.fake.fail_next = ProviderError("timeout", "slow")
        with patch("apps.billing.services.webhook_service.logger"):
            response = self.webhook(event, event_id="evt_retry")
        self.assertEqual(response.status_code, 500)
        self.assertFalse(CreditLot.objects.exists())
        response = self.webhook(event, event_id="evt_retry")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CreditLot.objects.count(), 1)
