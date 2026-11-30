"""Who may use scouting, adding a player, and the limits."""

import threading
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.errors import PlanLimitReached
from apps.billing.tests.base import PlansMixin
from apps.scouting.models import Watchlist, WatchlistEntry
from apps.scouting.services.watchlist_service import WatchlistService
from apps.scouting.tests.base import (
    K,
    MEDIA,
    PLAN_LIMIT_MESSAGE,
    ScoutingFixtures,
    ScoutingTestBase,
    make_user,
)
from core.actor import Actor


class WhoTests(ScoutingTestBase):

    def test_a_coach_and_a_scout_may_use_it(self):
        for user in (self.coach, self.scout):
            response = self.get(user, "overview")
            self.assertEqual(response.status_code, 200, response.data)

    def test_a_player_and_an_org_user_are_not_scouts(self):
        org_user = make_user("ollie_org", role=User.Role.ORG_USER)
        for user in (self.p1, org_user):
            for response in (
                self.get(user, "overview"),
                self.add(self.p2, user=user),
                self.get(user, f"players/{self.p2.username}"),
            ):
                self.assert_error(response, "not_a_scout", 403)
                self.assertEqual(
                    response.data["message"], "Scouting tools are for coaches and scouts."
                )
        self.assertFalse(WatchlistEntry.objects.exists())

    def test_an_org_actor_is_told_to_switch(self):
        org = self.make_org(self.scout)
        for method, path, data in (
            ("get", "overview", None),
            ("post", "entries", {"username": self.p1.username}),
            ("post", "lists", {"name": "Strikers"}),
        ):
            response = self.as_org(self.scout, org, method, path, data)
            self.assert_error(response, "switch_to_personal", 403)
        self.assertFalse(Watchlist.objects.exists())


class AddTests(ScoutingTestBase):

    def test_the_first_add_creates_the_default_list(self):
        self.assertFalse(Watchlist.objects.filter(owner=self.scout).exists())

        response = self.add(self.p1)

        self.assertEqual(response.status_code, 201, response.data)
        default = Watchlist.objects.get(owner=self.scout)
        self.assertTrue(default.is_default)
        self.assertEqual(default.name, "My watchlist")
        self.assertEqual(response.data["data"]["list_id"], str(default.id))
        self.assertEqual(response.data["data"]["player"]["username"], "asha")
        self.assertEqual(response.data["data"]["stage"], "watching")

    def test_the_username_is_read_case_insensitively(self):
        self.assertEqual(self.add("  ASHA ").status_code, 201)

    def test_a_repeat_is_idempotent(self):
        first = self.add(self.p1)
        second = self.add(self.p1)

        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["data"]["id"], first.data["data"]["id"])
        self.assertEqual(WatchlistEntry.objects.count(), 1)

    def test_every_miss_is_the_same_404(self):
        other_coach = make_user("otto_coach", role=User.Role.COACH)
        inactive = self.make_player("ina")
        User.objects.filter(id=inactive.id).update(is_active=False)
        leaving = self.make_player("leo")
        User.objects.filter(id=leaving.id).update(deletion_requested_at=timezone.now())
        i_blocked = self.make_player("ivy")
        self.block(self.scout, i_blocked)
        blocked_me = self.make_player("bo")
        self.block(blocked_me, self.scout)

        answers = []
        for target in (
            other_coach.username, self.scout.username, inactive.username,
            leaving.username, i_blocked.username, blocked_me.username,
            "nobody_here", "",
        ):
            response = self.add(target)
            self.assert_error(response, "not_found", 404)
            answers.append((response.data["message"], response.data["data"]["errors"]))

        self.assertEqual(len(set(map(str, answers))), 1)
        self.assertEqual(answers[0][0], "Player not found")
        self.assertFalse(WatchlistEntry.objects.exists())

    def test_another_owners_list_is_not_found(self):
        theirs = self.make_list("Theirs", owner=self.coach)
        self.pro()
        response = self.add(self.p1, list_id=theirs.id)
        self.assert_error(response, "not_found", 404)
        response = self.add(self.p1, list_id="not-a-uuid")
        self.assert_error(response, "not_found", 404)

    def test_a_non_default_list_needs_pro(self):
        self.free()
        strikers = self.make_list("Strikers")

        self.assert_needs_pro(self.add(self.p1, list_id=strikers.id))
        self.assertFalse(WatchlistEntry.objects.exists())

        # The default list, named explicitly, is still free.
        default = self.default_list()
        self.assertEqual(self.add(self.p1, list_id=default.id).status_code, 201)

    def test_pro_adds_to_any_list(self):
        self.pro()
        strikers = self.make_list("Strikers")
        response = self.add(self.p1, list_id=strikers.id)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["list_id"], str(strikers.id))
        # The same player on a second list is a second entry.
        self.assertEqual(self.add(self.p1).status_code, 201)
        self.assertEqual(WatchlistEntry.objects.filter(player=self.p1).count(), 2)


