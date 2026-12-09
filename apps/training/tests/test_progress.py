"""Progress: one drill's best over time, and the weekly overview."""

import datetime
import uuid
from unittest.mock import patch

from apps.matches.models import MatchEntry
from apps.matches.services.match_services import MatchService
from apps.streaks.services.streak_service import StreakService
from apps.training import catalog
from apps.training.models import (
    Exercise,
    SessionExercise,
    SessionSet,
    TrainingSession,
)
from apps.training.selectors.progress_selectors import weekly_overview
from apps.training.tests.base import BASE, TrainingTestBase
from core.actor import Actor

UTC = datetime.timezone.utc


def progress_url(exercise):
    return f"{BASE}/exercises/{getattr(exercise, 'id', exercise)}/progress"


class ProgressTestBase(TrainingTestBase):

    def add_session(self, on, exercises=(), *, deleted=False, seconds=1800, sets_stat=None,
                    hour=10):
        """A session on ``on`` (its local date) with ``[(exercise, [set values…])]``."""
        started = datetime.datetime.combine(on, datetime.time(hour), tzinfo=UTC)
        session = TrainingSession(
            user=self.player, client_id=uuid.uuid4(), name="S", started_at=started,
            ended_at=started + datetime.timedelta(seconds=seconds), duration_seconds=seconds,
            local_date=on, timezone="Asia/Kolkata", is_deleted=deleted,
            stats={} if sets_stat is None else {"sets": sets_stat},
        )
        session.save()
        for order, (exercise, sets) in enumerate(exercises):
            row = SessionExercise(session=session, exercise=exercise, order=order,
                                  name=exercise.name, measure=exercise.measure,
                                  per_side=exercise.per_side)
            row.save()
            for index, values in enumerate(sets):
                SessionSet(session_exercise=row, order=index, **values).save()
        return session

    def days_ago(self, days):
        return self.today - datetime.timedelta(days=days)

    def progress(self, exercise, **params):
        response = self.client.get(progress_url(exercise), params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]


