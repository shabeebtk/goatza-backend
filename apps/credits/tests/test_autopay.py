"""Autopay credits: each paid month of a credits plan adds one lot."""

from datetime import timedelta

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.billing.tests.payments_base import sub_event
from apps.credits.models import CreditLot, CreditTransaction
from apps.credits.tests.base import CreditsTestBase, ts


class AutopayTests(CreditsTestBase):

    def setUp(self):
        super().setUp()
        self.sub = self.make_sub(self.p1, plan_key="credits_person_300")
        self.sub_id = self.sub.provider_subscription_id
        self.end = self.sub.current_period_end

    def entity(self):
        return {"id": self.sub_id, "status": "active", "plan_id": "plan_x",
                "current_end": ts(self.end)}

    def charged(self, pay_id="pay_auto1", amount=24900, status="captured"):
        return sub_event("subscription.charged", self.entity(), payment={
            "id": pay_id, "entity": "payment", "amount": amount,
            "currency": "INR", "status": status, "method": "upi",
            "vpa": "rahul@okhdfcbank", "created_at": ts(timezone.now()),
        })

    def test_a_paid_month_adds_one_lot(self):
        before = timezone.now()
        response = self.webhook(self.charged(), event_id="evt_auto1")
        self.assertEqual(response.status_code, 200, response.data)

        lot = CreditLot.objects.get()
        payment = Payment.objects.get()
        self.assertEqual(
            (lot.source, lot.credits_total, lot.payment, lot.subscription, lot.user),
            ("autopay", 300, payment, self.sub, self.p1),
        )
        expected = before + relativedelta(months=12)
        self.assertLess(abs((lot.expires_at - expected).total_seconds()), 60)
        txn = CreditTransaction.objects.get()
        self.assertEqual(txn.reason, "Autopay · 300 credits")
        self.assertEqual(payment.description, "Credits 300 / month · Monthly")
        self.assertIn(
            "Payment received · ₹249 · Credits 300 / month (Monthly)",
            self.sent_subjects(),
        )

    def test_a_redelivered_or_repeated_payment_adds_nothing(self):
        self.webhook(self.charged(), event_id="evt_auto1")
        self.webhook(self.charged(), event_id="evt_auto1")  # redelivered
        self.webhook(self.charged(), event_id="evt_auto2")  # same payment again
        self.assertEqual(CreditLot.objects.count(), 1)
        self.webhook(self.charged("pay_auto2"), event_id="evt_auto3")  # next month
        self.assertEqual(
            sorted(CreditLot.objects.values_list("credits_total", flat=True)),
            [300, 300],
        )

    def test_the_authorisation_charge_adds_nothing(self):
        self.webhook(self.charged("pay_auth", amount=500), event_id="evt_small")
        self.assertFalse(CreditLot.objects.exists())
        self.assertFalse(Payment.objects.exists())

    def test_a_failed_charge_adds_nothing(self):
        self.webhook(self.charged("pay_f", status="failed"), event_id="evt_f")
        self.assertFalse(CreditLot.objects.exists())

    def test_a_membership_payment_adds_no_credits(self):
        Subscription.objects.filter(pk=self.sub.pk).delete()
        pro = self.make_sub(self.p1, plan_key="player_pro")
        event = sub_event(
            "subscription.charged",
            {"id": pro.provider_subscription_id, "status": "active",
             "plan_id": "plan_x"},
            payment={"id": "pay_pro", "entity": "payment", "amount": 9900,
                     "currency": "INR", "status": "captured", "method": "upi",
                     "created_at": ts(timezone.now())},
        )
        self.assertEqual(self.webhook(event, event_id="evt_pro").status_code, 200)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertFalse(CreditLot.objects.exists())

    def test_credits_arrive_even_after_credits_close(self):
        self.switch(credits_open=False)
        self.webhook(self.charged(), event_id="evt_closed")
        self.assertEqual(CreditLot.objects.get().credits_total, 300)

    def test_a_club_autopay_lot_goes_to_the_club(self):
        Subscription.objects.filter(pk=self.sub.pk).delete()
        club_sub = self.make_sub(self.org, plan_key="credits_club_1500",
                                 started_by=self.owner)
        event = sub_event(
            "subscription.charged",
            {"id": club_sub.provider_subscription_id, "status": "active",
             "plan_id": "plan_x",
             "current_end": ts(timezone.now() + timedelta(days=30))},
            payment={"id": "pay_club", "entity": "payment", "amount": 99900,
                     "currency": "INR", "status": "captured", "method": "upi",
                     "created_at": ts(timezone.now())},
        )
        self.webhook(event, event_id="evt_club")
        lot = CreditLot.objects.get()
        self.assertEqual((lot.organization, lot.credits_total), (self.org, 1500))
