import datetime
import uuid

from django.utils import timezone

from apps.streaks.models import ActivityStreak
from apps.training import catalog
from apps.training.models import (
    Exercise,
    PersonalBest,
    SessionSet,
    TrainingRoutine,
    TrainingSession,
)
from apps.training.services.session_service import compute_stats
from apps.training.tests.base import BASE, TrainingTestBase, session_url


class SessionCreateTests(TrainingTestBase):

    def test_create_answers_the_session_the_bests_and_the_streak(self):
        response = self.log([(self.squats, [{"reps": 10}, {"reps": 12}])])
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        session = data["session"]
        self.assertEqual(session["name"], "Training")
        self.assertEqual(session["stats"]["reps"], 22)
        self.assertEqual(session["stats"]["sets"], 2)
        self.assertEqual(len(session["exercises"]), 1)
        self.assertEqual(data["new_pbs"], [])  # a first value is a baseline
        self.assertEqual(data["streak"]["current_weeks"], 1)
        self.assertEqual(ActivityStreak.objects.get(user=self.player).current_weeks, 1)

    def test_the_same_client_id_is_stored_once(self):
        client_id = uuid.uuid4()
        first = self.log([(self.squats, [{"reps": 10}])], client_id=client_id)
        again = self.log([(self.squats, [{"reps": 99}])], client_id=client_id)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["data"]["session"]["id"], first.data["data"]["session"]["id"])
        self.assertEqual(again.data["data"]["new_pbs"], [])
        self.assertEqual(TrainingSession.objects.filter(user=self.player).count(), 1)
        self.assertEqual(SessionSet.objects.get().reps, 10)

    def test_a_routine_names_the_session_and_is_stamped(self):
        routine = self.official_routine("basics", "Basics", [self.squats], sports=[self.football])
        data = self.logged([(self.squats, [{"reps": 10}])], routine_id=str(routine.id))
        self.assertEqual(data["session"]["name"], "Basics")
        self.assertEqual(data["session"]["routine_id"], str(routine.id))
        self.assertIsNotNone(TrainingRoutine.objects.get(pk=routine.pk).last_used_at)

    def test_every_error_names_its_exact_field(self):
        good = [(self.squats, [{"reps": 10}])]
        cases = (
            ({"client_id": "nope"}, "client_id"),
            ({"source": "dreamed"}, "source"),
            ({"started_at": "yesterday"}, "started_at"),
            ({"started_at": "2026-01-01T10:00:00"}, "started_at"),  # no offset
            ({"local_date": "2020-01-01"}, "local_date"),
            ({"timezone": "Nowhere/Land"}, "timezone"),
            ({"feel": 6}, "feel"),
            ({"exercises": []}, "exercises"),
        )
        for extra, field in cases:
            body = self.session_body(good)
            body.update(extra)
            response = self.client.post(session_url(), body, format="json")
            self.assert_error(response, 400, "invalid", field)

        body = self.session_body([(self.squats, [{"reps": 10}, {"reps": 0}])])
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "exercises[0].sets[1].reps")
        body = self.session_body([(self.squats, [{"reps": 10, "seconds": 3}])])
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "exercises[0].sets[0].seconds")
        body = self.session_body([(self.shots, [{"made": 6, "attempts": 5}])])
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "exercises[0].sets[0].made")

    def test_the_end_cannot_precede_the_start_and_the_duration_must_fit(self):
        body = self.session_body([(self.squats, [{"reps": 10}])], minutes=10)
        body["ended_at"] = (timezone.now() - datetime.timedelta(hours=2)).isoformat()
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "ended_at")
        body = self.session_body([(self.squats, [{"reps": 10}])], minutes=10)
        body["duration_seconds"] = 3600
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "duration_seconds")

    # ---- the end and the span (_check_span) ----

    def _timed_body(self, started, ended, duration_seconds):
        body = self.session_body([(self.squats, [{"reps": 10}])])
        body.update(started_at=started.isoformat(), ended_at=ended.isoformat(),
                    duration_seconds=duration_seconds)
        return body

    def test_an_end_in_the_future_is_refused_on_ended_at(self):
        # Started in the past (so the start's own check passes) but the end
        # typed an hour ahead: before _check_span this was stored as it came.
        now = timezone.now()
        body = self._timed_body(now - datetime.timedelta(minutes=30),
                                now + datetime.timedelta(minutes=30), 3600)
        response = self.client.post(session_url(), body, format="json")
        self.assert_error(response, 400, "invalid", "ended_at")
        self.assertEqual(response.data["data"]["errors"]["ended_at"], "The end can't be in the future.")
        self.assertFalse(TrainingSession.objects.exists())

    def test_an_end_inside_the_grace_is_kept(self):
        # Clock drift: a phone a couple of minutes ahead still saves.
        now = timezone.now()
        body = self._timed_body(now - datetime.timedelta(minutes=58),
                                now + datetime.timedelta(minutes=2), 3600)
        self.assertEqual(self.client.post(session_url(), body, format="json").status_code, 201)

    def test_a_session_longer_than_twelve_hours_is_refused_on_ended_at(self):
        now = timezone.now()
        body = self._timed_body(now - datetime.timedelta(hours=13),
                                now - datetime.timedelta(minutes=1), 3600)
        response = self.client.post(session_url(), body, format="json")
        self.assert_error(response, 400, "invalid", "ended_at")
        self.assertEqual(response.data["data"]["errors"]["ended_at"],
                         "A session can be at most 12 hours long.")
        self.assertFalse(TrainingSession.objects.exists())

        # Exactly twelve hours is allowed.
        started = now - datetime.timedelta(hours=12, minutes=1)
        body = self._timed_body(started, started + datetime.timedelta(hours=12), 43200)
        response = self.client.post(session_url(), body, format="json")
        self.assertEqual(response.status_code, 201, response.data)

    def test_a_valid_one_hour_session_saves(self):
        started = (timezone.now() - datetime.timedelta(minutes=65)).replace(microsecond=0)
        data = self.logged([(self.squats, [{"reps": 10}])], started_at=started, minutes=60)
        session = TrainingSession.objects.get(id=data["session"]["id"])
        self.assertEqual(session.started_at, started)
        self.assertEqual(session.ended_at, started + datetime.timedelta(hours=1))
        self.assertEqual(session.duration_seconds, 3600)

    def test_per_side_drills_need_a_side(self):
        Exercise.objects.filter(pk=self.squats.pk).update(per_side=True)
        body = self.session_body([(self.squats, [{"reps": 10}])])
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "exercises[0].sets[0].side")
        response = self.log([(self.squats, [{"reps": 10, "side": "left"},
                                            {"reps": 9, "side": "right"}])])
        self.assertEqual(response.status_code, 201, response.data)

    def test_another_players_custom_exercise_cannot_be_logged(self):
        other = self.make_player("ben")
        theirs = Exercise(owner=other, name="Theirs", category=self.strength,
                          measure="reps", access=catalog.FREE, is_published=False, default_reps=10)
        theirs.save()
        body = self.session_body([(theirs, [{"reps": 10}])])
        self.assert_error(self.client.post(session_url(), body, format="json"),
                          400, "invalid", "exercises[0].exercise_id")

    def test_logging_a_pro_drill_is_never_gated(self):
        self.go_live()
        self.assertEqual(self.log([(self.pro_drill, [{"reps": 10}])]).status_code, 201)


