"""GET /billing/subscription, /billing/payments and one receipt."""

from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.billing.tests.payments_base import PaymentsTestBase


class PaymentRowsMixin:

    def pay(self, owner, sub=None, n=1, status="captured", **fields):
        from apps.organization.models import Organization

        is_org = isinstance(owner, Organization)
        payment = Payment.objects.create(
            user=None if is_org else owner,
            organization=owner if is_org else None,
            subscription=sub,
            provider="razorpay", account="primary",
            provider_payment_id=f"pay_{owner.pk.hex[:8]}_{n:03d}",
            amount=fields.pop("amount", 9900), currency="INR", status=status,
            method="upi", method_detail=fields.pop("method_detail", "UPI · ra•••@okhdfcbank"),
            description="Player Pro · Monthly",
            receipt_number=(f"GZ-2026-{n:06d}" if status == "captured" else None),
            paid_at=timezone.now() if status == "captured" else None,
            **fields,
        )
        return payment


class SummaryTests(PaymentRowsMixin, PaymentsTestBase):

    def test_free(self):
        response = self.person(self.p1, "get", "subscription")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"], {
            "kind": "membership",
            "plan": {"key": "player_free", "name": "Free", "tier": "free"},
            "subscription": None,
            "scheduled": None,
            "can_manage": True,
            "subscriptions_open": True,
            "prices": {"month": None, "year": None},
        })

    def test_pro_with_the_method_of_its_latest_payment(self):
        sub = self.make_sub(self.p1, status="pending")
        self.pay(self.p1, sub, n=1, method_detail="Visa •••• 1111")
        later = self.pay(self.p1, sub, n=2, method_detail="UPI · ra•••@okhdfcbank")
        Payment.objects.filter(pk=later.pk).update(
            paid_at=timezone.now() + timedelta(seconds=5)
        )
        data = self.person(self.p1, "get", "subscription").data["data"]
        self.assertEqual(data["plan"]["tier"], "pro")
        subscription = data["subscription"]
        self.assertEqual(subscription["id"], str(sub.pk))
        self.assertEqual(subscription["plan_key"], "player_pro")
        self.assertEqual(subscription["plan_name"], "Player Pro")
        self.assertEqual(subscription["amount"], 9900)
        self.assertTrue(subscription["in_grace"])
        self.assertFalse(subscription["cancel_at_period_end"])
        self.assertEqual(subscription["method_detail"], "UPI · ra•••@okhdfcbank")
        self.assertEqual(data["prices"], {
            "month": {"amount": 9900, "currency": "INR"},
            "year": {"amount": 79900, "currency": "INR"},
        })

    def test_any_club_member_reads_but_only_owners_act(self):
        self.make_sub(self.org)
        for user in (self.coach, self.staff):
            with self.subTest(user=user.username):
                response = self.club(user, "get", "subscription")
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.data["data"]["can_manage"])
                self.assertEqual(response.data["data"]["plan"]["key"], "club_pro")
                self.assert_code(
                    self.club(user, "post", "subscription/cancel"), "forbidden", 403
                )
        owner = self.club(self.owner, "get", "subscription").data["data"]
        self.assertTrue(owner["can_manage"])

    def test_an_outsider_cannot_read_a_club_s(self):
        response = self.club(self.p1, "get", "subscription")
        self.assertEqual(response.status_code, 403)


