"""The Pro badge: when it is written, and where it shows."""

import io
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.serializers.public_profile_serializers import (
    PublicUserProfileSerializer,
)
from apps.accounts.serializers.user_serializers import (
    UserFullSerializer,
    UserMiniSerializer,
)
from apps.billing.catalog import FeatureKey as K
from apps.billing.models import BillingSettings, Feature, PlanFeature, PlanGrant
from apps.billing.services.badge_service import sync_all_badges, sync_badge
from apps.billing.services.grant_service import end_grant
from apps.billing.tasks import sync_badges
from apps.billing.tests.base import BillingTestBase, account_of
from apps.organization.models import Organization
from apps.organization.serializers.organization_serializers import (
    OrganizationFullSerializer,
    OrganizationMiniSerializer,
)
from apps.organization.serializers.public_profile_serializers import (
    PublicOrganizationProfileSerializer,
)
from apps.posts.models import Post
from shared.serializers.actor_serializers import ActorMiniSerializer


class BadgeTestBase(BillingTestBase):

    def is_pro(self, owner):
        return type(owner).objects.values_list("is_pro", flat=True).get(pk=owner.pk)


class SyncTests(BadgeTestBase):

    def test_everyone_starts_without_it(self):
        self.assertFalse(self.is_pro(self.p1))
        self.assertFalse(self.is_pro(self.org))

    def test_a_grant_puts_it_on_after_commit_and_ending_it_takes_it_off(self):
        self.go_live()
        with self.captureOnCommitCallbacks() as callbacks:
            from apps.billing.services.grant_service import grant_plan

            grant = grant_plan(account_of(self.org), "club_pro")
        self.assertFalse(self.is_pro(self.org))
        for callback in callbacks:
            callback()
        self.assertTrue(self.is_pro(self.org))

        with self.captureOnCommitCallbacks(execute=True):
            end_grant(grant)
        self.assertFalse(self.is_pro(self.org))

    def test_deleting_a_grant_takes_it_off(self):
        self.go_live()
        grant = self.grant(self.p1, "player_pro")
        self.assertTrue(self.is_pro(self.p1))
        with self.captureOnCommitCallbacks(execute=True):
            grant.delete()
        self.assertFalse(self.is_pro(self.p1))

    def test_an_override_can_give_or_withhold_it(self):
        self.go_live()
        self.override(self.p1, K.PERSON_PRO_BADGE, enabled=True)
        self.assertTrue(self.is_pro(self.p1))

        self.grant(self.org, "club_pro")
        self.override(self.org, K.ORG_PRO_BADGE, enabled=False)
        self.assertFalse(self.is_pro(self.org))

    def test_nobody_has_it_while_plans_are_off(self):
        self.grant(self.org, "club_pro")
        self.assertFalse(self.is_pro(self.org))
        # Not even when the feature's default says yes.
        self.set_feature(K.ORG_PRO_BADGE, default_enabled=True)
        sync_badge(account_of(self.org))
        self.assertFalse(self.is_pro(self.org))

    def test_going_live_and_back_moves_everyone(self):
        self.grant(self.org, "club_pro")
        self.grant(self.p1, "player_pro")

        solo = BillingSettings.get_solo()
        solo.plans_live = True
        with self.captureOnCommitCallbacks(execute=True):
            solo.save()
        self.assertTrue(self.is_pro(self.org))
        self.assertTrue(self.is_pro(self.p1))
        self.assertFalse(self.is_pro(self.p2))

        solo.plans_live = False
        with self.captureOnCommitCallbacks(execute=True):
            solo.save()
        self.assertFalse(self.is_pro(self.org))
        self.assertFalse(self.is_pro(self.p1))

    def test_changing_what_a_plan_includes_moves_everyone(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        row = PlanFeature.objects.get(
            plan__key="club_pro", feature__key="org.pro_badge"
        )
        row.enabled = False
        with self.captureOnCommitCallbacks(execute=True):
            row.save()
        self.assertFalse(self.is_pro(self.org))

        feature = Feature.objects.get(key="org.pro_badge")
        feature.default_enabled, feature.enforced = True, False
        with self.captureOnCommitCallbacks(execute=True):
            feature.save()
        self.assertTrue(self.is_pro(self.org))

    def test_which_saves_queue_the_sync(self):
        rows = (
            (BillingSettings.get_solo(), 1),
            (Feature.objects.first(), 1),
            (PlanFeature.objects.first(), 1),
            (PlanFeature.objects.first().plan, 0),
        )
        for row, expected in rows:
            with patch("apps.billing.signals.enqueue") as enqueue:
                row.save()
            self.assertEqual(enqueue.call_count, expected, type(row).__name__)

    def test_a_grant_that_runs_out_is_caught_by_the_task(self):
        self.go_live()
        grant = self.grant(self.org, "club_pro")
        self.assertTrue(self.is_pro(self.org))

        # It ended by itself: no save, so no signal.
        PlanGrant.objects.filter(id=grant.id).update(
            starts_at=timezone.now() - timedelta(days=2),
            ends_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertTrue(self.is_pro(self.org))
        sync_badges()
        self.assertFalse(self.is_pro(self.org))

    def test_a_grant_that_starts_later_is_caught_too(self):
        self.go_live()
        grant = self.grant(
            self.p1, "player_pro", starts_at=timezone.now() + timedelta(days=1)
        )
        self.assertFalse(self.is_pro(self.p1))
        PlanGrant.objects.filter(id=grant.id).update(starts_at=timezone.now())
        call_command("sync_plan_badges", stdout=io.StringIO())
        self.assertTrue(self.is_pro(self.p1))

    def test_running_it_twice_writes_nothing(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.grant(self.p1, "player_pro")
        self.assertEqual(sync_all_badges(), 0)
        self.assertEqual(sync_badge(account_of(self.org)), 0)

    def test_it_does_not_touch_updated_at(self):
        self.go_live()
        before = Organization.objects.get(pk=self.org.pk).updated_at
        self.grant(self.org, "club_pro")
        self.assertEqual(Organization.objects.get(pk=self.org.pk).updated_at, before)

    def test_it_reads_postgres_and_not_a_stale_cache(self):
        from utils.cache_keys import CacheKeys

        self.go_live()
        self.grant(self.org, "club_pro")
        cache.set(
            CacheKeys.billing_account("organization", self.org.id),
            {"grants": [], "overrides": []}, 60,
        )
        sync_badge(account_of(self.org))
        self.assertTrue(self.is_pro(self.org))

    def test_a_badge_that_cannot_be_written_does_not_fail_the_save(self):
        self.go_live()
        with patch(
            "apps.billing.services.badge_service.sync_badge",
            side_effect=RuntimeError("db hiccup"),
        ):
            grant = self.grant(self.org, "club_pro")
        self.assertIsNotNone(grant.pk)
        sync_all_badges()
        self.assertTrue(self.is_pro(self.org))

    def test_the_cost_does_not_follow_the_number_of_accounts(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        with CaptureQueriesContext(connection, ) as one:
            sync_all_badges()
        self.grant(self.p1, "player_pro")
        self.grant(self.p2, "player_pro")
        with CaptureQueriesContext(connection) as three_people:
            sync_all_badges()
        self.grant(self.p3, "player_pro")
        with CaptureQueriesContext(connection) as four_people:
            sync_all_badges()
        self.assertEqual(len(three_people), len(four_people))
        self.assertLessEqual(len(one), len(three_people))

    def test_the_beat_entry(self):
        from django.conf import settings

        entry = settings.CELERY_BEAT_SCHEDULE["billing.sync_badges"]
        self.assertEqual(entry["task"], sync_badges.name)
        self.assertEqual(entry["options"], {"expires": 3000})


class PayloadTests(BadgeTestBase):

    def setUp(self):
        super().setUp()
        type(self.p1).objects.filter(pk=self.p1.pk).update(is_pro=True)
        Organization.objects.filter(pk=self.org.pk).update(is_pro=True)
        self.p1.refresh_from_db()
        self.org.refresh_from_db()

    def test_every_payload_that_carries_it(self):
        for serializer, pro, plain in (
            (UserMiniSerializer, self.p1, self.p2),
            (UserFullSerializer, self.p1, self.p2),
            (PublicUserProfileSerializer, self.p1, self.p2),
            (ActorMiniSerializer, self.p1, self.p2),
        ):
            self.assertIs(serializer(pro).data["is_pro"], True, serializer.__name__)
            self.assertIs(serializer(plain).data["is_pro"], False, serializer.__name__)

        other = self.make_org("Other FC", "otherfc")
        for serializer in (
            OrganizationMiniSerializer,
            OrganizationFullSerializer,
            PublicOrganizationProfileSerializer,
            ActorMiniSerializer,
        ):
            self.assertIs(serializer(self.org).data["is_pro"], True, serializer.__name__)
            self.assertIs(serializer(other).data["is_pro"], False, serializer.__name__)

    def _post(self, **author):
        return Post.objects.create(content="Match day", **author)

    def test_the_author_of_a_post(self):
        self._post(author_user=self.p1)
        self._post(author_org=self.org)
        self._post(author_user=self.p3)
        self.client.force_authenticate(user=self.p2)
        posts = self.client.get("/feed/list").data["data"]["results"]
        badges = {post["author"]["username"]: post["author"]["is_pro"] for post in posts}
        self.assertEqual(
            badges, {"asha": True, "brightacademy": True, "chen": False}
        )

    def test_the_feed_costs_the_same_and_reads_nothing_of_billings(self):
        self.client.force_authenticate(user=self.p2)

        def feed(count):
            Post.objects.all().delete()
            cache.clear()
            for _ in range(count):
                self._post(author_user=self.p1)
                self._post(author_org=self.org)
                self._post(author_user=self.p3)
            # Warm whatever the first call of a session caches.
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get("/feed/list")
            self.assertEqual(response.status_code, 200)
            return queries

        # Both pages hold at least 4 posts, so both carry the Promoted slot's
        # lookup (apps/boosts): a fixed cost, with no billing read while
        # nothing is boosted.
        few, many = feed(2), feed(4)
        self.assertEqual(len(few), len(many))
        for queries in (few, many):
            self.assertFalse(
                [q["sql"] for q in queries if "billing_" in q["sql"]]
            )

    def test_the_public_profiles_carry_it(self):
        self.client.force_authenticate(user=None)
        person = self.client.get("/public/profile/asha").data["data"]["profile"]
        self.assertIs(person["is_pro"], True)
