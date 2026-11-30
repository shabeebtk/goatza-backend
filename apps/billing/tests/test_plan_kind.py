"""Plan.kind: a credits plan is a subscription that never gives a plan."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.billing.models import (
    Feature,
    Plan,
    PlanFeature,
    PlanGrant,
    PlanPrice,
    Subscription,
)
from apps.billing.services.account_closure import end_billing_for_deleted_user
from apps.billing.services.badge_service import sync_all_badges, sync_badge
from apps.billing.services.grant_service import ensure_plan_features
from apps.billing.services.subscription_jobs import (
    reconcile_subscriptions,
    send_renewal_reminders,
)
from apps.billing.services.subscription_service import apply_state
from apps.billing.tests.payments_base import remote_subscription
from apps.credits.tests.base import CreditsTestBase

CREDITS_PLAN = "credits_person_300"
CLUB_CREDITS_PLAN = "credits_club_1500"


class CreditsPlanGivesNothingTests(CreditsTestBase):

    def test_alone_it_gives_no_plan_feature_or_badge(self):
        self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        plan = entitlements.current_plan(self.me)
        self.assertEqual((plan.key, plan.source), ("player_free", "default"))
        self.assertFalse(entitlements.is_enabled(self.me, FeatureKey.PERSON_PRO_BADGE))
        self.assertEqual(entitlements.limit_of(self.me, FeatureKey.PERSON_HIGHLIGHTS), 10)
        sync_badge(self.me)
        sync_all_badges()
        self.p1.refresh_from_db()
        self.assertFalse(self.p1.is_pro)

    def test_beside_a_membership_the_membership_decides(self):
        self.make_sub(self.p1, plan_key="player_pro")
        self.make_sub(self.p1, plan_key=CREDITS_PLAN)  # newer
        plan = entitlements.current_plan(self.me)
        self.assertEqual((plan.key, plan.source), ("player_pro", "subscription"))
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)

    def test_a_club_credits_plan_gives_the_club_nothing(self):
        self.make_sub(self.org, plan_key=CLUB_CREDITS_PLAN)
        plan = entitlements.current_plan(self.club_account)
        self.assertEqual(plan.key, "club_free")
        self.org.refresh_from_db()
        self.assertFalse(self.org.is_pro)

    def test_upgrades_and_pricing_never_name_a_credits_plan(self):
        upgrade = entitlements.upgrade_for(self.me, FeatureKey.PERSON_HIGHLIGHTS)
        self.assertEqual(upgrade["plan_key"], "player_pro")
        response = self.client.get("/public/billing/plans")
        keys = {
            plan["key"]
            for plans in response.data["data"]["plans"].values()
            for plan in plans
        }
        self.assertEqual(keys, {"player_free", "player_pro", "club_free", "club_pro"})

    def test_an_old_cache_entry_without_kind_is_a_miss(self):
        from django.core.cache import cache

        from apps.billing.selectors.catalog_selectors import get_account_rows
        from utils.cache_keys import CacheKeys

        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        stale = {
            "subscriptions": [{
                "id": str(sub.pk), "plan_id": str(sub.plan_id),
                "status": "active", "starts_at": None,
                "current_period_end": sub.current_period_end,
                "created_at": sub.created_at,
            }],
            "grants": [], "overrides": [],
        }
        cache.set(CacheKeys.billing_account("person", self.p1.id), stale, 300)
        rows = get_account_rows("person", self.p1.id)
        self.assertEqual(rows["subscriptions"][0]["kind"], "credits")
        self.assertEqual(entitlements.current_plan(self.me).key, "player_free")


class CreditsPlanCleanTests(CreditsTestBase):

    def plan(self):
        return Plan.objects.get(key=CREDITS_PLAN)

    def test_seeded_as_a_credits_plan(self):
        plan = self.plan()
        self.assertEqual(
            (plan.kind, plan.monthly_credits, plan.is_default, plan.is_public, plan.tier),
            ("credits", 300, False, True, "pro"),
        )
        self.assertEqual(
            list(plan.prices.values_list("interval", "amount")), [("month", 24900)]
        )
        self.assertFalse(plan.plan_features.exists())

    def test_refusals(self):
        plan = self.plan()
        plan.is_default = True
        with self.assertRaisesMessage(ValidationError, "can't be the default"):
            plan.save()

        plan = self.plan()
        plan.monthly_credits = None
        with self.assertRaisesMessage(ValidationError, "number of credits"):
            plan.save()

        plan = self.plan()
        plan.kind = "membership"
        with self.assertRaisesMessage(ValidationError, "kind can't change"):
            plan.save()

        with self.assertRaisesMessage(ValidationError, "only sold monthly"):
            PlanPrice.objects.create(
                plan=self.plan(), currency="INR", interval="year", amount=199900
            )

        feature = Feature.objects.get(key=str(FeatureKey.PERSON_HIGHLIGHTS))
        with self.assertRaisesMessage(ValidationError, "includes no features"):
            PlanFeature.objects.create(plan=self.plan(), feature=feature, limit=5)

        with self.assertRaisesMessage(ValidationError, "credits plan"):
            PlanGrant.objects.create(user=self.p1, plan=self.plan())

        pro = Plan.objects.get(key="player_pro")
        pro.monthly_credits = 50
        with self.assertRaisesMessage(ValidationError, "Leave monthly credits empty"):
            pro.save()

    def test_no_feature_rows_are_filled_in(self):
        self.assertEqual(ensure_plan_features(self.plan()), 0)
        self.assertFalse(self.plan().plan_features.exists())


class KindCheckoutTests(CreditsTestBase):

    def checkout(self, plan_key, interval="month", **extra):
        return self.person(self.p1, "post", "checkout",
                           {"plan_key": plan_key, "interval": interval, **extra})

    def test_a_membership_and_a_credits_subscription_live_together(self):
        self.make_sub(self.p1, plan_key="player_pro")
        response = self.checkout(CREDITS_PLAN)
        self.assertEqual(response.status_code, 201, response.data)
        row = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.assertEqual(row.plan.key, CREDITS_PLAN)

    def test_a_membership_checkout_ignores_a_live_credits_one(self):
        self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        self.assertEqual(self.checkout("player_pro").status_code, 201)

    def test_already_subscribed_and_use_resume_per_kind(self):
        bigger = Plan.objects.create(
            key="credits_person_600", kind="credits", audience="person",
            name="Credits 600 / month", tier="pro", monthly_credits=600,
        )
        PlanPrice.objects.create(plan=bigger, interval="month", amount=44900)
        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        # The same plan: the Phase 2 rule, first.
        self.assert_code(self.checkout(CREDITS_PLAN), "already_subscribed", 409)
        # Another credits plan: no switch between them.
        self.assert_code(self.checkout("credits_person_600"), "already_subscribed", 409)
        Subscription.objects.filter(pk=sub.pk).update(cancel_at_period_end=True)
        self.assert_code(self.checkout("credits_person_600"), "use_resume", 409)

    def test_credits_need_credits_open_and_a_month(self):
        self.assert_code(self.checkout(CREDITS_PLAN, "year"), "invalid_interval", 400)
        self.switch(credits_open=False)
        response = self.checkout(CREDITS_PLAN)
        self.assert_code(response, "credits_closed", 403)
        self.assertEqual(response.data["message"], "Credits aren't available yet.")
        self.assertEqual(self.checkout("player_pro").status_code, 201)

    def test_kind_in_the_body(self):
        self.assert_code(self.checkout(CREDITS_PLAN, kind="membership"), "invalid_plan", 400)
        self.assert_code(self.checkout(CREDITS_PLAN, kind="boost"), "invalid", 400)
        self.assertEqual(self.checkout(CREDITS_PLAN, kind="credits").status_code, 201)

    def test_a_club_credits_plan_needs_billing_manage(self):
        response = self.club(self.coach, "post", "checkout",
                             {"plan_key": CLUB_CREDITS_PLAN, "interval": "month"})
        self.assert_code(response, "forbidden", 403)
        response = self.club(self.owner, "post", "checkout",
                             {"plan_key": CLUB_CREDITS_PLAN, "interval": "month"})
        self.assertEqual(response.status_code, 201, response.data)


class KindManageTests(CreditsTestBase):

    def test_cancel_and_resume_on_one_kind_only(self):
        membership = self.make_sub(self.p1, plan_key="player_pro")
        credits = self.make_sub(self.p1, plan_key=CREDITS_PLAN)

        response = self.person(self.p1, "post", "subscription/cancel", {"kind": "credits"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["kind"], "credits")
        self.assertTrue(response.data["data"]["subscription"]["cancel_at_period_end"])
        credits.refresh_from_db()
        membership.refresh_from_db()
        self.assertTrue(credits.cancel_at_period_end)
        self.assertFalse(membership.cancel_at_period_end)

        response = self.person(self.p1, "post", "subscription/resume", {"kind": "credits"})
        self.assertEqual(response.status_code, 201, response.data)
        resumed = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.assertEqual((resumed.plan.key, resumed.replaces_id), (CREDITS_PLAN, credits.pk))

        # The membership's own cancel still says nothing is cancelled there.
        summary = self.person(self.p1, "get", "subscription").data["data"]
        self.assertFalse(summary["subscription"]["cancel_at_period_end"])
        self.assertEqual(summary["kind"], "membership")

    def test_switch_is_membership_only(self):
        self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        response = self.person(self.p1, "post", "subscription/switch",
                               {"interval": "year", "kind": "credits"})
        self.assert_code(response, "nothing_to_switch", 409)

    def test_get_subscription_by_kind(self):
        self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        data = self.person(self.p1, "get", "subscription?kind=credits").data["data"]
        self.assertEqual(data["subscription"]["plan_key"], CREDITS_PLAN)
        self.assertEqual(data["plan"]["key"], "player_free")
        self.assertEqual(data["prices"]["month"], {"amount": 24900, "currency": "INR"})
        self.assertIsNone(data["prices"]["year"])
        membership = self.person(self.p1, "get", "subscription").data["data"]
        self.assertIsNone(membership["subscription"])


class KindClosureAndJobsTests(CreditsTestBase):

    def test_account_closure_cancels_a_persons_credits_subscription_now(self):
        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        type(self.p1).objects.filter(pk=self.p1.pk).update(
            is_active=False, deletion_requested_at=timezone.now()
        )
        with self.captureOnCommitCallbacks(execute=True):
            counts = end_billing_for_deleted_user(self.p1.id)
        sub.refresh_from_db()
        self.assertEqual(sub.status, "cancelled")
        self.assertEqual(counts["own_cancelled"], 1)
        self.assertIn((sub.provider_subscription_id, False), self.fake.cancelled)

    def test_a_clubs_credits_subscription_runs_to_its_end_and_the_club_hears(self):
        membership = self.make_sub(self.org, started_by=self.owner)
        credits = self.make_sub(self.org, plan_key=CLUB_CREDITS_PLAN, started_by=self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            counts = end_billing_for_deleted_user(self.owner.id)
        for row in (membership, credits):
            row.refresh_from_db()
            self.assertTrue(row.cancel_at_period_end)
        self.assertEqual(counts["club_emails"], 2)
        subjects = self.sent_subjects()
        self.assertIn("Club Pro is cancelled", subjects)
        self.assertIn("Credits 1,500 / month is cancelled", subjects)

    def test_reconcile_and_reminders_cover_credits(self):
        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN, status="active")
        Subscription.objects.filter(pk=sub.pk).update(
            last_synced_at=timezone.now() - timedelta(days=1),
            next_charge_at=timezone.now() + timedelta(days=2, hours=12),
        )
        counts = reconcile_subscriptions()
        self.assertEqual(counts.get("synced"), 1)
        self.assertIn(sub.provider_subscription_id, self.fake.fetched)

        Subscription.objects.filter(pk=sub.pk).update(
            next_charge_at=timezone.now() + timedelta(days=2, hours=12),
        )
        self.assertEqual(send_renewal_reminders(), 1)
        subject = self.sent_subjects()[-1]
        self.assertTrue(subject.startswith("Credits 300 / month renews on "), subject)
        self.assertTrue(subject.endswith(" for ₹249"), subject)

    def test_the_emails_read_right_for_credits(self):
        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        provider_id = sub.provider_subscription_id
        self.fake.set_state(provider_id, "pending")
        with self.captureOnCommitCallbacks(execute=True):
            apply_state(sub, self.fake.remote[provider_id], source="test")
        self.fake.set_state(provider_id, "halted")
        with self.captureOnCommitCallbacks(execute=True):
            apply_state(sub, self.fake.remote[provider_id], source="test")

        calls = {
            call.kwargs["subject"]: call.kwargs for call in self.emails.call_args_list
        }
        failed = calls["We couldn't renew Credits 300 / month"]
        self.assertNotIn("Pro stays on", failed["message"])
        stopped = calls["Credits 300 / month has stopped"]
        self.assertIn("You keep the credits you have.", stopped["message"])
        self.assertNotIn("You're on Free", stopped["message"])

    def test_the_cancel_email_for_credits(self):
        sub = self.make_sub(self.p1, plan_key=CREDITS_PLAN)
        self.fake.remote[sub.provider_subscription_id] = remote_subscription(
            sub.provider_subscription_id, status="active",
            current_end=sub.current_period_end,
        )
        self.person(self.p1, "post", "subscription/cancel", {"kind": "credits"})
        body = next(
            call.kwargs["message"] for call in self.emails.call_args_list
            if call.kwargs["subject"] == "Credits 300 / month is cancelled"
        )
        self.assertIn("you keep the credits you have", body)
        self.assertNotIn("stays on", body)
