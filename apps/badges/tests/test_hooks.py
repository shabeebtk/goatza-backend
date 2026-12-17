import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.badges.models import UserBadge
from apps.badges.services import badge_service
from apps.badges.tests.base import BadgesTestBase
from apps.matches.models import MatchEntry
from apps.matches.services.match_services import MatchService
from apps.training.models import TrainingSession
from apps.training.tests.base import session_url
from core.actor import Actor


class SessionHookTests(BadgesTestBase):

    def test_a_new_session_answers_new_badges(self):
        body = self.session_body(self.squat_sets())
        response = self.client.post(session_url(), body, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        new_badges = response.data["data"]["new_badges"]
        self.assertEqual([badge["key"] for badge in new_badges], ["first_session"])
        self.assertEqual(
            set(new_badges[0]),
            {"key", "name", "description", "icon", "area", "tier", "threshold",
             "unit", "unit_singular"},
        )
        self.assertEqual(new_badges[0]["tier"], "bronze")

        again = self.client.post(session_url(), body, format="json")
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["data"]["new_badges"], [])
        self.assertEqual(UserBadge.objects.filter(user=self.player).count(), 1)

    def test_a_patch_can_earn_hours_in(self):
        # Started 11 h ago: lengthening it to 10 h must still end in the past,
        # or the edit is refused ("The end can't be in the future.").
        started = timezone.now() - datetime.timedelta(hours=11)
        saved = self.logged(
            self.squat_sets(), minutes=9 * 60 + 30, started_at=started
        )  # 9.5 h: 9 whole hours
        self.assertNotIn("hours", [badge["key"] for badge in saved["new_badges"]])
        response = self.client.patch(
            session_url(saved["session"]["id"]), {"duration_seconds": 10 * 3600}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        earned = {badge["key"]: badge for badge in response.data["data"]["new_badges"]}
        self.assertEqual(earned["hours"]["tier"], "bronze")
        self.assertEqual(earned["hours"]["threshold"], 10)
        self.assertEqual(self.row("hours").tier, "bronze")

    def test_a_patch_that_earns_nothing_answers_an_empty_list(self):
        saved = self.logged(self.squat_sets())
        response = self.client.patch(session_url(saved["session"]["id"]), {"name": "Legs"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["new_badges"], [])

    def test_a_delete_never_earns(self):
        saved = self.logged(self.squat_sets())
        with patch.object(badge_service.BadgeService, "evaluate_safely") as evaluate:
            response = self.client.post(session_url(saved["session"]["id"], "/delete"))
        self.assertEqual(response.status_code, 200, response.data)
        evaluate.assert_not_called()
        self.assertNotIn("new_badges", response.data["data"])

    def test_a_raising_counter_never_breaks_the_session_save(self):
        with patch.object(badge_service.counter_registry, "value", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.badges.services.badge_service", "ERROR"):
                response = self.log(self.squat_sets())
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["new_badges"], [])
        self.assertTrue(TrainingSession.objects.filter(user=self.player).exists())
        self.assertFalse(UserBadge.objects.exists())


class MatchHookTests(BadgesTestBase):

    def played(self, date):
        return MatchService.create_match(
            Actor(actor_type="user", user=self.player),
            sport=self.football.id, date=date, result=MatchEntry.Result.WIN, minutes_played=90,
        )

    def test_a_match_that_extends_the_streak_earns_on_a_roll_after_commit(self):
        monday = self.today - datetime.timedelta(days=self.today.weekday())
        # This week's session (straight into the table: no hook), then two
        # earlier match weeks: a 3-week run, short of "On a roll" (4).
        self.quick_session(local_date=monday)
        self.played(monday - datetime.timedelta(weeks=1))
        self.played(monday - datetime.timedelta(weeks=2))
        self.assertIsNone(self.row("streak"))

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.played(monday - datetime.timedelta(weeks=3))
        self.assertTrue(callbacks)

        row = self.row("streak")
        self.assertIsNotNone(row)
        self.assertEqual(row.tier, "bronze")
        # Only the streak's counter was evaluated: the session's badge waits.
        self.assertIsNone(self.row("first_session"))

    def test_the_match_hook_runs_only_after_commit(self):
        monday = self.today - datetime.timedelta(days=self.today.weekday())
        for weeks_back in (1, 2, 3):
            self.played(monday - datetime.timedelta(weeks=weeks_back))
        self.quick_session(local_date=monday)
        with patch.object(badge_service.BadgeService, "evaluate_safely") as evaluate:
            self.played(monday)
            evaluate.assert_not_called()  # nothing committed yet inside the test's transaction