class ExerciseProgressTests(ProgressTestBase):

    def test_a_max_metric_one_best_point_a_day(self):
        first = self.add_session(self.days_ago(10), [(self.squats, [{"reps": 10}, {"reps": 12},
                                                                    {"reps": 0}])])
        second = self.add_session(self.days_ago(5), [(self.squats, [{"reps": 11}])])
        self.add_session(self.days_ago(3), [(self.squats, [{"reps": 30}])], deleted=True)

        data = self.progress(self.squats)
        self.assertEqual(data["metric"], {"key": "most_reps", "label": "Most reps",
                                          "field": "reps", "best": catalog.MAX})
        self.assertEqual([metric["key"] for metric in data["metrics"]], ["most_reps"])
        self.assertEqual((data["buckets"], data["bucket"], data["per_side"]), ([], 0, False))
        self.assertEqual(data["series"], [{"side": "", "points": [
            {"date": self.days_ago(10).isoformat(), "value": 12, "session_id": str(first.id)},
            {"date": self.days_ago(5).isoformat(), "value": 11, "session_id": str(second.id)},
        ]}])
        self.assertEqual(data["pb"], {"value": 12, "achieved_on": self.days_ago(10).isoformat(),
                                      "side": ""})
        self.assertEqual(data["range"], {"days_requested": 90, "days_shown": 90,
                                         "limited": False})

    def test_two_sessions_on_one_day_are_one_point_the_days_best(self):
        alone = self.add_session(self.days_ago(8), [(self.squats, [{"reps": 9}])])
        # the evening beats the morning
        self.add_session(self.days_ago(5), [(self.squats, [{"reps": 10}])], hour=7)
        evening = self.add_session(self.days_ago(5), [(self.squats, [{"reps": 8}, {"reps": 14}])],
                                   hour=18)
        # the morning beats the evening
        morning = self.add_session(self.days_ago(2), [(self.squats, [{"reps": 15}])], hour=6)
        self.add_session(self.days_ago(2), [(self.squats, [{"reps": 11}])], hour=19)

        data = self.progress(self.squats)
        self.assertEqual(data["series"], [{"side": "", "points": [
            {"date": self.days_ago(8).isoformat(), "value": 9, "session_id": str(alone.id)},
            {"date": self.days_ago(5).isoformat(), "value": 14, "session_id": str(evening.id)},
            {"date": self.days_ago(2).isoformat(), "value": 15, "session_id": str(morning.id)},
        ]}])
        self.assertEqual(data["pb"], {"value": 15, "achieved_on": self.days_ago(2).isoformat(),
                                      "side": ""})

    def test_a_tie_on_one_day_goes_to_the_earlier_session(self):
        # The evening is saved first, so its row and its (time-sorted) id come
        # first too: only the start time says which session was earlier.
        self.add_session(self.days_ago(3), [(self.squats, [{"reps": 12}])], hour=19)
        morning = self.add_session(self.days_ago(3), [(self.squats, [{"reps": 12}])], hour=7)

        data = self.progress(self.squats)
        self.assertEqual(data["series"][0]["points"], [
            {"date": self.days_ago(3).isoformat(), "value": 12, "session_id": str(morning.id)},
        ])

    def test_a_min_metric_takes_the_days_lowest(self):
        self.add_session(self.days_ago(4), [(self.sprint, [{"distance_m": 20, "seconds": "3.5"}])],
                         hour=8)
        faster = self.add_session(self.days_ago(4),
                                  [(self.sprint, [{"distance_m": 20, "seconds": "3.6"},
                                                  {"distance_m": 20, "seconds": "3.3"}])],
                                  hour=17)

        data = self.progress(self.sprint, bucket=20)
        self.assertEqual(data["series"][0]["points"], [
            {"date": self.days_ago(4).isoformat(), "value": 3.3, "session_id": str(faster.id)},
        ])
        # the buckets still count sessions, not days
        self.assertEqual(data["buckets"], [{"bucket": 20, "label": "Fastest 20 m", "sessions": 2}])

    def test_per_side_points_are_one_a_day_for_each_side(self):
        Exercise.objects.filter(pk=self.squats.pk).update(per_side=True)
        self.squats.refresh_from_db()
        morning = self.add_session(self.days_ago(3), [(self.squats, [{"reps": 10, "side": "left"},
                                                                     {"reps": 8, "side": "right"}])],
                                   hour=7)
        evening = self.add_session(self.days_ago(3), [(self.squats, [{"reps": 9, "side": "left"},
                                                                     {"reps": 12, "side": "right"}])],
                                   hour=18)
        later = self.add_session(self.days_ago(1), [(self.squats, [{"reps": 11, "side": "left"}])])

        data = self.progress(self.squats)
        self.assertEqual(data["series"], [
            {"side": "left", "points": [
                {"date": self.days_ago(3).isoformat(), "value": 10, "session_id": str(morning.id)},
                {"date": self.days_ago(1).isoformat(), "value": 11, "session_id": str(later.id)},
            ]},
            {"side": "right", "points": [
                {"date": self.days_ago(3).isoformat(), "value": 12, "session_id": str(evening.id)},
            ]},
        ])

    def test_nothing_logged_yet(self):
        data = self.progress(self.squats)
        self.assertEqual(data["series"], [{"side": "", "points": []}])
        self.assertIsNone(data["pb"])

        data = self.progress(self.sprint)  # bucketed, nothing to default to
        self.assertEqual((data["buckets"], data["bucket"]), ([], None))
        self.assertEqual(data["metric"]["label"], "Fastest")

    def test_a_min_metric_in_buckets(self):
        self.add_session(self.days_ago(20), [(self.sprint, [{"distance_m": 20, "seconds": "3.5"},
                                                            {"distance_m": 20, "seconds": "3.2"}])])
        self.add_session(self.days_ago(10), [(self.sprint, [{"distance_m": 20, "seconds": "3.4"}])])
        latest = self.add_session(self.days_ago(2),
                                  [(self.sprint, [{"distance_m": 40, "seconds": "6.1"}])])

        data = self.progress(self.sprint)
        self.assertEqual(data["buckets"], [
            {"bucket": 20, "label": "Fastest 20 m", "sessions": 2},
            {"bucket": 40, "label": "Fastest 40 m", "sessions": 1},
        ])
        # the default bucket is the most recent set's
        self.assertEqual(data["bucket"], 40)
        self.assertEqual(data["metric"]["label"], "Fastest 40 m")
        self.assertEqual(data["metric"]["best"], catalog.MIN)
        self.assertEqual(data["series"][0]["points"], [
            {"date": self.days_ago(2).isoformat(), "value": 6.1, "session_id": str(latest.id)},
        ])
        self.assertEqual(data["pb"]["value"], 6.1)

        data = self.progress(self.sprint, bucket=20)
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [3.2, 3.4])
        self.assertEqual((data["pb"]["value"], data["pb"]["achieved_on"]),
                         (3.2, self.days_ago(20).isoformat()))
        self.assertEqual(data["metric"]["label"], "Fastest 20 m")

        for bucket in ("30", "abc", "-20"):
            response = self.client.get(progress_url(self.sprint), {"bucket": bucket})
            self.assert_error(response, 400, "invalid", "bucket")

    def test_seconds_buckets_round_half_up(self):
        self.add_session(self.days_ago(3), [(self.toe_taps, [{"seconds": "29.5", "count": 40},
                                                             {"seconds": "60", "count": 70}])])
        data = self.progress(self.toe_taps, bucket=30)
        self.assertEqual({row["bucket"] for row in data["buckets"]}, {30, 60})
        self.assertEqual(data["pb"]["value"], 40)
        self.assertEqual(data["metric"]["label"], "Most in 30s")

    def test_best_set_is_weight_times_reps_and_ties_go_to_the_earliest(self):
        self.add_session(self.days_ago(9), [(self.goblet, [{"weight_kg": "20", "reps": 10},
                                                           {"weight_kg": "30", "reps": 5}])])
        self.add_session(self.days_ago(4), [(self.goblet, [{"weight_kg": "25", "reps": 8}])])

        data = self.progress(self.goblet)  # the first metric by default
        self.assertEqual(data["metric"]["key"], "heaviest")
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [30, 25])
        self.assertEqual([metric["key"] for metric in data["metrics"]], ["heaviest", "best_set"])

        data = self.progress(self.goblet, metric="best_set")
        self.assertEqual(data["metric"]["field"], catalog.VOLUME_FIELD)
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [200, 200])
        self.assertEqual(data["pb"], {"value": 200, "achieved_on": self.days_ago(9).isoformat(),
                                      "side": ""})

        response = self.client.get(progress_url(self.goblet), {"metric": "most_reps"})
        self.assert_error(response, 400, "invalid", "metric")

    def test_a_per_side_drill_has_a_series_per_side(self):
        Exercise.objects.filter(pk=self.squats.pk).update(per_side=True)
        self.squats.refresh_from_db()
        self.add_session(self.days_ago(6), [(self.squats, [{"reps": 10, "side": "left"},
                                                           {"reps": 8, "side": "right"}])])
        self.add_session(self.days_ago(2), [(self.squats, [{"reps": 9, "side": "left"},
                                                           {"reps": 12, "side": "right"}])])
        data = self.progress(self.squats)
        self.assertTrue(data["per_side"])
        self.assertEqual(
            [(row["side"], [point["value"] for point in row["points"]]) for row in data["series"]],
            [("left", [10, 9]), ("right", [8, 12])],
        )
        self.assertEqual(data["pb"], {"value": 12, "achieved_on": self.days_ago(2).isoformat(),
                                      "side": "right"})

    def test_the_window_clamps_the_series_but_never_the_pb(self):
        self.add_session(self.days_ago(100), [(self.squats, [{"reps": 50}])])
        self.add_session(self.days_ago(89), [(self.squats, [{"reps": 20}])])  # the window's first day
        self.add_session(self.days_ago(10), [(self.squats, [{"reps": 21}])])

        data = self.progress(self.squats)
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [20, 21])
        self.assertEqual(data["pb"]["value"], 50)

        data = self.progress(self.squats, days=0)  # plans off: everything
        self.assertEqual(len(data["series"][0]["points"]), 3)
        self.assertEqual(data["range"], {"days_requested": 0, "days_shown": 0, "limited": False})
        self.assertEqual(len(self.progress(self.squats, days=365)["series"][0]["points"]), 3)
        self.assertEqual(len(self.progress(self.squats, days=30)["series"][0]["points"]), 1)

    def test_the_free_plan_limits_the_window(self):
        self.add_session(self.days_ago(100), [(self.squats, [{"reps": 50}])])
        self.add_session(self.days_ago(10), [(self.squats, [{"reps": 21}])])
        self.go_live()

        for days in (0, 180, 365):
            data = self.progress(self.squats, days=days)
            self.assertEqual(data["range"], {"days_requested": days, "days_shown": 90,
                                             "limited": True})
            self.assertEqual(len(data["series"][0]["points"]), 1)
            self.assertEqual(data["pb"]["value"], 50)
        data = self.progress(self.squats, days=30)
        self.assertEqual(data["range"], {"days_requested": 30, "days_shown": 30, "limited": False})

        self.grant(self.player, "player_pro")
        data = self.progress(self.squats, days=0)
        self.assertEqual(data["range"]["limited"], False)
        self.assertEqual(len(data["series"][0]["points"]), 2)

    def test_days_must_be_a_choice(self):
        for days in ("45", "abc", "-1", "90.0"):
            response = self.client.get(progress_url(self.squats), {"days": days})
            self.assert_error(response, 400, "invalid", "days")

    def test_which_drills_can_be_read(self):
        self.assert_error(self.client.get(progress_url(uuid.uuid4())), 404, "not_found")

        friend = self.make_player("ravi")
        theirs = Exercise(owner=friend, name="Their drill", category=self.strength,
                          measure="reps", default_reps=10, is_published=False)
        theirs.save()
        self.assert_error(self.client.get(progress_url(theirs)), 404, "not_found")

        # unpublished and never logged: gone; logged before: still theirs to read
        hidden = self.library("hidden", "Hidden", self.strength, catalog_measure="reps",
                              published=False)
        self.assert_error(self.client.get(progress_url(hidden)), 404, "not_found")
        self.add_session(self.days_ago(1), [(hidden, [{"reps": 7}])])
        self.assertEqual(self.progress(hidden)["pb"]["value"], 7)

        # their own custom drill deleted since, which they logged
        mine = Exercise(owner=self.player, name="My drill", category=self.strength,
                        measure="reps", default_reps=10, is_published=False)
        mine.save()
        self.add_session(self.days_ago(1), [(mine, [{"reps": 9}])])
        Exercise.objects.filter(pk=mine.pk).update(is_deleted=True)
        self.assertEqual(self.progress(mine)["pb"]["value"], 9)

    def test_a_session_logged_through_the_api(self):
        self.logged([(self.squats, [{"reps": 12}, {"reps": 14}])])
        data = self.progress(self.squats)
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [14])
        self.assertEqual(data["pb"]["achieved_on"], self.today.isoformat())

    def test_an_org_actor_is_told_to_switch_to_personal(self):
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        self.assert_error(self.client.get(progress_url(self.squats)), 403, "switch_to_personal")
        self.assert_error(self.client.get(f"{BASE}/progress"), 403, "switch_to_personal")


