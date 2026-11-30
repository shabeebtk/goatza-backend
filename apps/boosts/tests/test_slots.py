"""
The Promoted slots: the feed, Recruitments' discover and the two Explore
listings. Organic results are IDENTICAL with and without active boosts, and
nothing else (search, applicant lists, profiles) ever carries one.
"""

import base64
import json
import uuid
from unittest.mock import patch

from django.core.cache import cache

from apps.accounts.models import User
from apps.boosts.services import boost_service
from apps.boosts.tests.base import BoostsTestBase
from apps.connections.models import Follow
from apps.feed.services.ranking_services import FeedRankingService


def body(response):
    return json.loads(json.dumps(response.data, default=str))


def no_jitter():
    return patch.object(
        FeedRankingService, "_jitter", staticmethod(lambda post_id, seed: 1.0)
    )


class FeedSlotTests(BoostsTestBase):

    def setUp(self):
        super().setUp()
        self.authors = []
        for index in range(5):
            author = self.person_at(f"followed{index}")
            Follow.objects.create(follower_user=self.p1, following_user=author)
            self.post(author, f"Followed post {index}")
            self.authors.append(author)

    def feed(self, user=None):
        with no_jitter():
            return self.api(user or self.p1, "get", "/feed/list")

    def test_one_promoted_item_at_position_three(self):
        boost = self.start("page", self.org)
        response = self.feed()
        self.assertEqual(response.status_code, 200, response.data)
        data = body(response)["data"]
        self.assertEqual(len(data["promoted"]), 1)
        promoted = data["promoted"][0]
        self.assertEqual(promoted["position"], 3)
        self.assertEqual(promoted["boost_id"], str(boost.pk))
        self.assertEqual(promoted["type"], "page")
        self.assertIs(promoted["promoted"], True)
        self.assertEqual(promoted["item"]["id"], str(self.org.pk))

    def test_never_on_a_page_of_fewer_than_four_posts(self):
        self.start("page", self.org)
        Follow.objects.filter(follower_user=self.p1).exclude(
            following_user__in=self.authors[:3]
        ).delete()
        from apps.posts.models import Post

        Post.objects.filter(author_user__in=self.authors[3:]).delete()
        data = body(self.feed())["data"]
        self.assertEqual(len(data["results"]), 3)
        self.assertEqual(data["promoted"], [])

    def test_never_a_post_already_on_the_page(self):
        from apps.posts.models import Post

        on_page = Post.objects.get(author_user=self.authors[0])
        self.start("post", on_page, by=self.authors[0])
        data = body(self.feed())["data"]
        self.assertIn(str(on_page.pk), [row["id"] for row in data["results"]])
        self.assertEqual(data["promoted"], [])

    def test_the_organic_page_is_identical_with_and_without_a_boost(self):
        boosted_post = self.post(self.p2, "Boosted")
        without = body(self.feed())["data"]
        cache.clear()
        self.start("page", self.org)
        self.start("post", boosted_post)
        with_boosts = body(self.feed())["data"]
        self.assertEqual(with_boosts["results"], without["results"])
        self.assertEqual(with_boosts["next_cursor"], without["next_cursor"])
        self.assertEqual(len(with_boosts["promoted"]), 1)
        self.assertEqual(without["promoted"], [])


class DiscoverSlotTests(BoostsTestBase):

    def discover(self, user=None, **params):
        return body(self.api(user or self.p1, "get", "/recruitments/discover", **params))["data"]

    def test_promoted_is_chosen_after_the_cache_and_never_cached(self):
        first = self.discover()
        self.assertEqual(first["promoted"], [])

        trial = self.trial(title="Boosted Trial")
        boost = self.start("trial", trial)

        second = self.discover()
        # The sections are the cached ones, from before the trial existed...
        for section in ("recommended", "closing_soon", "near_you", "new_this_week"):
            self.assertEqual(second.get(section), first.get(section))
        # ... and the promoted trial comes from after the cache.
        self.assertEqual([row["boost_id"] for row in second["promoted"]], [str(boost.pk)])
        self.assertEqual(second["promoted"][0]["item"]["id"], str(trial.pk))
        # Counted per serve (3 a day), so never stored with the sections.
        self.assertEqual(len(self.discover()["promoted"]), 1)
        self.assertEqual(len(self.discover()["promoted"]), 1)
        self.assertEqual(self.discover()["promoted"], [])

    def test_never_one_of_recommendeds_first_three(self):
        trial = self.trial(title="Boosted Trial")
        self.start("trial", trial)
        cache.clear()
        data = self.discover()
        self.assertIn(str(trial.pk), [row["id"] for row in data["recommended"][:3]])
        self.assertEqual(data["promoted"], [])

    def test_for_players_only(self):
        self.discover()           # cache the player's sections
        self.start("trial", self.trial())
        response = self.api(self.owner, "get", "/recruitments/discover", org=self.org)
        self.assertEqual(body(response)["data"]["promoted"], [])
        coach = self.person_at("discovercoach", role=User.Role.COACH)
        self.assertEqual(self.discover(coach)["promoted"], [])

    def test_the_sections_are_identical_with_and_without_a_boost(self):
        self.trial(title="Other Trial")
        boosted = self.trial(title="Boosted Trial")
        boost = self.start("trial", boosted)
        cache.clear()
        with_boost = self.discover()
        boost_service.cancel(self.club_actor(), boost.pk)
        cache.clear()
        without = self.discover()
        with_boost.pop("promoted")
        without.pop("promoted")
        self.assertEqual(with_boost, without)