class PaymentsListTests(PaymentRowsMixin, PaymentsTestBase):

    def test_paging_newest_first(self):
        sub = self.make_sub(self.p1)
        made = [self.pay(self.p1, sub, n=i) for i in range(1, 26)]
        self.pay(self.p2, n=99)  # someone else's

        first = self.person(self.p1, "get", "payments").data["data"]
        self.assertEqual(len(first["results"]), 20)
        self.assertIsNotNone(first["next_cursor"])
        self.client.force_authenticate(user=self.p1)
        second = self.client.get(
            "/billing/payments", {"cursor": first["next_cursor"]}
        ).data["data"]
        self.assertEqual(len(second["results"]), 5)
        self.assertIsNone(second["next_cursor"])

        ids = [row["id"] for row in first["results"] + second["results"]]
        self.assertEqual(len(set(ids)), 25)
        expected = [
            str(p.pk) for p in sorted(made, key=lambda p: (p.created_at, p.pk),
                                      reverse=True)
        ]
        self.assertEqual(ids, expected)
        self.assertEqual(set(first["results"][0]), {
            "id", "receipt_number", "status", "paid_at", "created_at", "amount",
            "currency", "description", "method_detail",
        })

    def test_a_bad_cursor(self):
        self.client.force_authenticate(user=self.p1)
        response = self.client.get("/billing/payments", {"cursor": "junk!"})
        self.assert_code(response, "invalid_cursor", 400)

    def test_a_club_s_payments_need_billing_manage(self):
        self.pay(self.org, n=1)
        self.assertEqual(
            len(self.club(self.owner, "get", "payments").data["data"]["results"]), 1
        )
        for user in (self.coach, self.staff):
            self.assert_code(self.club(user, "get", "payments"), "forbidden", 403)

    def test_failed_payments_are_listed_without_a_receipt_number(self):
        self.pay(self.p1, n=1, status="failed")
        rows = self.person(self.p1, "get", "payments").data["data"]["results"]
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIsNone(rows[0]["receipt_number"])


@override_settings(
    BILLING_SELLER_NAME="Goatza Test Seller",
    BILLING_SUPPORT_EMAIL="billing@goatza.test",
    BILLING_SUPPORT_PHONE="+91 90000 00000",
)
class ReceiptTests(PaymentRowsMixin, PaymentsTestBase):

    def test_a_person_s_receipt(self):
        sub = self.make_sub(self.p1)
        payment = self.pay(
            self.p1, sub, n=7,
            period_start=sub.current_period_start, period_end=sub.current_period_end,
        )
        response = self.person(self.p1, "get", f"payments/{payment.pk}")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["receipt_number"], "GZ-2026-000007")
        self.assertEqual(data["status"], "captured")
        self.assertEqual(data["amount"], 9900)
        self.assertEqual(data["currency"], "INR")
        self.assertEqual(data["description"], "Player Pro · Monthly")
        self.assertEqual(data["method_detail"], "UPI · ra•••@okhdfcbank")
        self.assertEqual(data["provider_payment_id"], payment.provider_payment_id)
        self.assertEqual(data["period_start"], sub.current_period_start)
        self.assertEqual(data["period_end"], sub.current_period_end)
        self.assertIsNotNone(data["paid_at"])
        self.assertEqual(data["seller"], {
            "name": "Goatza Test Seller",
            "email": "billing@goatza.test",
            "phone": "+91 90000 00000",
        })
        self.assertEqual(data["buyer"], {"name": "Asha Player", "email": self.p1.email})

    def test_a_club_s_receipt_names_the_club_and_the_member_who_paid(self):
        sub = self.make_sub(self.org, started_by=self.owner)
        payment = self.pay(self.org, sub, n=3)
        data = self.club(self.owner, "get", f"payments/{payment.pk}").data["data"]
        self.assertEqual(data["buyer"], {"name": self.org.name, "email": self.owner.email})

    def test_another_account_s_receipt_is_404(self):
        payment = self.pay(self.p2, n=1)
        self.assert_code(
            self.person(self.p1, "get", f"payments/{payment.pk}"), "not_found", 404
        )
        club_payment = self.pay(self.org, n=2)
        self.assert_code(
            self.person(self.p1, "get", f"payments/{club_payment.pk}"), "not_found", 404
        )

    def test_subscription_rows_carry_no_secrets(self):
        self.make_sub(self.p1)
        data = self.person(self.p1, "get", "subscription").data["data"]
        self.assertNotIn("provider_subscription_id", data["subscription"])
        self.assertTrue(Subscription.objects.exists())
