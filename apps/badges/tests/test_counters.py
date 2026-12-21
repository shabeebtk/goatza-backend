from apps.badges import counters
from apps.badges.counters import UnknownCounter
from apps.badges.models import Badge
from apps.badges.tests.base import BadgesTestBase
from apps.matches.models import MatchEntry, SportMatchStatField
from apps.matches.services.match_services import MatchService
from apps.sports.models import SportPosition
from apps.streaks.models import ActivityStreak
from core.actor import Actor


class CounterTests(BadgesTestBase):

    def value(self, key, param="", user=None):
        return counters.value(user or self.player, key, param)

    def test_every_counter_is_zero_with_nothing(self):
        for key, counter in counters.COUNTERS.items():
            param = "ball_mastery" if counter.needs_param else ""
            self.assertEqual(self.value(key, param), 0, key)

    def test_training_sessions_counts_only_live_sessions(self):
        self.quick_session()
        self.quick_session()
        self.quick_session(deleted=True)
        self.assertEqual(self.value("training_sessions"), 2)

    def test_training_hours_floors_the_live_total(self):
        self.quick_session(minutes=90)
        self.quick_session(minutes=89)  # 179 minutes: 2 whole hours
        self.quick_session(minutes=600, deleted=True)
        self.assertEqual(self.value("training_hours"), 2)
        self.quick_session(minutes=1)
        self.assertEqual(self.value("training_hours"), 3)

    def test_new_bests_sums_pb_count_of_live_sessions(self):
        self.quick_session(pb_count=2)
        self.quick_session(pb_count=3)
        self.quick_session(pb_count=7, deleted=True)
        self.assertEqual(self.value("new_bests"), 5)

    def test_new_bests_follows_the_session_service(self):
        self.logged([(self.squats, [{"reps": 10}])])
        self.logged([(self.squats, [{"reps": 15}])])  # beats the baseline: 1 new best
        self.assertEqual(self.value("new_bests"), 1)

    def test_longest_streak_reads_the_activity_streak(self):
        self.assertEqual(self.value("longest_streak_weeks"), 0)
        ActivityStreak.objects.create(user=self.player, longest_weeks=9, current_weeks=2)
        self.assertEqual(self.value("longest_streak_weeks"), 9)

    def test_longest_streak_from_matches_alone(self):
        import datetime

        monday = self.today - datetime.timedelta(days=self.today.weekday())
        actor = Actor(actor_type="user", user=self.player)
        for weeks_back in (0, 1, 2):
            MatchService.create_match(
                actor, sport=self.football.id, date=monday - datetime.timedelta(weeks=weeks_back),
                result=MatchEntry.Result.WIN, minutes_played=90,
                team_score=2, opponent_score=1,
            )
        self.assertFalse(self.player.training_sessions.exists())
        self.assertEqual(self.value("longest_streak_weeks"), 3)

    def test_distinct_exercises_counts_drills_once(self):
        self.logged([(self.squats, [{"reps": 10}]), (self.sprint, [{"distance_m": 20, "seconds": 4}])])
        self.logged([(self.squats, [{"reps": 12}])])
        self.assertEqual(self.value("distinct_exercises"), 2)

    def test_distinct_exercises_ignores_deleted_sessions(self):
        self.logged([(self.squats, [{"reps": 10}])])
        gone = self.logged([(self.goblet, [{"reps": 8, "weight_kg": 10}])])
        self.client.post(f"/training/sessions/{gone['session']['id']}/delete")
        self.assertEqual(self.value("distinct_exercises"), 1)

    def test_category_count_by_param(self):
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 50}, {"seconds": 30, "count": 70}])])
        gone = self.logged([(self.toe_taps, [{"seconds": 30, "count": 500}])])
        self.client.post(f"/training/sessions/{gone['session']['id']}/delete")
        self.assertEqual(self.value("category_count", "ball_mastery"), 120)
        self.assertEqual(self.value("category_count", "shooting"), 0)

    def test_category_made_by_param(self):
        self.logged([(self.shots, [{"made": 6, "attempts": 10}, {"made": 4, "attempts": 10}])])
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 50}])])
        self.assertEqual(self.value("category_made", "shooting"), 10)
        self.assertEqual(self.value("category_made", "ball_mastery"), 0)

    def test_programs_completed_counts_every_completion(self):
        from apps.training.models import ProgramDay, ProgramWeek, TrainingProgram
        from apps.training.services.program_service import ProgramService

        routine = self.official_routine("one-day", "One day", [self.squats])
        program = TrainingProgram(slug="one-week", name="One week", level="beginner",
                                  is_published=True)
        program.save()
        week = ProgramWeek(program=program, number=1)
        week.save()
        ProgramDay(week=week, order=1, routine=routine).save()

        ProgramService.start(self.player, program)
        self.assertEqual(self.value("programs_completed"), 0)  # active is not completed
        ProgramService.skip_day(self.player, program)
        self.assertEqual(self.value("programs_completed"), 1)
        ProgramService.start(self.player, program)            # the same program again
        ProgramService.skip_day(self.player, program)
        self.assertEqual(self.value("programs_completed"), 2)
        ProgramService.start(self.player, program)
        ProgramService.leave(self.player, program)            # left is not completed
        self.assertEqual(self.value("programs_completed"), 2)

        other = self.make_player("ravi")
        self.assertEqual(self.value("programs_completed", user=other), 0)

    def test_another_players_data_is_not_counted(self):
        other = self.make_player("ravi")
        self.quick_session(user=other)
        self.assertEqual(self.value("training_sessions"), 0)
        self.assertEqual(self.value("training_sessions", user=other), 1)

    def test_an_unknown_key_is_refused(self):
        with self.assertRaises(UnknownCounter):
            self.value("goals_scored")

    def test_a_param_counter_without_a_param_is_refused(self):
        with self.assertRaises(UnknownCounter):
            self.value("category_count")

    def test_each_counter_is_one_query(self):
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 50}])])
        for key, counter in counters.COUNTERS.items():
            param = "ball_mastery" if counter.needs_param else ""
            with self.assertNumQueries(1):
                self.value(key, param)


