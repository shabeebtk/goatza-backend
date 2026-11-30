"""The credits admin, and what the account purge does to a wallet."""

from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command
from apps.accounts.models import User
from apps.billing.models import Payment
from apps.credits.models import (
    CreditGrantState,
    CreditLot,
    CreditPurchase,
    CreditTransaction,
)
from apps.credits.services import credit_service
from apps.credits.tests.base import CreditsTestBase


# The plain static storage: the admin's templates ask the manifest storage for
# hashed CSS paths, and a checkout where collectstatic never ran (CI, a fresh
# clone) has no manifest, so every admin page would 500. Billing's and pwa's
# admin tests do the same.
ADMIN_STORAGES = {
    **settings.STORAGES,
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


@override_settings(STORAGES=ADMIN_STORAGES)
class CreditsAdminTests(CreditsTestBase):

    def setUp(self):
        super().setUp()
        self.admin_user = User.objects.create_superuser(
            email="root@example.com", password="pass1234", username="rootadmin",
        )
        self.client.force_login(self.admin_user)

    def test_give_credits_adds_a_grant_lot(self):
        url = reverse("admin:credits_creditlot_give")
        self.assertEqual(self.client.get(url).status_code, 200)
        changelist = self.client.get(reverse("admin:credits_creditlot_changelist"))
        self.assertContains(changelist, "Give credits")

        response = self.client.post(url, {
            "user": str(self.p1.pk), "credits": "250", "expires_in_days": "30",
            "reason": "Sorry about the outage",
        })

        self.assertEqual(response.status_code, 302)
        lot = CreditLot.objects.get()
        txn = CreditTransaction.objects.get()
        self.assertEqual((lot.source, lot.credits_total, lot.user), ("grant", 250, self.p1))
        self.assertEqual(lot.note, "Sorry about the outage")
        self.assertEqual((txn.reason, txn.created_by), ("Credits from Goatza", self.admin_user))
        self.assertAlmostEqual(
            (lot.expires_at - timezone.now()).days, 29, delta=1
        )

    def test_give_credits_needs_exactly_one_account(self):
        url = reverse("admin:credits_creditlot_give")
        both = self.client.post(url, {
            "user": str(self.p1.pk), "organization": str(self.org.pk),
            "credits": "5", "expires_in_days": "30", "reason": "x",
        })
        neither = self.client.post(url, {
            "credits": "5", "expires_in_days": "30", "reason": "x",
        })
        for response in (both, neither):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "not both")
        self.assertFalse(CreditLot.objects.exists())

    def test_mark_refunded_reverses_only_whats_left(self):
        purchase = self.purchase(self.pack_checkout("credits_550"))
        self.fake.pay_order(purchase.provider_order_id, "pay_dup")
        self.confirm_pack(purchase, payment_id="pay_dup")
        credit_service.spend(self.me, 100, reason="Boost", ref_type="", ref_id="")
        self.client.force_login(self.admin_user)

        response = self.client.post(
            reverse("admin:credits_creditpurchase_changelist"),
            {"action": "mark_refunded", "_selected_action": [str(purchase.pk)]},
            follow=True,
        )

        self.assertContains(response, "Razorpay dashboard")
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, "refunded")
        self.assertEqual(Payment.objects.get().status, "refunded")
        reversal = CreditTransaction.objects.get(kind="reversal")
        self.assertEqual((reversal.amount, reversal.created_by), (-450, self.admin_user))
        self.assertEqual(credit_service.balance(self.me), 0)

    def test_the_wallet_admins_are_read_only(self):
        lot = self.give(credits=10)
        txn = CreditTransaction.objects.get()
        purchase = self.purchase(self.pack_checkout())
        self.client.force_login(self.admin_user)
        for model, obj in (("creditlot", lot), ("credittransaction", txn),
                           ("creditpurchase", purchase)):
            self.assertEqual(
                self.client.get(reverse(f"admin:credits_{model}_add")).status_code, 403
            )
            self.assertEqual(
                self.client.get(
                    reverse(f"admin:credits_{model}_changelist")
                ).status_code, 200,
            )
            self.assertEqual(
                self.client.post(
                    reverse(f"admin:credits_{model}_delete", args=[obj.pk]), {"post": "yes"}
                ).status_code, 403,
            )
            change = self.client.post(
                reverse(f"admin:credits_{model}_change", args=[obj.pk]), {}
            )
            self.assertEqual(change.status_code, 403)
        self.assertTrue(CreditLot.objects.filter(pk=lot.pk).exists())

    def test_packs_are_editable_and_plans_show_their_kind(self):
        response = self.client.get(reverse("admin:credits_creditpack_changelist"))
        self.assertContains(response, "credits_550")
        response = self.client.get(reverse("admin:billing_plan_changelist"))
        self.assertContains(response, "credits_person_300")
        switches = self.client.get(reverse(
            "admin:billing_billingsettings_change", args=[1]
        ))
        self.assertContains(switches, "credits_open")
        self.assertContains(switches, "boosts_open")