class StatsTests(TrainingTestBase):

    def test_touches_when_every_count_drill_is_ball_mastery(self):
        stats = compute_stats([("count_in_time", "ball_mastery",
                                [{"seconds": 30, "count": 50}, {"seconds": 30, "count": 55}])])
        self.assertEqual(stats["highlight"], {"kind": "touches", "value": 105, "of": None})
        self.assertEqual(stats["work_seconds"], 60)

    def test_reps_and_touches_when_mixed(self):
        stats = compute_stats([
            ("count_in_time", "ball_mastery", [{"seconds": 30, "count": 50}]),
            ("count", "conditioning", [{"count": 20}]),
        ])
        self.assertEqual(stats["highlight"]["kind"], "reps_touches")

    def test_on_target_then_reps_then_distance_then_volume(self):
        self.assertEqual(
            compute_stats([("made_attempts", "shooting", [{"made": 7, "attempts": 10}])])["highlight"],
            {"kind": "on_target", "value": 7, "of": 10},
        )
        self.assertEqual(
            compute_stats([("reps", "strength", [{"reps": 12}])])["highlight"]["kind"], "reps"
        )
        self.assertEqual(
            compute_stats([("distance_time", "speed_agility",
                            [{"distance_m": 20, "seconds": 3.1}])])["highlight"]["kind"],
            "distance",
        )
        stats = compute_stats([("weight_reps", "strength", [{"weight_kg": 20, "reps": 5}])])
        self.assertEqual(stats["volume_kg"], 100)
        self.assertEqual(stats["highlight"]["kind"], "reps")

    def test_nothing_is_no_highlight(self):
        stats = compute_stats([("time_to_complete", "conditioning", [{"seconds": 90}])])
        self.assertIsNone(stats["highlight"])
        self.assertEqual(stats["exercises"], 1)