class LimitTests(ScoutingTestBase):

    def test_the_26th_on_free_is_the_plans_limit(self):
        self.free()
        self.bulk_entries(self.many_players(25))

        response = self.add(self.p1)

        self.assert_plan_limit(
            response, K.PERSON_WATCHLIST_PLAYERS, limit=25, used=25,
            plan="player_free", upgrade="player_pro", message=PLAN_LIMIT_MESSAGE,
        )
        self.assertFalse(WatchlistEntry.objects.filter(player=self.p1).exists())

    def test_the_25th_on_free_fits(self):
        self.free()
        self.bulk_entries(self.many_players(24))
        self.assertEqual(self.add(self.p1).status_code, 201)

    def test_every_list_counts(self):
        self.pro()
        strikers = self.make_list("Strikers")
        self.bulk_entries(self.many_players(20, "a"))
        self.bulk_entries(self.many_players(5, "b"), watchlist=strikers)
        self.assertEqual(self.add(self.p1).status_code, 201)

        # Pro ends (the grant is revoked): 26 entries, Free's 25.
        from apps.billing.models import PlanGrant

        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)
        response = self.add(self.p2)
        self.assert_plan_limit(
            response, K.PERSON_WATCHLIST_PLAYERS, limit=25, used=26,
            plan="player_free", upgrade="player_pro",
        )

    def test_while_plans_are_off_the_default_is_the_codes_own_cap(self):
        self.bulk_entries(self.many_players(25))
        response = self.add(self.p1)
        self.assert_error(response, "watchlist_full", 400)
        self.assertEqual(response.data["message"], "You can watch up to 25 players.")

    def test_pro_has_no_plan_limit_only_the_ceiling(self):
        self.pro()
        self.bulk_entries(self.many_players(30))
        self.assertEqual(self.add(self.p1).status_code, 201)

        # 1,000 entries: 20 players on each of 50 lists.
        WatchlistEntry.objects.filter(owner=self.scout).delete()
        players = self.many_players(20, "c")
        lists = [self.default_list()] + [
            Watchlist(owner=self.scout, name=f"List {index}", order=index)
            for index in range(1, 50)
        ]
        Watchlist.objects.bulk_create(lists[1:])
        WatchlistEntry.objects.bulk_create([
            WatchlistEntry(watchlist=watchlist, owner=self.scout, player=player)
            for watchlist in lists for player in players
        ])
        self.assertEqual(WatchlistEntry.objects.filter(owner=self.scout).count(), 1000)

        response = self.add(self.p2)
        self.assert_error(response, "watchlist_full", 400)
        self.assertEqual(response.data["message"], "You can watch up to 1,000 players.")

    def test_hidden_entries_still_count(self):
        self.free()
        self.bulk_entries(self.many_players(23))
        self.entry(self.p2)
        self.entry(self.p3)
        User.objects.filter(id=self.p2.id).update(is_active=False)
        self.block(self.scout, self.p3)

        overview = self.get(self.scout, "overview").data["data"]
        self.assertEqual(overview["total_players"], 23)

        response = self.add(self.p1)
        self.assert_plan_limit(
            response, K.PERSON_WATCHLIST_PLAYERS, limit=25, used=25,
            plan="player_free", upgrade="player_pro",
        )


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MEDIA_PUBLIC_BASE_URL=MEDIA,
)
class RacingAddsTests(ScoutingFixtures, PlansMixin, TransactionTestCase):
    """
    Two adds at 24 of 25, at the same moment, from two connections. The count
    is slowed down so that, without the owner's lock, both would see 24 and
    both would pass; with it, the second waits, counts 25 and is refused.
    """

    def setUp(self):
        super().setUp()
        self.make_scouting_world()
        self.switch(plans_live=True, pricing_visible=True)
        self.bulk_entries(self.many_players(24))

    def test_only_one_of_two_racing_adds_passes(self):
        original = entitlements.check_limit
        barrier = threading.Barrier(2)
        results = []

        def slow_check(*args, **kwargs):
            import time

            time.sleep(0.3)
            return original(*args, **kwargs)

        def run(player):
            try:
                actor = Actor(actor_type="user", user=User.objects.get(id=self.scout.id))
                barrier.wait(timeout=10)
                entry, created = WatchlistService.add(actor, {"username": player.username})
                results.append(("ok", created))
            except PlanLimitReached:
                results.append(("limit", None))
            except Exception as exc:  # pragma: no cover - surfaced below
                results.append(("error", repr(exc)))
            finally:
                connection.close()

        with patch.object(entitlements, "check_limit", side_effect=slow_check):
            threads = [
                threading.Thread(target=run, args=(player,))
                for player in (self.p1, self.p2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(sorted(kind for kind, _ in results), ["limit", "ok"], results)
        self.assertEqual(WatchlistEntry.objects.filter(owner=self.scout).count(), 25)
