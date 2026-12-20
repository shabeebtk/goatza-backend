import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.accounts.models import User
from apps.badges import counters
from apps.badges.models import BadgeSettings, UserBadge
from apps.badges.throttles import BadgeWriteThrottle
from apps.badges.tests.base import BADGES, BadgesTestBase
from apps.moderation.models import Block
from apps.squads.tests.base import make_user

SEED_ORDER = [
    "first_session", "sessions", "hours", "streak", "bests", "explorer", "program_finisher",
    "ball_master", "sharpshooter",
    "matchday", "goal_getter", "playmaker", "hat_trick_hero", "the_wall", "star_player",
]


class MyBadgesTests(BadgesTestBase):

    def test_values_next_progress_and_new(self):
        self.logged(self.squat_sets())
        self.logged(self.squat_sets())
        data = self.me()

        self.assertTrue(data["show_on_profile"])
        self.assertEqual(data["areas"], [{"key": "training", "label": "Training"},
                                         {"key": "matches", "label": "Matches"}])
        self.assertEqual(data["earned"], 1)
        self.assertEqual(data["total"], len(SEED_ORDER))

        first = self.view_of(data, "first_session")
        self.assertEqual(first["tier"], "bronze")
        self.assertIsNone(first["next"])
        self.assertEqual(first["progress"], 1)
        self.assertTrue(first["new"])
        self.assertIsNotNone(first["earned_at"])
        self.assertEqual(first["tiers"][0]["tier"], "bronze")
        self.assertEqual(first["tiers"][0]["earned_at"], first["earned_at"])

        sessions = self.view_of(data, "sessions")
        self.assertIsNone(sessions["tier"])
        self.assertIsNone(sessions["earned_at"])
        self.assertEqual(sessions["value"], 2)
        self.assertEqual(sessions["next"], {"tier": "bronze", "threshold": 10})
        self.assertEqual(sessions["progress"], 0.2)
        self.assertFalse(sessions["new"])
        self.assertEqual(
            [(tier["tier"], tier["threshold"], tier["earned_at"]) for tier in sessions["tiers"]],
            [("bronze", 10, None), ("silver", 50, None), ("gold", 150, None)],
        )
        self.assertEqual(sessions["unit"], "sessions")
        self.assertEqual(sessions["unit_singular"], "session")
        self.assertEqual(sessions["area"], "training")

    def test_next_is_the_tier_above_the_earned_one(self):
        self.make_badge("ladder", "training_sessions", {"bronze": 1, "silver": 4})
        self.logged(self.squat_sets())
        self.logged(self.squat_sets())
        ladder = self.view_of(self.me(), "ladder")
        self.assertEqual(ladder["tier"], "bronze")
        self.assertEqual(ladder["next"], {"tier": "silver", "threshold": 4})
        self.assertEqual(ladder["progress"], 0.5)

    def test_the_value_is_live_and_the_read_never_evaluates(self):
        self.quick_session()  # no hook: nothing evaluated
        first = self.view_of(self.me(), "first_session")
        self.assertEqual(first["value"], 1)
        self.assertIsNone(first["tier"])
        self.assertEqual(first["progress"], 1)
        self.assertFalse(UserBadge.objects.exists())

    def test_by_area_then_order(self):
        self.assertEqual([badge["key"] for badge in self.me()["badges"]], SEED_ORDER)

    def test_badges_follow_the_players_sports(self):
        cricketer = self.make_player("ravi", sport=self.cricket)
        self.auth(cricketer)
        keys = [badge["key"] for badge in self.me()["badges"]]
        self.assertNotIn("ball_master", keys)
        self.assertNotIn("sharpshooter", keys)
        self.assertNotIn("goal_getter", keys)
        self.assertIn("matchday", keys)
        self.assertIn("sessions", keys)

    def test_one_query_per_distinct_counter(self):
        self.make_badge("also_sessions", "training_sessions", {"bronze": 3})
        with patch.object(counters, "value", wraps=counters.value) as value:
            self.me()
        counted = [(call.args[1], call.args[2]) for call in value.call_args_list]
        self.assertEqual(len(counted), len(set(counted)))

    def test_an_org_actor_and_a_coach_are_refused(self):
        coach = make_user("coach_m", role=User.Role.COACH)
        self.auth(coach)
        self.assert_error(self.client.get(f"{BADGES}/me"), 403, "players_only")
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        self.assert_error(self.client.get(f"{BADGES}/me"), 403, "switch_to_personal")


class SeenTests(BadgesTestBase):

    def setUp(self):
        super().setUp()
        self.make_badge("extra", "training_sessions", {"bronze": 1})
        self.logged(self.squat_sets())  # first_session + extra, both new

    def test_all_unseen_rows(self):
        response = self.client.post(f"{BADGES}/seen", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {"seen": 2})
        self.assertFalse(any(badge["new"] for badge in self.me()["badges"]))
        again = self.client.post(f"{BADGES}/seen", {}, format="json")
        self.assertEqual(again.data["data"], {"seen": 0})

    def test_only_the_keys_given_and_unknown_keys_are_ignored(self):
        response = self.client.post(
            f"{BADGES}/seen", {"keys": ["extra", "no_such_badge"]}, format="json"
        )
        self.assertEqual(response.data["data"], {"seen": 1})
        data = self.me()
        self.assertFalse(self.view_of(data, "extra")["new"])
        self.assertTrue(self.view_of(data, "first_session")["new"])

    def test_keys_must_be_a_list_of_strings(self):
        self.assert_error(
            self.client.post(f"{BADGES}/seen", {"keys": "extra"}, format="json"),
            400, "invalid", "keys",
        )
        self.assert_error(
            self.client.post(f"{BADGES}/seen", {"keys": [1]}, format="json"),
            400, "invalid", "keys",
        )

    def test_writes_are_throttled(self):
        with patch.object(BadgeWriteThrottle, "get_rate", return_value="2/hour"):
            for _ in range(2):
                self.client.post(f"{BADGES}/seen", {}, format="json")
            response = self.client.post(f"{BADGES}/seen", {}, format="json")
            self.assert_error(response, 429, "throttled")
            self.assertIn("retry_after", response.data["data"])
            self.assertEqual(self.client.get(f"{BADGES}/me").status_code, 200)  # reads aren't


