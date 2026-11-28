"""The five payment emails: they render (text + HTML) and reach the right people."""

from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.billing.models import Payment
from apps.billing.tests.payments_base import PaymentsTestBase
from utils import transactional_emails as mail


class FormattingTests(SimpleTestCase):

    def test_rupees(self):
        self.assertEqual(mail.format_rupees(9900), "₹99")
        self.assertEqual(mail.format_rupees(799900), "₹7,999")
        self.assertEqual(mail.format_rupees(9950), "₹99.50")
        self.assertEqual(mail.format_rupees(10000000), "₹1,00,000")
        self.assertEqual(mail.format_rupees(123456789), "₹12,34,567.89")
        self.assertEqual(mail.format_rupees(0), "₹0")

    def test_days_are_in_ist(self):
        late_utc = datetime(2027, 11, 24, 20, 0, tzinfo=dt_timezone.utc)
        self.assertEqual(mail.format_day(late_utc), "25 Nov 2027")
        self.assertEqual(mail.format_day(late_utc, with_year=False), "25 Nov")
        self.assertEqual(mail.format_day(None), "")


class BillingEmailTests(PaymentsTestBase):

    def last(self):
        self.assertTrue(self.emails.called)
        return self.emails.call_args.kwargs

    def payment(self, owner, sub):
        from apps.organization.models import Organization

        is_org = isinstance(owner, Organization)
        return Payment.objects.create(
            user=None if is_org else owner,
            organization=owner if is_org else None,
            subscription=sub, provider="razorpay", account="primary",
            provider_payment_id=f"pay_mail_{owner.pk.hex[:6]}",
            amount=sub.amount, currency="INR", status="captured", method="upi",
            method_detail="UPI · ra•••@okhdfcbank",
            description="Club Pro · Monthly", receipt_number="GZ-2026-000042",
            paid_at=datetime(2026, 11, 25, 6, 0, tzinfo=dt_timezone.utc),
            period_start=sub.current_period_start,
            period_end=sub.current_period_end,
        )

    def test_the_receipt(self):
        sub = self.make_sub(self.org, interval="month")
        payment = self.payment(self.org, sub)
        mail.send_billing_receipt_email(payment)
        sent = self.last()
        self.assertEqual(sent["subject"], "Payment received · ₹999 · Club Pro (Monthly)")
        self.assertEqual(sent["to_email"], [self.owner.email])
        receipt_url = (
            f"https://goatza.test/organization/admin/{self.org.id}"
            f"/billing/receipts/{payment.id}"
        )
        for body in (sent["message"], sent["html_message"]):
            self.assertIn("GZ-2026-000042", body)
            self.assertIn("25 Nov 2026", body)
            self.assertIn("UPI · ra•••@okhdfcbank", body)
            self.assertIn(receipt_url, body)
            self.assertIn("This is a receipt, not a tax invoice.", body)
            self.assertIn("Prices include all taxes.", body)
        self.assertIn("View receipt", sent["html_message"])
        self.assertNotIn("invoice number", sent["html_message"].lower())

    def test_a_person_s_receipt_links_to_their_settings(self):
        sub = self.make_sub(self.p1)
        payment = self.payment(self.p1, sub)
        mail.send_billing_receipt_email(payment)
        sent = self.last()
        self.assertEqual(sent["to_email"], [self.p1.email])
        self.assertIn(
            f"https://goatza.test/settings/billing/receipts/{payment.id}",
            sent["message"],
        )

    def test_the_renewal_reminder(self):
        sub = self.make_sub(self.org)
        sub.next_charge_at = datetime(2027, 1, 12, 4, 0, tzinfo=dt_timezone.utc)
        mail.send_billing_renewal_reminder_email(sub)
        sent = self.last()
        self.assertEqual(sent["subject"], "Club Pro renews on 12 Jan for ₹999")
        self.assertIn("Manage plan", sent["html_message"])
        self.assertIn(f"https://goatza.test/organization/admin/{self.org.id}/billing",
                      sent["html_message"])

    def test_payment_failed(self):
        sub = self.make_sub(self.org)
        mail.send_billing_payment_failed_email(sub)
        sent = self.last()
        self.assertEqual(sent["subject"], "We couldn't renew Club Pro")
        for body in (sent["message"], sent["html_message"]):
            self.assertIn("Pro stays on meanwhile", body)
            self.assertIn("Check your UPI app or", body)

    def test_pro_ended(self):
        sub = self.make_sub(self.p1)
        mail.send_billing_pro_ended_email(sub)
        sent = self.last()
        self.assertEqual(sent["subject"], "Player Pro has ended")
        for body in (sent["message"], sent["html_message"]):
            self.assertIn("You're on Free now. Nothing was deleted", body)
            self.assertIn("Renew anytime from Billing", body)

    def test_cancelled(self):
        sub = self.make_sub(self.org)
        sub.current_period_end = datetime(2027, 11, 25, 6, 0, tzinfo=dt_timezone.utc)
        mail.send_billing_cancelled_email(sub)
        sent = self.last()
        self.assertEqual(sent["subject"], "Club Pro is cancelled")
        for body in (sent["message"], sent["html_message"]):
            self.assertIn("It stays on until", body)
            self.assertIn("25 Nov 2027", body)
            self.assertIn("won't be charged again", body)

    def test_a_club_s_emails_go_to_owners_only(self):
        from apps.organization.models import OrganizationMember

        second_owner = self.p2
        OrganizationMember.objects.create(
            organization=self.org, user=second_owner, role="owner"
        )
        sub = self.make_sub(self.org)
        self.assertEqual(
            mail.billing_recipients(sub), [self.owner.email, second_owner.email]
        )
        second_owner.is_active = False
        second_owner.save(update_fields=["is_active"])
        self.assertEqual(mail.billing_recipients(sub), [self.owner.email])

    def test_nobody_to_tell_sends_nothing(self):
        sub = self.make_sub(self.p1)
        self.p1.is_active = False
        self.p1.save(update_fields=["is_active"])
        sub.refresh_from_db()
        mail.send_billing_cancelled_email(sub)
        self.assertFalse(self.emails.called)

    def test_never_raises(self):
        sub = self.make_sub(self.p1)
        with patch("utils.transactional_emails.render_to_string",
                   side_effect=RuntimeError("template broke")):
            mail.send_billing_payment_failed_email(sub)
        with patch("utils.transactional_emails.billing_recipients",
                   side_effect=RuntimeError("db broke")):
            mail.send_billing_cancelled_email(sub)
        self.assertFalse(self.emails.called)
