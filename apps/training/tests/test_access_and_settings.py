import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import FeatureKey
from apps.squads.tests.base import make_user
from apps.training.models import TrainingSettings
from apps.training.services.settings_service import next_reminder_at
from apps.training.throttles import TrainingWriteThrottle
from apps.training.tests.base import BASE, TrainingTestBase


class WhoMayTrainTests(TrainingTestBase):

    def test_anonymous_is_refused(self):
        self.client.force_authenticate(None)
        self.client.credentials()
        response = self.client.get(f"{BASE}/catalog")
        self.assertIn(response.status_code, (401, 403))

    def test_an_org_actor_is_told_to_switch_to_personal(self):
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        for path in ("catalog", "home", "settings", "exercises", "routines", "sessions", "bests"):
            response = self.client.get(f"{BASE}/{path}")
            self.assert_error(response, 403, "switch_to_personal")
        self.assertEqual(
            response.data["data"]["errors"]["non_field_errors"],
            "Switch to your personal account to train.",
        )

    def test_a_coach_scout_or_org_user_is_players_only(self):
        for role in (User.Role.COACH, User.Role.SCOUT, User.Role.ORG_USER):
            person = make_user(f"person_{role}", role=role)
            self.auth(person)
            response = self.client.get(f"{BASE}/catalog")
            self.assert_error(response, 403, "players_only")
            response = self.client.post(f"{BASE}/routines", {"name": "x"}, format="json")
            self.assert_error(response, 403, "players_only")

    def test_streaks_me_is_any_person_but_not_an_org(self):
        coach = make_user("coachy", role=User.Role.COACH)
        self.auth(coach)
        response = self.client.get("/streaks/me")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["current_weeks"], 0)

        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        self.assert_error(self.client.get("/streaks/me"), 403, "switch_to_personal")


class CatalogAndHomeTests(TrainingTestBase):

    def test_catalog_carries_the_vocabulary_and_the_limits(self):
        response = self.client.get(f"{BASE}/catalog")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        category_keys = {row["key"] for row in data["categories"]}
        self.assertIn("ball_mastery", category_keys)
        self.assertIn("strength", category_keys)
        self.assertTrue(data["measures"])
        self.assertIsNone(data["limits"]["routines"]["limit"])  # plans off: open
        self.assertEqual(data["limits"]["routines"]["used"], 0)
        self.assertIsNone(data["limits"]["history_days"])
        self.assertTrue(data["pro"]["library"])
        self.assertTrue(data["pro"]["card_designs"])

    def test_catalog_follows_the_plan_once_live(self):
        self.go_live()
        data = self.client.get(f"{BASE}/catalog").data["data"]
        self.assertEqual(data["limits"]["routines"]["limit"], 3)
        self.assertEqual(data["limits"]["history_days"], 90)
        self.assertFalse(data["pro"]["library"])
        self.assertFalse(data["pro"]["card_designs"])

        self.grant(self.player, "player_pro")
        data = self.client.get(f"{BASE}/catalog").data["data"]
        self.assertIsNone(data["limits"]["routines"]["limit"])
        self.assertIsNone(data["limits"]["history_days"])
        self.assertTrue(data["pro"]["library"])

    def test_home_never_creates_settings(self):
        response = self.client.get(f"{BASE}/home")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertFalse(data["onboarded"])
        for key in ("streak", "recent", "mine", "suggested"):
            self.assertIn(key, data)
        self.assertFalse(TrainingSettings.objects.filter(user=self.player).exists())

    def test_home_lists_recent_sessions(self):
        self.logged([(self.squats, [{"reps": 10}])])
        data = self.client.get(f"{BASE}/home").data["data"]
        self.assertEqual(len(data["recent"]), 1)
        self.assertEqual(data["streak"]["current_weeks"], 1)