class WeeklyOverviewTests(ProgressTestBase):

    def overview(self, **params):
        response = self.client.get(f"{BASE}/progress", params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def match(self, on):
        return MatchService.create_match(
            Actor(actor_type="user", user=self.player),
            sport=self.football.id, date=on, result=MatchEntry.Result.WIN, minutes_played=90,
        )

    def test_the_shape(self):
        self.settings_for(timezone="UTC")
        data = self.overview()
        self.assertEqual(len(data["weeks"]), 12)
        monday = self.today - datetime.timedelta(days=self.today.weekday())
        self.assertEqual(data["weeks"][-1]["start"], monday.isoformat())
        self.assertEqual(data["weeks"][0]["start"],
                         (monday - datetime.timedelta(weeks=11)).isoformat())
        self.assertEqual(set(data["weeks"][0]), {"start", "sessions", "minutes", "sets", "matches"})
        self.assertEqual(data["totals"], {"sessions": 0, "minutes": 0, "active_weeks": 0})
        self.assertEqual(data["range"], {"weeks_requested": 12, "weeks_shown": 12,
                                         "limited": False})

    def test_weeks_fold_by_monday_across_the_new_year(self):
        friday = datetime.date(2026, 1, 2)
        self.add_session(datetime.date(2025, 12, 31), seconds=1800, sets_stat=3)
        self.add_session(datetime.date(2026, 1, 1), seconds=1530, sets_stat=4)
        self.add_session(datetime.date(2026, 1, 2), seconds=900, sets_stat=9, deleted=True)
        self.add_session(datetime.date(2025, 12, 28), seconds=600, sets_stat=2)  # a Sunday
        self.add_session(datetime.date(2025, 12, 7), seconds=600, sets_stat=2)   # before the window
        self.add_session(datetime.date(2025, 12, 22), seconds=600)               # no stats.sets
        self.match(datetime.date(2025, 12, 30))
        self.match(datetime.date(2025, 12, 16))

        with patch.object(StreakService, "today_for", return_value=friday):
            data = self.overview(weeks=4)

        self.assertEqual(data["weeks"], [
            {"start": "2025-12-08", "sessions": 0, "minutes": 0, "sets": 0, "matches": 0},
            {"start": "2025-12-15", "sessions": 0, "minutes": 0, "sets": 0, "matches": 1},
            {"start": "2025-12-22", "sessions": 2, "minutes": 20, "sets": 2, "matches": 0},
            # 1800 + 1530 s = 55.5 min → 56
            {"start": "2025-12-29", "sessions": 2, "minutes": 56, "sets": 7, "matches": 1},
        ])
        self.assertEqual(data["totals"], {"sessions": 4, "minutes": 76, "active_weeks": 3})

    def test_today_is_the_players_own(self):
        # Sunday 20:00 in UTC is already Monday in Kiritimati (UTC+14).
        moment = datetime.datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
        self.add_session(datetime.date(2026, 12, 14), seconds=600, sets_stat=1)
        with patch("django.utils.timezone.now", return_value=moment):
            self.settings_for(timezone="UTC")
            self.assertEqual(weekly_overview(self.player, {})["weeks"][-1]["start"], "2026-12-07")
            self.settings_for(timezone="Pacific/Kiritimati")
            data = weekly_overview(self.player, {})
        self.assertEqual(data["weeks"][-1]["start"], "2026-12-14")
        self.assertEqual(data["weeks"][-1]["sessions"], 1)

    def test_the_current_partial_week_is_last(self):
        self.settings_for(timezone="UTC")
        self.logged([(self.squats, [{"reps": 12}, {"reps": 10}])])
        week = self.overview(weeks=4)["weeks"][-1]
        self.assertEqual((week["sessions"], week["minutes"], week["sets"]), (1, 30, 2))

    def test_a_deleted_match_is_not_counted(self):
        self.settings_for(timezone="UTC")
        self.match(self.today)
        self.assertEqual(self.overview(weeks=4)["weeks"][-1]["matches"], 1)
        MatchEntry.objects.filter(user=self.player).update(is_deleted=True)
        self.assertEqual(self.overview(weeks=4)["weeks"][-1]["matches"], 0)

    def test_the_free_plan_limits_the_weeks(self):
        self.go_live()
        data = self.overview(weeks=26)
        self.assertEqual(data["range"], {"weeks_requested": 26, "weeks_shown": 13,
                                         "limited": True})
        self.assertEqual(len(data["weeks"]), 13)
        data = self.overview(weeks=12)
        self.assertEqual(data["range"], {"weeks_requested": 12, "weeks_shown": 12,
                                         "limited": False})

        self.grant(self.player, "player_pro")
        data = self.overview(weeks=52)
        self.assertEqual((len(data["weeks"]), data["range"]["limited"]), (52, False))

    def test_weeks_must_be_a_choice(self):
        for weeks in ("5", "abc", "0", "-4"):
            response = self.client.get(f"{BASE}/progress", {"weeks": weeks})
            self.assert_error(response, 400, "invalid", "weeks")