class MatchCounterTests(BadgesTestBase):
    """The Match diary's counters: played and live matches, dated by the match."""

    def setUp(self):
        super().setUp()
        self.fields = {
            name: SportMatchStatField.objects.create(
                sport=self.football, name=name, value_type="integer"
            )
            for name in ("Goals", "Assists")
        }
        self.keeper = SportPosition.objects.create(
            sport=self.football, name="Goalkeeper", group="Goalkeepers"
        )
        # 4, not 3: three goals and an assist need four team goals.
        self.match(goals=3, assists=1, team_score=4)
        self.match(goals=1, team_score=1, position=self.keeper.id, is_player_of_match=True)
        self.match(goals=4, team_score=4, user=self.make_player("ravi"))
        gone = self.match(goals=5, team_score=5)
        MatchEntry.objects.filter(pk=gone.pk).update(is_deleted=True)
        MatchService.create_match(
            Actor(actor_type="user", user=self.player), sport=self.football.id,
            date=self.today, status="scheduled",
        )

    def match(self, *, goals=0, assists=0, user=None, date=None, **fields):
        return MatchService.create_match(
            Actor(actor_type="user", user=user or self.player),
            sport=self.football.id, date=date or self.today,
            **{"opponent_score": 0, **fields},
            stats=[
                {"stat_field": self.fields["Goals"].id, "value": goals},
                {"stat_field": self.fields["Assists"].id, "value": assists},
            ],
        )

    def values(self, **window):
        return {
            key: counters.value(self.player, key, "", **window)
            for key in (
                "matches_played", "match_goals", "match_assists", "hat_tricks",
                "clean_sheets", "player_of_match",
            )
        }

    def test_the_numbers(self):
        self.assertEqual(self.values(), {
            "matches_played": 2, "match_goals": 4, "match_assists": 1,
            "hat_tricks": 1, "clean_sheets": 1, "player_of_match": 1,
        })

    def test_the_match_badges_are_seeded(self):
        for key, counter, bronze in (
            ("matchday", "matches_played", 10),
            ("goal_getter", "match_goals", 5),
            ("playmaker", "match_assists", 5),
            ("hat_trick_hero", "hat_tricks", 1),
            ("the_wall", "clean_sheets", 5),
            ("star_player", "player_of_match", 1),
        ):
            badge = Badge.objects.get(key=key)
            self.assertEqual(badge.counter, counter, key)
            self.assertEqual(
                badge.tiers.get(tier="bronze").threshold, bronze, key
            )
