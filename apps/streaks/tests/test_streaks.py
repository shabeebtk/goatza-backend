import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from apps.matches.models import MatchDiarySettings, MatchEntry
from apps.matches.services.match_services import MatchService
from apps.streaks.models import ActivityStreak
from apps.streaks.services.streak_service import StreakService
from apps.training.models import TrainingSession
from apps.training.tests.base import TrainingTestBase
from core.actor import Actor


def week(day):
    return StreakService.iso_week(day)


class WeekArithmeticTests(SimpleTestCase):

    def setUp(self):
        self.today = datetime.date(2026, 12, 2)  # a Wednesday
        self.monday = datetime.date(2026, 11, 30)

    def weeks(self, *weeks_back):
        return {week(self.monday - datetime.timedelta(weeks=n)) for n in weeks_back}

    def test_the_grace_week(self):
        self.assertEqual(StreakService.current_streak(self.weeks(0, 1, 2), self.today), 3)
        self.assertEqual(StreakService.current_streak(self.weeks(1, 2), self.today), 2)  # grace
        self.assertEqual(StreakService.current_streak(self.weeks(2, 3), self.today), 0)
        self.assertEqual(StreakService.current_streak(set(), self.today), 0)

    def test_longest_and_the_year_boundary(self):
        self.assertEqual(StreakService.longest_streak(self.weeks(0, 1, 5, 6, 7)), 3)
        # ISO 2026-W53 → 2027-W01 are consecutive
        weeks = {week(datetime.date(2026, 12, 28)), week(datetime.date(2027, 1, 4))}
        self.assertEqual(StreakService.longest_streak(weeks), 2)
        self.assertEqual(StreakService.current_streak(weeks, datetime.date(2027, 1, 5)), 2)

    def test_effective_current_goes_stale(self):
        row = ActivityStreak(current_weeks=5, last_active_week=self.monday - datetime.timedelta(weeks=1))
        self.assertEqual(StreakService.effective_current(row, self.today), 5)
        self.assertTrue(StreakService.at_risk(row, self.today))
        row.last_active_week = self.monday - datetime.timedelta(weeks=2)
        self.assertEqual(StreakService.effective_current(row, self.today), 0)
        self.assertFalse(StreakService.at_risk(row, self.today))
        self.assertEqual(StreakService.effective_current(None, self.today), 0)


class RecomputeTests(TrainingTestBase):

    def setUp(self):
        super().setUp()
        self.actor = Actor("user", user=self.player)
        self.monday = self.today - datetime.timedelta(days=self.today.weekday())

    def match_on(self, day):
        return MatchService.create_match(
            self.actor, sport=self.football, date=day, result=MatchEntry.Result.WIN,
            minutes_played=90,
        )

    def test_matches_and_training_make_one_streak(self):
        self.match_on(self.monday - datetime.timedelta(weeks=2))
        self.logged([(self.squats, [{"reps": 10}])],
                    local_date=self.monday - datetime.timedelta(weeks=1))
        self.logged([(self.squats, [{"reps": 10}])], local_date=self.monday)

        streak = ActivityStreak.objects.get(user=self.player)
        self.assertEqual(streak.current_weeks, 3)
        self.assertEqual(streak.longest_weeks, 3)
        self.assertEqual(streak.total_active_weeks, 3)
        self.assertEqual(streak.last_active_week, self.monday)

        # the diary mirrors the one streak
        diary = MatchDiarySettings.objects.get(user=self.player)
        self.assertEqual((diary.current_streak_weeks, diary.longest_streak_weeks), (3, 3))

    def test_a_deleted_session_or_a_scheduled_match_does_not_count(self):
        session_id = self.logged([(self.squats, [{"reps": 10}])])["session"]["id"]
        TrainingSession.objects.filter(id=session_id).update(is_deleted=True)
        MatchService.create_match(self.actor, sport=self.football,
                                  date=self.today + datetime.timedelta(days=3),
                                  status=MatchEntry.Status.SCHEDULED)
        self.assertEqual(StreakService.recompute(self.player).current_weeks, 0)

    def test_today_follows_the_training_timezone(self):
        self.settings_for(timezone="Pacific/Kiritimati")  # UTC+14
        with patch("apps.streaks.services.streak_service.timezone.now",
                   return_value=datetime.datetime(2026, 12, 6, 23, 0, tzinfo=datetime.timezone.utc)):
            # Sunday 23:00 UTC is already Monday in Kiritimati
            self.assertEqual(StreakService.today_for(self.player), datetime.date(2026, 12, 7))

    def test_the_week_summary_and_payload(self):
        self.logged([(self.squats, [{"reps": 10}])], local_date=self.monday)
        self.match_on(self.monday)
        payload = StreakService.payload(self.player, today=self.monday)
        self.assertEqual(payload["current_weeks"], 1)
        self.assertFalse(payload["at_risk"])
        self.assertEqual(payload["week"]["sessions"], 1)
        self.assertEqual(payload["week"]["matches"], 1)
        self.assertEqual(payload["week"]["goal"], 3)
        self.assertEqual(len(payload["week"]["days"]), 7)
        self.assertEqual(payload["week"]["days"][0], {
            "date": self.monday.isoformat(), "training": 1, "matches": 1,
        })

    def test_streaks_me_never_writes(self):
        response = self.client.get("/streaks/me")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(ActivityStreak.objects.filter(user=self.player).exists())

    def test_the_diary_shows_the_effective_value(self):
        self.match_on(self.monday - datetime.timedelta(weeks=1))
        ActivityStreak.objects.filter(user=self.player).update(
            last_active_week=self.monday - datetime.timedelta(weeks=4)
        )
        current, _ = StreakService.effective_values(self.player, 9, 9)
        self.assertEqual(current, 0)
        other = self.make_player("ben")  # no row: the diary's stored numbers
        self.assertEqual(StreakService.effective_values(other, 4, 6), (4, 6))


class RecomputeCommandTests(TrainingTestBase):

    def test_recomputes_everyone_with_activity_and_dry_run_writes_nothing(self):
        self.logged([(self.squats, [{"reps": 10}])])
        ActivityStreak.objects.all().delete()

        out = StringIO()
        call_command("recompute_activity_streaks", "--dry-run", stdout=out)
        self.assertIn("Would recompute 1", out.getvalue())
        self.assertFalse(ActivityStreak.objects.exists())

        call_command("recompute_activity_streaks", stdout=StringIO())
        self.assertEqual(ActivityStreak.objects.get(user=self.player).current_weeks, 1)

        call_command("recompute_activity_streaks", "--user-id", str(self.player.id), stdout=StringIO())
        self.assertEqual(ActivityStreak.objects.count(), 1)