class PersonalBestTests(TrainingTestBase):

    def test_first_value_is_silent_then_a_strictly_better_one_is_new(self):
        self.logged([(self.squats, [{"reps": 10}])])
        data = self.logged([(self.squats, [{"reps": 12}, {"reps": 11}])])
        self.assertEqual(len(data["new_pbs"]), 1)
        best = data["new_pbs"][0]
        self.assertEqual((best["metric"], best["value"], best["previous"]), ("most_reps", 12, 10))
        self.assertEqual(data["session"]["pb_count"], 1)
        marked = [s for s in data["session"]["exercises"][0]["sets"] if s["pb_metrics"]]
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["reps"], 12)

    def test_matching_a_best_is_not_beating_it_and_the_earliest_keeps_it(self):
        first = self.logged([(self.squats, [{"reps": 12}])])
        data = self.logged([(self.squats, [{"reps": 12}])])
        self.assertEqual(data["new_pbs"], [])
        best = PersonalBest.objects.get(user=self.player, exercise=self.squats)
        self.assertEqual(str(best.session_set.session_exercise.session_id), first["session"]["id"])

    def test_buckets_and_sides_never_compete(self):
        self.logged([(self.toe_taps, [{"seconds": 30, "count": 50}])])
        data = self.logged([(self.toe_taps, [{"seconds": 60, "count": 80}])])
        self.assertEqual(data["new_pbs"], [])  # a 60 s bucket's first value
        self.assertEqual(PersonalBest.objects.filter(exercise=self.toe_taps).count(), 2)

    def test_min_metrics_and_the_heaviest(self):
        self.logged([(self.sprint, [{"distance_m": 20, "seconds": 3.5}])])
        data = self.logged([(self.sprint, [{"distance_m": 20, "seconds": 3.2}])])
        self.assertEqual(data["new_pbs"][0]["metric"], "fastest_over")
        self.assertEqual(data["new_pbs"][0]["value"], 3.2)

        self.logged([(self.goblet, [{"weight_kg": 20, "reps": 8}])])
        data = self.logged([(self.goblet, [{"weight_kg": 22.5, "reps": 5}])])
        self.assertEqual({row["metric"] for row in data["new_pbs"]}, {"heaviest"})

    def test_deleting_a_session_gives_the_best_back(self):
        self.logged([(self.squats, [{"reps": 10}])])
        second = self.logged([(self.squats, [{"reps": 14}])])
        self.assertEqual(PersonalBest.objects.get(exercise=self.squats).value, 14)
        response = self.client.post(session_url(second["session"]["id"], "/delete"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(PersonalBest.objects.get(exercise=self.squats).value, 10)

    def test_editing_the_sets_recomputes(self):
        self.logged([(self.squats, [{"reps": 10}])])
        second = self.logged([(self.squats, [{"reps": 14}])])
        response = self.client.patch(
            session_url(second["session"]["id"]),
            {"exercises": [{"exercise_id": str(self.squats.id), "sets": [{"reps": 9}]}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(PersonalBest.objects.get(exercise=self.squats).value, 10)
        self.assertEqual(response.data["data"]["session"]["pb_count"], 0)


class SessionEditTests(TrainingTestBase):

    def test_patch_the_allowed_keys_only(self):
        session_id = self.logged([(self.squats, [{"reps": 10}])])["session"]["id"]
        response = self.client.patch(session_url(session_id),
                                     {"name": "Morning", "feel": 4, "notes": "Good"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual((data["session"]["name"], data["session"]["feel"]), ("Morning", 4))
        self.assertIn("streak", data)

        self.assert_error(self.client.patch(session_url(session_id), {"client_id": str(uuid.uuid4())},
                                            format="json"), 400, "invalid", "client_id")

    # ---- correcting the time after the fact ----

    def _logged_45(self):
        started = (timezone.now() - datetime.timedelta(hours=3)).replace(microsecond=0)
        data = self.logged([(self.squats, [{"reps": 10}])], started_at=started, minutes=45, source="logged")
        return data["session"]["id"], started

    def test_a_logged_session_can_be_lengthened(self):
        session_id, started = self._logged_45()
        response = self.client.patch(session_url(session_id), {"duration_seconds": 3600}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual(session.duration_seconds, 3600)
        self.assertEqual(session.started_at, started)
        self.assertEqual(session.ended_at, started + datetime.timedelta(minutes=60))

    def test_moving_the_start_moves_the_end_with_it(self):
        session_id, started = self._logged_45()
        earlier = started - datetime.timedelta(hours=2)
        response = self.client.patch(session_url(session_id), {"started_at": earlier.isoformat()}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual(session.started_at, earlier)
        self.assertEqual(session.ended_at, earlier + datetime.timedelta(minutes=45))
        self.assertEqual(session.duration_seconds, 45 * 60)

    def test_a_new_start_and_duration_together(self):
        session_id, started = self._logged_45()
        earlier = started - datetime.timedelta(minutes=30)
        response = self.client.patch(session_url(session_id),
                                     {"started_at": earlier.isoformat(), "duration_seconds": 5400}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual(session.ended_at, earlier + datetime.timedelta(minutes=90))

    def test_a_start_in_the_future_is_refused(self):
        session_id, started = self._logged_45()
        later = timezone.now() + datetime.timedelta(minutes=20)
        self.assert_error(self.client.patch(session_url(session_id), {"started_at": later.isoformat()},
                                            format="json"), 400, "invalid", "started_at")
        self.assert_error(self.client.patch(session_url(session_id), {"started_at": "2026-12-01T10:00:00"},
                                            format="json"), 400, "invalid", "started_at")
        self.assertEqual(TrainingSession.objects.get(id=session_id).started_at, started)

    def test_the_duration_is_still_held_to_twelve_hours(self):
        # Started 13 h ago, so a twelve-hour duration still ends in the past:
        # from 3 h ago (_logged_45) it would now be refused as a future end.
        started = (timezone.now() - datetime.timedelta(hours=13)).replace(microsecond=0)
        session_id = self.logged([(self.squats, [{"reps": 10}])], started_at=started,
                                 minutes=45, source="logged")["session"]["id"]
        response = self.client.patch(session_url(session_id), {"duration_seconds": 43201}, format="json")
        # clean_int caps the duration at 12 h before _check_span runs, so on an
        # edit the span can never pass 12 h and its own message isn't reached.
        self.assert_error(response, 400, "invalid", "duration_seconds")
        self.assertEqual(response.data["data"]["errors"]["duration_seconds"],
                         "Duration must be between 0 and 43200.")
        response = self.client.patch(session_url(session_id), {"duration_seconds": 43200}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(TrainingSession.objects.get(id=session_id).ended_at,
                         started + datetime.timedelta(hours=12))

    def test_a_longer_duration_that_ends_in_the_future_is_refused(self):
        session_id, started = self._logged_45()  # 3 h ago
        response = self.client.patch(session_url(session_id), {"duration_seconds": 4 * 3600}, format="json")
        self.assert_error(response, 400, "invalid", "duration_seconds")
        self.assertEqual(response.data["data"]["errors"]["duration_seconds"],
                         "The end can't be in the future.")
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual((session.duration_seconds, session.ended_at),
                         (45 * 60, started + datetime.timedelta(minutes=45)))

    def test_a_later_start_that_pushes_the_end_into_the_future_is_refused_on_started_at(self):
        session_id, started = self._logged_45()
        # Not in the future itself, but 45 minutes from it is.
        later = timezone.now() - datetime.timedelta(minutes=10)
        response = self.client.patch(session_url(session_id), {"started_at": later.isoformat()}, format="json")
        self.assert_error(response, 400, "invalid", "started_at")
        self.assertEqual(response.data["data"]["errors"]["started_at"], "The end can't be in the future.")
        self.assertEqual(TrainingSession.objects.get(id=session_id).started_at, started)

    def test_an_edit_that_keeps_a_one_hour_session_valid_saves(self):
        session_id, started = self._logged_45()
        earlier = started - datetime.timedelta(minutes=15)
        response = self.client.patch(session_url(session_id),
                                     {"started_at": earlier.isoformat(), "duration_seconds": 3600},
                                     format="json")
        self.assertEqual(response.status_code, 200, response.data)
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual((session.started_at, session.ended_at, session.duration_seconds),
                         (earlier, earlier + datetime.timedelta(hours=1), 3600))

    def test_an_edit_without_a_time_leaves_the_end_alone(self):
        session_id, started = self._logged_45()
        before = TrainingSession.objects.get(id=session_id).ended_at
        response = self.client.patch(session_url(session_id), {"name": "Evening", "notes": "ok"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        session = TrainingSession.objects.get(id=session_id)
        self.assertEqual(session.ended_at, before)
        self.assertEqual(session.started_at, started)

    def test_moving_the_date_moves_the_streak(self):
        session_id = self.logged([(self.squats, [{"reps": 10}])])["session"]["id"]
        long_ago = self.today - datetime.timedelta(weeks=5)
        response = self.client.patch(session_url(session_id), {"local_date": long_ago.isoformat()},
                                     format="json")
        self.assertEqual(response.data["data"]["streak"]["current_weeks"], 0)

    def test_delete_is_soft_and_answers_the_streak(self):
        session_id = self.logged([(self.squats, [{"reps": 10}])])["session"]["id"]
        response = self.client.post(session_url(session_id, "/delete"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {"deleted": True, "streak": response.data["data"]["streak"]})
        self.assertEqual(response.data["data"]["streak"]["current_weeks"], 0)
        self.assertTrue(TrainingSession.objects.get(id=session_id).is_deleted)
        self.assert_error(self.client.get(session_url(session_id)), 404, "not_found")

    def test_someone_elses_session_is_not_found(self):
        session_id = self.logged([(self.squats, [{"reps": 10}])])["session"]["id"]
        self.auth(self.make_player("ben"))
        for response in (
            self.client.get(session_url(session_id)),
            self.client.patch(session_url(session_id), {"name": "x"}, format="json"),
            self.client.post(session_url(session_id, "/delete")),
            self.client.get(session_url(session_id, "/card")),
        ):
            self.assert_error(response, 404, "not_found")


class HistoryWindowTests(TrainingTestBase):

    def setUp(self):
        super().setUp()
        self.old = self.logged([(self.squats, [{"reps": 10}])],
                               local_date=self.today - datetime.timedelta(days=100))["session"]
        self.edge = self.logged([(self.squats, [{"reps": 10}])],
                                local_date=self.today - datetime.timedelta(days=89))["session"]
        self.new = self.logged([(self.squats, [{"reps": 10}])])["session"]

    def test_plans_off_lists_everything(self):
        data = self.client.get(session_url()).data["data"]
        self.assertEqual([row["id"] for row in data["results"]],
                         [self.new["id"], self.edge["id"], self.old["id"]])
        self.assertEqual(data["history_limit"], {"days": None, "hidden_count": 0})

    def test_free_hides_older_than_ninety_days_and_locks_their_detail(self):
        self.go_live()
        data = self.client.get(session_url()).data["data"]
        self.assertEqual([row["id"] for row in data["results"]], [self.new["id"], self.edge["id"]])
        self.assertEqual(data["history_limit"], {"days": 90, "hidden_count": 1})

        locked = self.client.get(session_url(self.old["id"])).data["data"]
        self.assertEqual(locked, {"locked": True, "id": self.old["id"], "name": self.old["name"],
                                  "local_date": self.old["local_date"]})
        self.assert_error(self.client.patch(session_url(self.old["id"]), {"name": "x"},
                                            format="json"), 404, "not_found")
        self.assert_error(self.client.get(session_url(self.old["id"], "/card")), 404, "not_found")
        self.assertEqual(TrainingSession.objects.filter(user=self.player).count(), 3)  # kept

        self.grant(self.player, "player_pro")
        self.assertEqual(len(self.client.get(session_url()).data["data"]["results"]), 3)

    def test_the_cursor_walks_the_list(self):
        for _ in range(30):
            self.logged([(self.squats, [{"reps": 10}])])
        first = self.client.get(session_url()).data["data"]
        self.assertEqual(len(first["results"]), 30)
        second = self.client.get(session_url(), {"cursor": first["next_cursor"]}).data["data"]
        self.assertEqual(len(second["results"]), 3)
        self.assertIsNone(second["next_cursor"])


class CalendarBestsCardTests(TrainingTestBase):

    def test_calendar_counts_training_and_matches_per_active_day(self):
        self.logged([(self.squats, [{"reps": 10}])])
        self.logged([(self.squats, [{"reps": 10}])])
        month = self.today.strftime("%Y-%m")
        data = self.client.get(f"{BASE}/calendar", {"month": month}).data["data"]
        self.assertEqual(data["month"], month)
        self.assertEqual(data["days"], [{"date": self.today.isoformat(), "training": 2, "matches": 0}])
        for bad in ("2026-13", "nope", ""):
            self.assert_error(self.client.get(f"{BASE}/calendar", {"month": bad}),
                              400, "invalid", "month")

    def test_bests_by_exercise_most_recent_first_and_not_windowed(self):
        self.logged([(self.squats, [{"reps": 10}])],
                    local_date=self.today - datetime.timedelta(days=200))
        self.logged([(self.goblet, [{"weight_kg": 20, "reps": 8}])])
        self.go_live()
        data = self.client.get(f"{BASE}/bests").data["data"]
        self.assertEqual([row["exercise"]["name"] for row in data["exercises"]],
                         ["Goblet squat", "Squats"])
        self.assertEqual({pb["metric"] for pb in data["exercises"][0]["pbs"]}, {"heaviest", "best_set"})

    def test_the_card(self):
        self.logged([(self.squats, [{"reps": 10}])])
        data = self.logged([(self.squats, [{"reps": 12}])])
        card = self.client.get(session_url(data["session"]["id"], "/card")).data["data"]
        self.assertEqual(card["new_pbs"][0]["value"], 12)
        self.assertEqual(card["week"], {"sessions": 2, "goal": 3})
        self.assertEqual(card["streak_weeks"], 1)
        self.assertEqual(card["user"]["username"], "asha")
        self.assertEqual(card["designs"]["all"], list(catalog.CARD_DESIGN_KEYS))
        self.assertEqual(card["designs"]["allowed"], list(catalog.CARD_DESIGN_KEYS))  # plans off

        self.go_live()
        card = self.client.get(session_url(data["session"]["id"], "/card")).data["data"]
        self.assertEqual(card["designs"]["allowed"], ["classic"])

    def test_the_card_shows_at_most_two_new_bests(self):
        self.logged([(self.squats, [{"reps": 1}]), (self.goblet, [{"weight_kg": 10, "reps": 1}]),
                     (self.sprint, [{"distance_m": 20, "seconds": 5}])])
        data = self.logged([(self.squats, [{"reps": 2}]), (self.goblet, [{"weight_kg": 11, "reps": 2}]),
                            (self.sprint, [{"distance_m": 20, "seconds": 4}])])
        self.assertGreater(len(data["new_pbs"]), 2)
        card = self.client.get(session_url(data["session"]["id"], "/card")).data["data"]
        self.assertEqual(len(card["new_pbs"]), 2)