class PurgeTests(CreditsTestBase):

    def test_lots_ledger_and_state_go_purchases_and_payments_stay(self):
        purchase = self.purchase(self.pack_checkout("credits_550"))
        self.fake.pay_order(purchase.provider_order_id, "pay_keep")
        self.confirm_pack(purchase, payment_id="pay_keep")
        debit = credit_service.spend(self.me, 50, reason="Boost", ref_type="", ref_id="")
        credit_service.refund(debit, 10, reason="Back")
        CreditGrantState.objects.create(user=self.p1)
        self.give(self.club_account, credits=5)  # someone else's
        User.objects.filter(pk=self.p1.pk).update(
            is_active=False, deletion_requested_at=timezone.now()
        )
        self.p1.refresh_from_db()

        counts = Command()._purge(self.p1)

        self.assertEqual(counts["credit_lots"], 1)
        self.assertEqual(counts["credit_transactions"], 3)
        self.assertEqual(counts["credit_grant_states"], 1)
        self.assertFalse(CreditLot.objects.filter(user=self.p1).exists())
        self.assertFalse(CreditTransaction.objects.filter(user=self.p1).exists())
        self.assertFalse(CreditGrantState.objects.filter(user=self.p1).exists())
        self.assertTrue(CreditPurchase.objects.filter(pk=purchase.pk).exists())
        self.assertTrue(Payment.objects.filter(provider_payment_id="pay_keep").exists())
        self.assertEqual(credit_service.balance(self.club_account), 5)


class SeedTests(CreditsTestBase):
    """credits 0002: create what is missing; the way back takes only what is
    still exactly as seeded and that nothing points at."""

    def test_seed_and_unseed(self):
        from apps.billing.models import Plan, PlanPrice
        from apps.credits.catalog import seed_credits, unseed_credits
        from apps.credits.models import CreditPack

        self.assertEqual(
            seed_credits(CreditPack, Plan, PlanPrice),
            {"packs": 0, "plans": 0, "prices": 0},
        )
        CreditPack.objects.filter(key="credits_100").update(amount=8900)
        self.purchase(self.pack_checkout("credits_550"))  # now points at it

        counts = unseed_credits(CreditPack, Plan, PlanPrice)

        self.assertEqual(counts, {"packs": 2, "plans": 2, "prices": 2})
        self.assertEqual(
            set(CreditPack.objects.values_list("key", flat=True)),
            {"credits_100", "credits_550"},
        )
        self.assertFalse(Plan.objects.filter(kind="credits").exists())
        self.assertEqual(
            seed_credits(CreditPack, Plan, PlanPrice),
            {"packs": 2, "plans": 2, "prices": 2},
        )
        self.assertEqual(CreditPack.objects.get(key="credits_100").amount, 8900)
