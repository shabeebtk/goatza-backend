"""The credits jobs: expiry + stale purchases, Pro monthly credits, reminders."""

from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from apps.billing.catalog import FeatureKey
from apps.billing.models import Subscription
from apps.credits.models import CreditGrantState, CreditLot, CreditPurchase
from apps.credits.services import credit_jobs, credit_service
from apps.credits.tests.base import CreditsTestBase
from utils.transactional_emails import format_day


class MonthlyGrantTests(CreditsTestBase):

    def test_nothing_while_credits_are_closed(self):
        self.make_sub(self.p1, plan_key="player_pro")
        self.switch(credits_open=False)
        self.assertEqual(credit_jobs.grant_monthly(), {"credits_closed": 1})
        self.assertFalse(CreditLot.objects.exists())

    def test_pro_people_get_50_and_pro_clubs_200(self):
        self.make_sub(self.p1, plan_key="player_pro")      # a subscription
        self.grant(self.org, "club_pro")                   # a grant
        now = timezone.now()

        counts = credit_jobs.grant_monthly(now)

        self.assertEqual(counts, {"granted": 2})
        mine = CreditLot.objects.get(user=self.p1)
        club = CreditLot.objects.get(organization=self.org)
        self.assertEqual((mine.source, mine.credits_total), ("pro_monthly", 50))
        self.assertEqual(club.credits_total, 200)
        self.assertEqual(mine.expires_at, credit_service.add_months(now, 1))
        state = CreditGrantState.objects.get(user=self.p1)
        self.assertEqual(
            (state.next_grant_at, state.last_grant_at, state.last_amount, state.last_lot),
            (mine.expires_at, now, 50, mine),
        )
        self.assertEqual(mine.user.credittransactions.get().reason, "Pro · monthly credits")

    def test_not_for_free_accounts(self):
        self.assertEqual(credit_jobs.grant_monthly(), {})
        # A stale badge makes a candidate, and entitlements still say no.
        type(self.p2).objects.filter(pk=self.p2.pk).update(is_pro=True)
        self.assertEqual(credit_jobs.grant_monthly(), {"not_eligible": 1})
        self.assertFalse(CreditLot.objects.exists())

    def test_an_override_gives_its_number(self):
        self.override(self.p2, FeatureKey.PERSON_MONTHLY_CREDITS, limit=75)
        credit_jobs.grant_monthly()
        self.assertEqual(CreditLot.objects.get(user=self.p2).credits_total, 75)

    def test_once_a_month_and_the_next_arrive_as_the_last_expire(self):
        self.make_sub(self.p1, plan_key="player_pro")
        now = timezone.now()
        credit_jobs.grant_monthly(now)
        self.assertEqual(credit_jobs.grant_monthly(now), {"not_due": 1})
        self.assertEqual(credit_jobs.grant_monthly(now + timedelta(days=20)), {"not_due": 1})
        self.assertEqual(CreditLot.objects.count(), 1)

        next_month = CreditGrantState.objects.get().next_grant_at
        credit_jobs.expire(next_month)
        self.assertEqual(credit_service.balance(self.me, next_month), 0)
        self.assertEqual(credit_jobs.grant_monthly(next_month), {"granted": 1})

        self.assertEqual(CreditLot.objects.count(), 2)
        self.assertEqual(credit_service.balance(self.me, next_month), 50)
        self.assertEqual(self.assert_invariant(self.me, next_month), 50)

    def test_a_new_pro_member_gets_them_at_once(self):
        response = self.person(self.p1, "post", "checkout",
                               {"plan_key": "player_pro", "interval": "month"})
        sub = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        now = timezone.now()
        self.fake.set_state(
            sub.provider_subscription_id, "active", current_start=now,
            current_end=now + timedelta(days=30), charge_at=now + timedelta(days=30),
        )
        response = self.person(self.p1, "post", "checkout/confirm", self.confirm_body(sub.pk))
        self.assertEqual(response.status_code, 200, response.data)
        lot = CreditLot.objects.get()
        self.assertEqual((lot.source, lot.credits_total), ("pro_monthly", 50))
        # The hourly run after it finds nothing due.
        self.assertEqual(credit_jobs.grant_monthly(), {"not_due": 1})

    def test_a_credits_plan_starting_brings_no_pro_credits(self):
        response = self.person(self.p1, "post", "checkout",
                               {"plan_key": "credits_person_300", "interval": "month"})
        sub = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.fake.set_state(sub.provider_subscription_id, "active")
        self.person(self.p1, "post", "checkout/confirm", self.confirm_body(sub.pk))
        self.assertFalse(CreditLot.objects.filter(source="pro_monthly").exists())