class SettingsTests(TrainingTestBase):

    def test_get_creates_the_row_with_defaults(self):
        response = self.client.get(f"{BASE}/settings")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["weekly_goal"], 3)
        self.assertEqual(data["reminder_days"], [0, 2, 4])
        self.assertEqual(data["reminder_time"], "18:00")
        self.assertEqual(data["timezone"], "Asia/Kolkata")
        self.assertFalse(data["onboarded"])
        self.assertTrue(TrainingSettings.objects.filter(user=self.player).exists())

    def test_patch_any_subset_and_onboard_once(self):
        response = self.client.patch(
            f"{BASE}/settings",
            {"weekly_goal": 4, "units_weight": "lb", "onboarded": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["weekly_goal"], 4)
        self.assertEqual(data["units_weight"], "lb")
        self.assertTrue(data["onboarded"])
        first = TrainingSettings.objects.get(user=self.player).onboarded_at

        self.client.patch(f"{BASE}/settings", {"onboarded": True}, format="json")
        self.assertEqual(TrainingSettings.objects.get(user=self.player).onboarded_at, first)

    def test_bad_values_name_their_field(self):
        for body, field in (
            ({"weekly_goal": 0}, "weekly_goal"),
            ({"units_weight": "stone"}, "units_weight"),
            ({"timezone": "Mars/Base"}, "timezone"),
            ({"reminder_time": "25:00"}, "reminder_time"),
            ({"reminder_days": [7]}, "reminder_days"),
            ({"nonsense": 1}, "nonsense"),
        ):
            response = self.client.patch(f"{BASE}/settings", body, format="json")
            self.assert_error(response, 400, "invalid", field)

    def test_reminder_keys_recompute_the_next_reminder(self):
        self.client.patch(
            f"{BASE}/settings",
            {"reminders_enabled": True, "reminder_days": [0, 1, 2, 3, 4, 5, 6],
             "reminder_time": "07:30"},
            format="json",
        )
        settings = TrainingSettings.objects.get(user=self.player)
        self.assertIsNotNone(settings.next_reminder_at)
        self.assertGreater(settings.next_reminder_at, timezone.now())

        self.client.patch(f"{BASE}/settings", {"reminders_enabled": False}, format="json")
        self.assertIsNone(TrainingSettings.objects.get(user=self.player).next_reminder_at)

    def test_next_reminder_is_strictly_after_now_in_local_time(self):
        settings = TrainingSettings(
            user=self.player, reminders_enabled=True, reminder_days=[0],  # Monday
            reminder_time=datetime.time(18, 0), timezone="Asia/Kolkata",
        )
        # Monday 2026-11-30 18:00 IST = 12:30 UTC, exactly: the next one is a week on.
        now = datetime.datetime(2026, 11, 30, 12, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(
            next_reminder_at(settings, now),
            datetime.datetime(2026, 12, 7, 12, 30, tzinfo=datetime.timezone.utc),
        )
        earlier = now - datetime.timedelta(minutes=1)
        self.assertEqual(next_reminder_at(settings, earlier), now)

    def test_writes_are_throttled_with_the_training_envelope(self):
        with patch.object(TrainingWriteThrottle, "get_rate", return_value="2/hour"):
            for _ in range(2):
                self.client.patch(f"{BASE}/settings", {"weekly_goal": 3}, format="json")
            response = self.client.patch(f"{BASE}/settings", {"weekly_goal": 3}, format="json")
            self.assert_error(response, 429, "throttled")
            self.assertIn("retry_after", response.data["data"])
            # reads are never counted
            self.assertEqual(self.client.get(f"{BASE}/settings").status_code, 200)


class FeatureCatalogTests(TrainingTestBase):

    def test_the_four_training_features_are_seeded(self):
        from apps.billing.models import Feature
        for key in (
            FeatureKey.PERSON_TRAINING_ROUTINES,
            FeatureKey.PERSON_TRAINING_HISTORY_DAYS,
            FeatureKey.PERSON_TRAINING_PRO_LIBRARY,
            FeatureKey.PERSON_TRAINING_CARD_DESIGNS,
        ):
            self.assertTrue(Feature.objects.filter(key=str(key), audience="person").exists(), key)

    def test_training_is_a_reserved_handle(self):
        from utils.validations import validate_username_format
        with self.assertRaises(ValueError):
            validate_username_format("training")
