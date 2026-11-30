"""
Choosing what to promote (selectors/delivery.py): who qualifies, the caps,
the fail-closed cache, the pacing and the query ceiling.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import User
from apps.billing.selectors.catalog_selectors import get_catalog
from apps.boosts.days import boost_day
from apps.boosts.selectors import delivery
from apps.boosts.selectors.delivery import (
    PER_BOOST_DAILY_CAP,
    PROMOTED_DAILY_CAP,
    promoted_for,
)
from apps.boosts.services import boost_service
from apps.boosts.tests.base import BANGALORE, NEAR, THRISSUR, BoostsTestBase
from apps.moderation.models import Block
from apps.organization.models import OrganizationMember
from apps.sports.models import SportPosition
from utils.cache_keys import CacheKeys


class DeliveryTestBase(BoostsTestBase):

    def promoted(self, viewer, surface="feed", limit=1, **kwargs):
        actor = viewer if hasattr(viewer, "is_org") else self.actor(viewer)
        return promoted_for(actor, surface, limit=limit, **kwargs)

    def boosted_ids(self, viewer, surface="feed", limit=1, **kwargs):
        return [item["boost_id"] for item in self.promoted(viewer, surface, limit, **kwargs)]


class QualificationTests(DeliveryTestBase):

    def setUp(self):
        super().setUp()
        self.boosted_post = self.post(self.p2, "Match day")
        self.boost = self.start("post", self.boosted_post)

    def test_a_matching_viewer_gets_the_promoted_item_in_the_wrapper(self):
        items = self.promoted(self.p1)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["boost_id"], str(self.boost.pk))
        self.assertEqual(item["type"], "post")
        self.assertIs(item["promoted"], True)
        self.assertEqual(item["item"]["id"], str(self.boosted_post.pk))
        self.assertEqual(item["item"]["content"], "Match day")

    def test_the_viewer_kind_must_be_in_who(self):
        self.boost.audience = {**self.boost.audience, "who": "coaches_scouts"}
        self.boost.save(update_fields=["audience"])
        delivery.forget_candidates()
        self.assertEqual(self.promoted(self.p1), [])
        coach = self.person_at("nearcoach", role=User.Role.COACH)
        self.assertEqual(len(self.promoted(coach)), 1)

    def test_the_sport_must_match_unless_same_sport_is_off(self):
        cricketer = self.person_at("cricketer", sport=False)
        self.plays(cricketer, self.cricket)
        self.assertEqual(self.promoted(cricketer), [])

        self.boost.audience = {**self.boost.audience, "same_sport": False}
        self.boost.save(update_fields=["audience"])
        delivery.forget_candidates()
        self.assertEqual(len(self.promoted(cricketer)), 1)

    def test_the_viewer_must_be_inside_the_radius(self):
        far = self.person_at("thrissur", THRISSUR)
        very_far = self.person_at("bangalore", BANGALORE)
        self.assertEqual(self.promoted(far), [])
        self.assertEqual(self.promoted(very_far), [])

        self.boost.audience = {**self.boost.audience, "radius_km": 100}
        self.boost.save(update_fields=["audience"])
        delivery.forget_candidates()
        self.assertEqual(len(self.promoted(far)), 1)
        self.assertEqual(self.promoted(very_far), [])

    def test_no_viewer_centre_means_no_promoted_items_at_all(self):
        nowhere = self.person_at("nowhere", None)
        self.assertEqual(self.promoted(nowhere), [])

    def test_never_your_own(self):
        self.assertEqual(self.promoted(self.p2), [])

    def test_never_an_organization_you_belong_to(self):
        club_post = self.post(self.org, "Club news")
        self.boost_service_cancel(self.boost)
        self.start("post", club_post)
        # The coach is a member; acting as themselves they still don't see it.
        self.place(self.coach, NEAR)
        self.plays(self.coach)
        self.assertEqual(self.promoted(self.coach), [])
        # Neither does the club acting as itself.
        self.assertEqual(self.promoted(self.club_actor()), [])
        self.assertEqual(len(self.promoted(self.p1)), 1)

    def boost_service_cancel(self, boost):
        actor = self.actor(boost.user) if boost.user_id else self.club_actor()
        boost_service.cancel(actor, boost.pk)
        delivery.forget_candidates()

    def test_no_block_either_way(self):
        Block.objects.create(blocker_user=self.p1, blocked_user=self.p2)
        cache.clear()
        self.assertEqual(self.promoted(self.p1), [])

        Block.objects.all().delete()
        Block.objects.create(blocker_user=self.p2, blocked_user=self.p1)
        cache.clear()
        self.assertEqual(self.promoted(self.p1), [])

    def test_an_ineligible_target_is_not_shown(self):
        self.boosted_post.is_deleted = True
        self.boosted_post.save(update_fields=["is_deleted"])
        self.assertEqual(self.promoted(self.p1), [])

    def test_an_ended_boost_is_not_shown_even_from_the_cached_candidates(self):
        self.assertEqual(len(self.promoted(self.p1)), 1)   # caches the candidates
        self.boost.ends_at = self.boost.starts_at
        self.boost.save(update_fields=["ends_at"])
        cached = cache.get(CacheKeys.boosts_active())
        cached[0]["ends_at"] = self.boost.starts_at
        cache.set(CacheKeys.boosts_active(), cached, 60)
        self.assertEqual(self.promoted(self.p1), [])

    def test_nothing_while_boosts_are_closed(self):
        self.switch(boosts_open=False)
        self.assertEqual(self.promoted(self.p1), [])

    def test_exclude_ids_keep_a_target_off_the_slot(self):
        self.assertEqual(
            self.promoted(self.p1, exclude_ids=[self.boosted_post.pk]), []
        )

    def test_the_surface_decides_the_types(self):
        self.assertEqual(self.promoted(self.p1, "discover"), [])
        self.assertEqual(self.promoted(self.p1, "explore_players"), [])
        self.assertEqual(self.promoted(self.p1, "explore_orgs"), [])


class TrialFitTests(DeliveryTestBase):

    def setUp(self):
        super().setUp()
        self.keeper = SportPosition.objects.create(
            sport=self.football, name="Goalkeeper"
        )

    def test_a_trial_that_fits_is_promoted_on_discover_and_the_feed(self):
        trial = self.trial()
        boost = self.start("trial", trial)
        self.assertEqual(self.boosted_ids(self.p1, "discover", 2), [str(boost.pk)])
        self.fresh()
        items = self.promoted(self.p1, "feed")
        self.assertEqual(items[0]["type"], "trial")
        self.assertEqual(items[0]["item"]["id"], str(trial.pk))
        self.assertEqual(items[0]["item"]["match_score"] > 0, True)

    def test_positions_that_rule_the_player_out(self):
        trial = self.trial(positions=[self.keeper])
        self.start("trial", trial)
        striker_player = self.person_at("striker9", sport=False)
        self.plays(striker_player, positions=[self.striker])
        self.assertEqual(self.promoted(striker_player, "discover", 2), [])
        # No positions on file: not ruled out.
        self.assertEqual(len(self.promoted(self.p1, "discover", 2)), 1)

    def test_not_after_applying(self):
        trial = self.trial()
        self.start("trial", trial)
        self.apply(trial, self.p1)
        self.assertEqual(self.promoted(self.p1, "discover", 2), [])

    def test_trials_go_to_players_only(self):
        trial = self.trial()
        self.start("trial", trial)
        coach = self.person_at("coachy", role=User.Role.COACH)
        self.assertEqual(self.promoted(coach), [])
        self.assertEqual(self.promoted(self.club_actor()), [])

    def test_a_player_outside_the_age_groups_is_not_shown(self):
        from apps.recruitments.models import RecruitmentAgeCategory

        trial = self.trial()
        RecruitmentAgeCategory.objects.create(
            recruitment=trial, display_order=0, title="U17",
            min_birth_year=2010, max_birth_year=2012,
        )
        self.start("trial", trial)
        # The players were born in 1995.
        self.assertEqual(self.promoted(self.p1, "discover", 2), [])


class CapsTests(DeliveryTestBase):

    def test_one_boost_at_most_three_times_a_day(self):
        self.start("post", self.post(self.p2))
        served = [len(self.promoted(self.p1)) for _ in range(PER_BOOST_DAILY_CAP + 2)]
        self.assertEqual(served, [1, 1, 1, 0, 0])

    def test_at_most_twelve_promoted_items_a_day(self):
        for index in range(5):
            self.start("post", self.post(self.p2, f"Post {index}"))
        total = sum(len(self.promoted(self.p1)) for _ in range(20))
        self.assertEqual(total, PROMOTED_DAILY_CAP)

    def test_the_counts_are_per_viewer(self):
        self.start("post", self.post(self.p2))
        for _ in range(PER_BOOST_DAILY_CAP):
            self.promoted(self.p1)
        self.assertEqual(self.promoted(self.p1), [])
        self.assertEqual(len(self.promoted(self.p3)), 1)

    def test_a_degraded_cache_serves_nothing(self):
        self.start("post", self.post(self.p2))
        with patch("apps.boosts.selectors.delivery.cache_is_degraded", return_value=True):
            self.assertEqual(self.promoted(self.p1), [])

    def test_a_count_that_cannot_be_written_serves_nothing(self):
        self.start("post", self.post(self.p2))
        with patch("apps.boosts.selectors.delivery._count_up", return_value=None):
            self.assertEqual(self.promoted(self.p1), [])

    def test_the_limit_caps_one_call(self):
        for index in range(3):
            self.start("post", self.post(self.p2, f"Post {index}"))
        self.assertEqual(len(self.promoted(self.p1, limit=2)), 2)


class PacingTests(DeliveryTestBase):

    def test_the_least_served_boost_relative_to_its_price_goes_first(self):
        first = self.start("post", self.post(self.p2, "One"))
        second = self.start("post", self.post(self.p3, "Two"))
        day = boost_day()
        cache.set(CacheKeys.boost_paced(str(first.pk), day), 50, 600)
        cache.set(CacheKeys.boost_paced(str(second.pk), day), 2, 600)
        self.assertEqual(self.boosted_ids(self.p1), [str(second.pk)])

        cache.set(CacheKeys.boost_paced(str(second.pk), day), 500, 600)
        self.assertEqual(self.boosted_ids(self.p1), [str(first.pk)])

    def test_what_was_paid_per_day_weighs_the_count(self):
        # 14 days for 175 = 12.5 a day; 3 days for 50 = 16.7 a day. Served
        # 10 times each, the 3-day boost is the further behind.
        slow = self.start("post", self.post(self.p2, "Slow"), days=14)
        fast = self.start("post", self.post(self.p3, "Fast"), days=3)
        day = boost_day()
        cache.set(CacheKeys.boost_paced(str(slow.pk), day), 10, 600)
        cache.set(CacheKeys.boost_paced(str(fast.pk), day), 10, 600)
        self.assertEqual(self.boosted_ids(self.p1), [str(fast.pk)])

    def test_serving_counts_toward_the_pacing(self):
        boost = self.start("post", self.post(self.p2))
        self.promoted(self.p1)
        self.promoted(self.p3)
        self.assertEqual(cache.get(CacheKeys.boost_paced(str(boost.pk), boost_day())), 2)


class QueryCeilingTests(DeliveryTestBase):

    CEILING = 15

    def _queries(self, viewer):
        get_catalog()
        delivery.forget_candidates()
        with CaptureQueriesContext(connection) as queries:
            items = self.promoted(viewer)
        self.assertEqual(len(items), 1)
        return len(queries)

    def test_a_handful_of_queries_whatever_the_number_of_boosts(self):
        self.start("post", self.post(self.p2, "First"))
        one = self._queries(self.p1)
        for index in range(7):
            author = self.person_at(f"author{index}")
            self.start("post", self.post(author, f"Post {index}"))
        many = self._queries(self.p3)
        self.assertLessEqual(one, self.CEILING)
        self.assertLessEqual(many, self.CEILING)
        self.assertLessEqual(many, one + 1)

    def test_nothing_to_promote_costs_almost_nothing(self):
        get_catalog()
        self.promoted(self.p1)     # the empty candidates entry
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.promoted(self.p1), [])
        self.assertEqual(len(queries), 0)