class ExplorePlayersSlotTests(BoostsTestBase):

    def setUp(self):
        super().setUp()
        # Explore's raw rails leave out accounts you follow; following p2 keeps
        # the boosted profile out of the organic results.
        Follow.objects.create(follower_org=self.org, following_user=self.p2)

    def players(self, **params):
        response = self.api(self.owner, "get", "/feed/explore/players", org=self.org, **params)
        self.assertEqual(response.status_code, 200, response.data)
        return body(response)["data"]

    def test_up_to_two_promoted_profiles_on_the_first_page(self):
        boost = self.start("profile", self.p2)
        data = self.players()
        self.assertEqual([row["boost_id"] for row in data["promoted"]], [str(boost.pk)])
        self.assertEqual(data["promoted"][0]["type"], "profile")
        self.assertEqual(data["promoted"][0]["item"]["id"], str(self.p2.pk))
        self.assertNotIn(str(self.p2.pk), [row["id"] for row in data["results"]])

    def test_none_with_search_or_a_filter_or_past_the_first_page(self):
        self.start("profile", self.p2)
        self.assertEqual(self.players(search="a")["promoted"], [])
        self.assertEqual(self.players(sport_id=str(self.football.pk))["promoted"], [])
        self.assertEqual(self.players(lat="9.97", lng="76.28")["promoted"], [])
        cursor = base64.b64encode(f"nearby|0.0|{uuid.uuid4()}".encode()).decode()
        self.assertEqual(self.players(cursor=cursor)["promoted"], [])
        # The Explore page's rails ask with a mode and draw no promoted cards,
        # so they get none (a serve never shown would spend the caps).
        self.assertEqual(self.players(mode="nearby")["promoted"], [])
        self.assertEqual(len(self.players()["promoted"]), 1)

    def test_never_an_id_already_in_the_results(self):
        Follow.objects.all().delete()
        cache.clear()
        self.start("profile", self.p2)
        data = self.players()
        self.assertIn(str(self.p2.pk), [row["id"] for row in data["results"]])
        self.assertEqual(data["promoted"], [])

    def test_a_coachs_profile_is_not_on_the_players_rail(self):
        coach = self.person_at("rialcoach", role=User.Role.COACH)
        Follow.objects.create(follower_org=self.org, following_user=coach)
        self.start("profile", coach)
        self.assertEqual(self.players()["promoted"], [])

    def test_the_results_are_identical_with_and_without_a_boost(self):
        without = self.players()
        cache.clear()
        boost = self.start("profile", self.p2)
        with_boost = self.players()
        self.assertEqual(with_boost["results"], without["results"])
        self.assertEqual(len(with_boost["promoted"]), 1)
        boost_service.cancel(self.actor(self.p2), boost.pk)


class ExploreOrganizationsSlotTests(BoostsTestBase):

    def setUp(self):
        super().setUp()
        Follow.objects.create(follower_user=self.p1, following_org=self.org)

    def organizations(self, **params):
        response = self.api(self.p1, "get", "/feed/explore/organizations", **params)
        self.assertEqual(response.status_code, 200, response.data)
        return body(response)["data"]

    def test_a_promoted_page_on_the_first_unfiltered_page(self):
        boost = self.start("page", self.org)
        data = self.organizations()
        self.assertEqual([row["boost_id"] for row in data["promoted"]], [str(boost.pk)])
        self.assertEqual(data["promoted"][0]["item"]["id"], str(self.org.pk))
        self.assertEqual(data["promoted"][0]["item"]["city"], "Kochi")

    def test_types_is_which_list_this_is_and_a_search_is_none(self):
        self.start("page", self.org)
        # The clubs list never promotes an academy; the academies list does.
        self.assertEqual(self.organizations(types="club,team")["promoted"], [])
        self.assertEqual(len(self.organizations(types="academy")["promoted"]), 1)
        self.assertEqual(self.organizations(search="Bright")["promoted"], [])
        self.assertEqual(self.organizations(mode="popular")["promoted"], [])

    def test_the_results_are_identical_with_and_without_a_boost(self):
        self.make_org("Other Club", "otherclub")
        without = self.organizations()
        cache.clear()
        self.start("page", self.org)
        with_boost = self.organizations()
        self.assertEqual(with_boost["results"], without["results"])
        self.assertEqual(len(with_boost["promoted"]), 1)


class NeverElsewhereTests(BoostsTestBase):

    def test_search_applicant_lists_and_profiles_carry_no_promoted_items(self):
        post = self.post(self.p2, "Match day")
        self.start("post", post)
        self.start("profile", self.p3)
        trial = self.trial()
        self.start("trial", trial)
        self.apply(trial, self.p1)

        responses = [
            self.api(self.p1, "get", "/posts/search", q="Match"),
            self.api(self.p1, "get", f"/user/{self.p3.username}/details"),
            self.api(self.owner, "get", f"/recruitments/{trial.pk}/applications", org=self.org),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 200, response.data)
            self.assertNotIn('"promoted"', json.dumps(response.data, default=str))
