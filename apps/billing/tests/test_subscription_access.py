"""gives_access, the plan coming from a subscription, and the badge following it."""

from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone

from apps.billing import entitlements
from apps.billing.models import Subscription, gives_access
from apps.billing.services.badge_service import sync_all_badges
from apps.billing.tests.base import account_of
from apps.billing.tests.payments_base import PaymentsTestBase

NOW = timezone.now()
LATER = NOW + timedelta(days=10)
EARLIER = NOW - timedelta(days=10)


class GivesAccessTests(SimpleTestCase):

    def test_every_status(self):
        expected = {
            "created": False,
            "authenticated": True,
            "active": True,
            "pending": True,
            "halted": False,
            "cancelled": True,   # its period is still ahead here
            "completed": False,
            "expired": False,
            "paused": False,
        }
        for status, gives in expected.items():
            with self.subTest(status=status):
                self.assertIs(gives_access(status, None, LATER, NOW), gives)

    def test_a_cancelled_period_in_the_future_and_in_the_past(self):
        self.assertTrue(gives_access("cancelled", None, LATER, NOW))
        self.assertFalse(gives_access("cancelled", None, EARLIER, NOW))
        self.assertFalse(gives_access("cancelled", None, None, NOW))

    def test_a_scheduled_start(self):
        self.assertFalse(gives_access("authenticated", LATER, None, NOW))
        self.assertFalse(gives_access("active", LATER, LATER, NOW))
        self.assertTrue(gives_access("authenticated", EARLIER, None, NOW))
        self.assertTrue(gives_access("active", NOW, LATER, NOW))
        # A switch or resume cancelled before it started never gave anything.
        self.assertFalse(gives_access("cancelled", LATER, LATER, NOW))
        self.assertTrue(gives_access("cancelled", EARLIER, LATER, NOW))

    def test_the_sql_says_the_same(self):
        # access_q mirrors the function; checked against rows in the DB test.
        self.assertTrue(callable(Subscription.access_q))


class PlanFromSubscriptionTests(PaymentsTestBase):

    def plan(self, owner):
        return entitlements.current_plan(account_of(owner))

    def test_subscription_beats_grant_beats_default(self):
        self.assertEqual(
            (self.plan(self.p1).key, self.plan(self.p1).source),
            ("player_free", "default"),
        )
        self.grant(self.p1, "player_pro")
        self.assertEqual(self.plan(self.p1).source, "grant")
        self.make_sub(self.p1)
        info = self.plan(self.p1)
        self.assertEqual((info.key, info.source), ("player_pro", "subscription"))

    def test_access_q_matches_gives_access_row_by_row(self):
        rows = [
            self.make_sub(self.p1, status=status, register=False,
                          provider_subscription_id=f"sub_q_{status}")
            for status in ("created", "active", "pending", "halted",
                           "completed", "expired", "paused")
        ]
        rows.append(self.make_sub(
            self.p2, status="cancelled", period_end=self.now - timedelta(days=1),
            register=False, provider_subscription_id="sub_q_cancel_past",
        ))
        rows.append(self.make_sub(
            self.p2, status="cancelled", register=False,
            provider_subscription_id="sub_q_cancel_future",
        ))
        rows.append(self.make_sub(
            self.p3, status="authenticated", starts_at=self.now + timedelta(days=3),
            register=False, provider_subscription_id="sub_q_scheduled",
        ))
        now = timezone.now()
        in_sql = set(
            Subscription.objects.filter(Subscription.access_q(now))
            .values_list("pk", flat=True)
        )
        for row in rows:
            with self.subTest(status=row.status, id=row.provider_subscription_id):
                self.assertEqual(row.pk in in_sql, row.gives_access(now))

    def test_pending_keeps_pro(self):
        self.make_sub(self.p1, status="pending")
        self.assertEqual(self.plan(self.p1).key, "player_pro")

    def test_halted_is_free(self):
        self.make_sub(self.p1, status="halted")
        self.assertEqual(self.plan(self.p1).key, "player_free")

    def test_cancelled_is_pro_until_the_period_ends(self):
        from apps.billing.selectors.catalog_selectors import bust_account

        sub = self.make_sub(self.p1, status="cancelled")
        self.assertEqual(self.plan(self.p1).key, "player_pro")

        Subscription.objects.filter(pk=sub.pk).update(
            current_period_end=self.now - timedelta(minutes=1)
        )
        bust_account("person", self.p1.id)
        self.assertEqual(self.plan(self.p1).key, "player_free")

    def test_a_club_s_subscription_is_the_club_s(self):
        self.make_sub(self.org)
        self.assertEqual(self.plan(self.org).key, "club_pro")
        self.assertEqual(self.plan(self.owner).key, "player_free")

    def test_the_entitlements_endpoint_reports_the_source(self):
        self.make_sub(self.p1)
        self.client.force_authenticate(user=self.p1)
        data = self.client.get("/billing/entitlements").data["data"]
        self.assertEqual(data["plan"]["key"], "player_pro")
        self.assertEqual(data["plan"]["source"], "subscription")
        self.assertTrue(data["is_pro"])


class BadgeFollowsSubscriptionTests(PaymentsTestBase):

    def refresh(self, owner):
        owner.refresh_from_db()
        return owner.is_pro

    def test_a_subscription_saved_turns_the_badge_on_and_halted_turns_it_off(self):
        sub = self.make_sub(self.p1)
        self.assertTrue(self.refresh(self.p1))

        sub.status = "pending"
        with self.captureOnCommitCallbacks(execute=True):
            sub.save()
        self.assertTrue(self.refresh(self.p1))

        sub.status = "halted"
        with self.captureOnCommitCallbacks(execute=True):
            sub.save()
        self.assertFalse(self.refresh(self.p1))

    def test_a_club_badge(self):
        self.make_sub(self.org)
        self.assertTrue(self.refresh(self.org))

    def test_the_hourly_job_turns_it_off_when_a_cancelled_period_runs_out(self):
        sub = self.make_sub(self.p1, status="cancelled")
        self.assertTrue(self.refresh(self.p1))

        # The period simply ends: no row changes, so no signal fires.
        Subscription.objects.filter(pk=sub.pk).update(
            current_period_end=timezone.now() - timedelta(hours=1)
        )
        self.assertTrue(self.refresh(self.p1))

        sync_all_badges()
        self.assertFalse(self.refresh(self.p1))

    def test_the_hourly_job_turns_it_on_when_a_scheduled_one_starts(self):
        sub = self.make_sub(
            self.p2, status="authenticated",
            starts_at=timezone.now() + timedelta(days=2),
        )
        self.assertFalse(self.refresh(self.p2))
        Subscription.objects.filter(pk=sub.pk).update(
            starts_at=timezone.now() - timedelta(minutes=5)
        )
        sync_all_badges()
        self.assertTrue(self.refresh(self.p2))