class SettingsTests(BadgesTestBase):

    def test_no_row_reads_as_shown_and_the_first_patch_creates_it(self):
        response = self.client.get(f"{BADGES}/settings")
        self.assertEqual(response.data["data"], {"show_on_profile": True})
        self.assertFalse(BadgeSettings.objects.exists())

        response = self.client.patch(f"{BADGES}/settings", {"show_on_profile": False}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {"show_on_profile": False})
        self.assertFalse(BadgeSettings.objects.get(user=self.player).show_on_profile)
        self.assertFalse(self.client.get(f"{BADGES}/settings").data["data"]["show_on_profile"])
        self.assertFalse(self.me()["show_on_profile"])

    def test_validation(self):
        self.assert_error(
            self.client.patch(f"{BADGES}/settings", {"show_on_profile": "no"}, format="json"),
            400, "invalid", "show_on_profile",
        )
        self.assert_error(
            self.client.patch(f"{BADGES}/settings", {"theme": "dark"}, format="json"),
            400, "invalid", "theme",
        )
        self.assertFalse(BadgeSettings.objects.exists())


class ProfileReadTests(BadgesTestBase):

    def url(self, username="asha"):
        return f"{BADGES}/user/{username}"

    def earn(self, key, tier, when, user=None):
        from apps.badges.models import Badge

        stamp = when.isoformat()
        return UserBadge.objects.create(
            user=user or self.player, badge=Badge.objects.get(key=key), tier=tier,
            tiers_earned={tier: stamp}, earned_at=when, upgraded_at=when,
        )

    def test_every_refusal_is_the_same_404(self):
        self.logged(self.squat_sets())
        viewer = self.make_player("ben")
        make_user("coach_c", role=User.Role.COACH)
        self.auth(viewer)
        self.assertEqual(self.client.get(self.url()).status_code, 200)

        refusals = []
        refusals.append(self.client.get(self.url("nobody_here")))
        refusals.append(self.client.get(self.url("coach_c")))  # not a player

        block = Block.objects.create(blocker_user=self.player, blocked_user=viewer)
        refusals.append(self.client.get(self.url()))
        block.delete()
        block = Block.objects.create(blocker_user=viewer, blocked_user=self.player)
        refusals.append(self.client.get(self.url()))
        block.delete()

        BadgeSettings.objects.create(user=self.player, show_on_profile=False)
        refusals.append(self.client.get(self.url()))  # hidden
        BadgeSettings.objects.filter(user=self.player).update(show_on_profile=True)

        User.objects.filter(pk=self.player.pk).update(deletion_requested_at=timezone.now())
        refusals.append(self.client.get(self.url()))
        User.objects.filter(pk=self.player.pk).update(deletion_requested_at=None, is_active=False)
        refusals.append(self.client.get(self.url()))

        first = refusals[0]
        for response in refusals:
            self.assert_error(response, 404, "not_found")
            self.assertEqual(response.data, first.data)

    def test_the_owner_sees_their_hidden_badges(self):
        self.logged(self.squat_sets())
        BadgeSettings.objects.create(user=self.player, show_on_profile=False)
        data = self.client.get(self.url()).data["data"]
        self.assertTrue(data["is_owner"])
        self.assertFalse(data["shown"])
        self.assertEqual(data["earned"], 1)
        self.assertEqual(data["badges"][0]["key"], "first_session")

    def test_no_earned_badges_is_an_empty_list(self):
        viewer = self.make_player("ben")
        self.auth(viewer)
        data = self.client.get(self.url()).data["data"]
        self.assertEqual(data, {"username": "asha", "is_owner": False, "shown": True,
                                "earned": 0, "badges": []})

    def test_gold_first_then_silver_then_bronze_then_newest(self):
        now = timezone.now()
        self.earn("first_session", "bronze", now - datetime.timedelta(days=9))
        self.earn("sessions", "silver", now - datetime.timedelta(days=5))
        self.earn("hours", "bronze", now - datetime.timedelta(days=1))
        self.earn("streak", "gold", now - datetime.timedelta(days=30))
        self.earn("bests", "silver", now - datetime.timedelta(days=2))
        viewer = self.make_player("ben")
        self.auth(viewer)
        data = self.client.get(self.url()).data["data"]
        self.assertEqual(
            [(badge["key"], badge["tier"]) for badge in data["badges"]],
            [("streak", "gold"), ("bests", "silver"), ("sessions", "silver"),
             ("hours", "bronze"), ("first_session", "bronze")],
        )
        self.assertEqual(data["earned"], 5)
        self.assertEqual(
            set(data["badges"][0]),
            {"key", "name", "description", "icon", "area", "tier", "earned_at"},
        )

    def test_any_signed_in_actor_reads_shown_badges(self):
        self.logged(self.squat_sets())
        coach = make_user("coach_d", role=User.Role.COACH)
        org, _ = self.make_org(coach)
        self.auth(coach, org=org)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["data"]["is_owner"])
        self.assertEqual(response.data["data"]["earned"], 1)
