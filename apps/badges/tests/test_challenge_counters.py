"""Windowed counters (``counters.value(..., start, end)``) and ``challenge_completed``."""

from django.utils import timezone

from apps.badges import counters
from apps.badges.counters import NotWindowable
from apps.badges.tests.challenges_base import ChallengesTestBase


class WindowedCounterTests(ChallengesTestBase):

    def windowed(self, key, start, end, param=""):
        return counters.value(self.player, key, param, self.day(start), self.day(end))

    def test_the_windowable_flags(self):
        self.assertEqual(
            {key for key, counter in counters.COUNTERS.items() if counter.windowable},
            {"training_sessions", "training_hours", "new_bests", "distinct_exercises",
             "category_count", "category_made", "matches_played", "match_goals",
             "match_assists", "hat_tricks", "clean_sheets", "player_of_match"},
        )
        for key in ("longest_streak_weeks", "programs_completed", "challenge_completed"):
            self.assertFalse(counters.COUNTERS[key].windowable, key)

    def test_training_sessions_inside_the_window_both_ends_included(self):
        self.sessions_on(-4, -3, -2, -1, 0)
        self.quick_session(local_date=self.day(-2), deleted=True)
        self.assertEqual(self.windowed("training_sessions", -3, -1), 3)
        self.assertEqual(self.windowed("training_sessions", -2, -2), 1)
        self.assertEqual(self.windowed("training_sessions", 1, 5), 0)

    def test_either_bound_may_be_none(self):
        self.sessions_on(-4, -3, -2, -1, 0)
        self.assertEqual(counters.value(self.player, "training_sessions", "", self.day(-1), None), 2)
        self.assertEqual(counters.value(self.player, "training_sessions", "", None, self.day(-3)), 2)
        self.assertEqual(counters.value(self.player, "training_sessions", "", None, None), 5)

    def test_training_hours_and_new_bests(self):
        self.quick_session(minutes=60, local_date=self.day(-3), pb_count=1)
        self.quick_session(minutes=90, local_date=self.day(-2), pb_count=2)
        self.quick_session(minutes=600, local_date=self.day(-6), pb_count=9)   # before
        self.quick_session(minutes=600, local_date=self.day(-2), pb_count=9, deleted=True)
        self.assertEqual(self.windowed("training_hours", -3, -2), 2)          # 150 min
        self.assertEqual(self.windowed("new_bests", -3, -2), 3)
        self.assertEqual(counters.value(self.player, "training_hours"), 12)   # all time: 750 min
        self.assertEqual(counters.value(self.player, "new_bests"), 12)

    def test_distinct_exercises_and_the_category_counters_on_local_dates(self):
        self.logged([(self.squats, [{"reps": 10}])], local_date=self.day(-3))
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 40}])], local_date=self.day(-2))
        self.logged([(self.shots, [{"made": 6, "attempts": 10}])], local_date=self.day(-1))
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 500}]),
                     (self.shots, [{"made": 9, "attempts": 10}])], local_date=self.day(0))
        gone = self.logged([(self.goblet, [{"reps": 8, "weight_kg": 10}]),
                            (self.toe_taps, [{"seconds": 30, "count": 900}])],
                           local_date=self.day(-2))
        self.client.post(f"/training/sessions/{gone['session']['id']}/delete")

        self.assertEqual(self.windowed("distinct_exercises", -2, -1), 2)  # toe taps, shots
        self.assertEqual(counters.value(self.player, "distinct_exercises"), 3)
        self.assertEqual(self.windowed("category_count", -2, -1, "ball_mastery"), 40)
        self.assertEqual(self.windowed("category_made", -2, -1, "shooting"), 6)
        self.assertEqual(self.windowed("category_made", -1, 0, "shooting"), 15)
        self.assertEqual(counters.value(self.player, "category_count", "ball_mastery"), 540)

    def test_the_window_is_the_local_date_not_the_utc_moment(self):
        # Started two hours ago but logged on the player's own yesterday: it
        # counts on yesterday, whatever its UTC moment.
        self.quick_session(local_date=self.day(-1))
        self.assertEqual(self.windowed("training_sessions", -1, -1), 1)
        self.assertEqual(self.windowed("training_sessions", 0, 0), 0)

    def test_a_window_on_a_counter_that_isnt_windowable_raises(self):
        for key, param in (("longest_streak_weeks", ""), ("programs_completed", ""),
                           ("challenge_completed", "kickoff")):
            with self.assertRaises(NotWindowable):
                counters.value(self.player, key, param, self.day(-1), None)
            with self.assertRaises(ValueError):
                counters.value(self.player, key, param, None, self.day(1))
            counters.value(self.player, key, param)  # all time still works

    def test_each_windowed_counter_is_one_query(self):
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 50}])])
        for key, counter in counters.COUNTERS.items():
            if not counter.windowable:
                continue
            param = "ball_mastery" if counter.needs_param else ""
            with self.assertNumQueries(1):
                counters.value(self.player, key, param, self.day(-1), self.day(0))


class ChallengeCompletedCounterTests(ChallengesTestBase):

    def test_zero_until_completed_then_one(self):
        challenge = self.make_challenge()
        self.assertEqual(counters.value(self.player, "challenge_completed", "kickoff"), 0)
        entry = self.enter(challenge)
        self.assertEqual(counters.value(self.player, "challenge_completed", "kickoff"), 0)
        entry.completed_at = timezone.now()
        entry.value_at_completion = 3
        entry.save()
        with self.assertNumQueries(1):
            self.assertEqual(counters.value(self.player, "challenge_completed", "kickoff"), 1)
        other = self.make_player("ravi")
        self.assertEqual(counters.value(other, "challenge_completed", "kickoff"), 0)
        self.assertEqual(counters.value(self.player, "challenge_completed", "nope"), 0)

    def test_the_area_and_the_param_rules(self):
        counter = counters.get("challenge_completed")
        self.assertEqual(counter.area, "challenges")
        self.assertTrue(counter.needs_param)
        self.assertEqual(counters.AREAS["challenges"], "Challenges")
        self.assertIn("isn't a challenge", counter.check_param("nope"))
        self.make_challenge()
        self.assertIsNone(counter.check_param("kickoff"))

    def test_batch_values_answers_every_slug_in_one_query(self):
        done = self.make_challenge("done")
        self.make_challenge("open")
        self.enter(done, completed_at=timezone.now(), value_at_completion=3)
        pairs = {("challenge_completed", "done"), ("challenge_completed", "open"),
                 ("challenge_completed", "gone"), ("training_sessions", "")}
        with self.assertNumQueries(1):
            values = counters.batch_values(self.player, pairs)
        self.assertEqual(values, {
            ("challenge_completed", "done"): 1,
            ("challenge_completed", "open"): 0,
            ("challenge_completed", "gone"): 0,
        })

    def test_the_admin_choices(self):
        windowable = [key for key, _ in counters.choices(windowable=True)]
        self.assertNotIn("challenge_completed", windowable)
        self.assertNotIn("longest_streak_weeks", windowable)
        self.assertIn("category_made", windowable)
        everything_but = [key for key, _ in counters.choices(exclude=("challenge_completed",))]
        self.assertEqual(len(everything_but), len(counters.COUNTERS) - 1)