class ExpiryReminderTests(CreditsTestBase):

    def test_one_email_per_account_once_and_never_for_pro_monthly(self):
        now = timezone.now()
        pack = self.give(credits=100, days=5, source="pack", now=now)
        self.give(credits=40, days=6, source="autopay", now=now)
        self.give(credits=50, days=5, source="pro_monthly", now=now)
        self.give(credits=5, days=5, source="grant", now=now)       # under 10
        self.give(credits=200, days=20, source="grant", now=now)    # not yet

        self.assertEqual(credit_jobs.send_expiry_reminders(now), 1)

        subject = self.sent_subjects()[-1]
        self.assertEqual(subject, f"100 credits expire on {format_day(pack.expires_at)}")
        call = self.emails.call_args_list[-1]
        self.assertIn("Another 40 expire by", call.kwargs["message"])
        self.assertIn("/settings/billing/credits", call.kwargs["message"])
        self.assertEqual(call.kwargs["to_email"], [self.p1.email])
        self.assertEqual(credit_jobs.send_expiry_reminders(now), 0)
        self.assertFalse(
            CreditLot.objects.filter(source="pro_monthly", reminded_at__isnull=False).exists()
        )

    def test_a_club_hears_through_its_billing_managers(self):
        now = timezone.now()
        self.give(self.club_account, credits=300, days=3, source="pack", now=now)
        credit_jobs.send_expiry_reminders(now)
        call = self.emails.call_args_list[-1]
        self.assertEqual(call.kwargs["to_email"], [self.owner.email])
        self.assertIn(f"/organization/admin/{self.org.id}/billing/credits",
                      call.kwargs["message"])

    def test_nothing_while_credits_are_closed(self):
        self.give(credits=100, days=5, source="pack")
        self.switch(credits_open=False)
        self.assertEqual(credit_jobs.send_expiry_reminders(), 0)


class StalePurchaseTests(CreditsTestBase):

    def old(self, purchase, hours=25):
        CreditPurchase.objects.filter(pk=purchase.pk).update(
            created_at=timezone.now() - timedelta(hours=hours)
        )

    def test_stale_purchases_complete_or_expire(self):
        paid = self.purchase(self.pack_checkout("credits_100"))
        unpaid = self.purchase(self.pack_checkout("credits_550"))
        fresh = self.purchase(self.pack_checkout("credits_1200"))
        self.fake.pay_order(paid.provider_order_id, "pay_late", amount=9900)
        self.old(paid)
        self.old(unpaid)

        with self.captureOnCommitCallbacks(execute=True):
            counts = credit_jobs.expire()["purchases"]

        self.assertEqual(counts["completed"], 1)
        self.assertEqual(counts["expired"], 1)
        statuses = dict(CreditPurchase.objects.values_list("pk", "status"))
        self.assertEqual(
            (statuses[paid.pk], statuses[unpaid.pk], statuses[fresh.pk]),
            ("paid", "expired", "created"),
        )
        self.assertEqual(CreditLot.objects.get().credits_total, 100)
        self.assertIn("Payment received · ₹99 · 100 credits", self.sent_subjects())

    def test_a_fetch_that_fails_leaves_it_for_next_time(self):
        from apps.billing.payments.base import ProviderError

        purchase = self.purchase(self.pack_checkout("credits_100"))
        self.old(purchase)
        self.fake.fail_next = ProviderError("timeout", "slow")
        with self.assertLogs("apps.credits.services.credit_jobs", "WARNING"):
            counts = credit_jobs.expire_stale_purchases()
        self.assertEqual(counts["provider_error"], 1)
        self.assertEqual(CreditPurchase.objects.get().status, "created")

    def test_the_commands_run(self):
        self.give(credits=10, days=1, now=timezone.now() - timedelta(days=2))
        out = StringIO()
        call_command("expire_credits", stdout=out)
        self.assertIn("'accounts': 1", out.getvalue())
        call_command("grant_monthly_credits", stdout=StringIO())
        call_command("send_credit_expiry_reminders", stdout=StringIO())
