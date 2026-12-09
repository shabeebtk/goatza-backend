"""The program endpoints, the session hook through the API, and home's two keys."""

import uuid
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import User
from apps.squads.tests.base import make_user
from apps.training import catalog
from apps.training.models import (
    Exercise,
    ProgramDayCompletion,
    ProgramEnrollment,
    TrainingEquipment,
    TrainingGoal,
    TrainingProgram,
    TrainingRoutine,
    TrainingSession,
)
from apps.training.services.program_service import ProgramService
from apps.training.tests.base import BASE, make_coach, session_url
from apps.training.tests.programs_base import ProgramTestBase, program_url

ITEM_KEYS = {
    "id", "slug", "name", "summary", "level", "access", "locked", "sport_ids", "goals",
    "weeks_count", "days_count", "days_per_week", "estimated_minutes", "equipment", "spaces",
    "thumb_url", "enrollment",
}
ENROLLMENT_KEYS = {
    "program_id", "name", "status", "done_days", "total_days", "progress", "current_day",
    "day_done", "completed", "id", "started_at", "completed_at",
}


def slugs(response):
    return [item["slug"] for item in response.data["data"]["results"]]


class ProgramListTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        self.ball_control = TrainingGoal.objects.get(key="ball_control")
        self.kickstart = self.make_program(
            "kickstart", [[self.basics, self.speed_day], [self.anywhere]], order=1,
            goals=[self.ball_control],
        )
        self.pro = self.make_program("pro-plan", [[self.pro_routine]], access=catalog.PRO, order=2)
        self.cricket_only = self.make_program("cricket-plan", [[self.anywhere]],
                                              sports=[self.cricket], order=3)
        self.everyone = self.make_program("every-sport", [[self.anywhere]], sports=[], order=4)
        self.hidden = self.make_program("hidden", [[self.anywhere]], published=False)

    def test_the_list_is_the_primary_sports_published_programs_in_order(self):
        response = self.client.get(program_url())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(slugs(response), ["kickstart", "pro-plan", "every-sport"])

        item = response.data["data"]["results"][0]
        self.assertEqual(set(item), ITEM_KEYS)
        self.assertEqual(item["id"], str(self.kickstart.id))
        self.assertEqual(item["name"], "Kickstart")
        self.assertEqual(item["summary"], "A plan")
        self.assertEqual((item["level"], item["access"], item["locked"]),
                         ("beginner", "free", False))
        self.assertEqual(item["sport_ids"], [str(self.football.id)])
        self.assertEqual(item["goals"], ["ball_control"])
        self.assertEqual((item["weeks_count"], item["days_count"], item["days_per_week"]),
                         (2, 3, 3))
        self.assertIsInstance(item["estimated_minutes"], int)
        self.assertEqual(item["estimated_minutes"] % 5, 0)
        self.assertIsNone(item["enrollment"])
        self.assertEqual(response.data["data"]["results"][2]["sport_ids"], [])  # every sport

    def test_the_sport_filter(self):
        response = self.client.get(program_url(), {"sport_id": str(self.cricket.id)})
        self.assertEqual(slugs(response), ["cricket-plan", "every-sport"])

        response = self.client.get(program_url(), {"sport_id": "nope"})
        self.assert_error(response, 400, "invalid", "sport_id")

    def test_equipment_is_the_union_and_spaces_where_every_day_fits(self):
        ball = TrainingEquipment.objects.get(key="ball")
        cones = TrainingEquipment.objects.get(key="cones")
        self.toe_taps.equipment.set([ball])
        self.sprint.equipment.set([cones, ball])
        Exercise.objects.filter(pk=self.toe_taps.pk).update(spaces=["home", "outdoor", "pitch"])
        Exercise.objects.filter(pk=self.sprint.pk).update(spaces=["outdoor", "pitch"])

        item = self.client.get(program_url()).data["data"]["results"][0]
        self.assertEqual(item["equipment"], ["ball", "cones"])
        self.assertEqual(item["spaces"], ["outdoor", "pitch"])

    def test_a_pro_program_is_locked_without_the_pro_library_but_listed(self):
        def pro_item():
            results = self.client.get(program_url()).data["data"]["results"]
            return next(item for item in results if item["slug"] == "pro-plan")

        self.assertFalse(pro_item()["locked"])  # plans off: everything open
        self.go_live()
        self.assertTrue(pro_item()["locked"])
        self.grant(self.player, "player_pro")
        self.assertFalse(pro_item()["locked"])

    def test_the_enrollment_shown_is_the_active_one_else_the_last_completed(self):
        def shown(slug):
            results = self.client.get(program_url()).data["data"]["results"]
            return next(item for item in results if item["slug"] == slug)["enrollment"]

        ProgramService.start(self.player, self.everyone)
        ProgramService.skip_day(self.player, self.everyone)
        completed = shown("every-sport")
        self.assertEqual(set(completed), ENROLLMENT_KEYS)
        self.assertEqual((completed["status"], completed["progress"]), ("completed", 1.0))
        self.assertIsNotNone(completed["completed_at"])
        self.assertIsNone(completed["current_day"])
        self.assertIsNone(completed["day_done"])
        self.assertFalse(completed["completed"])

        again, _ = ProgramService.start(self.player, self.everyone)
        active = shown("every-sport")
        self.assertEqual((active["id"], active["status"], active["done_days"]),
                         (str(again.id), "active", 0))

        ProgramService.leave(self.player, self.everyone)
        self.assertEqual(shown("every-sport")["id"], completed["id"])  # left is never shown

        ProgramService.start(self.player, self.kickstart)
        ProgramService.skip_day(self.player, self.kickstart)
        active = shown("kickstart")
        self.assertEqual((active["done_days"], active["total_days"], active["progress"]),
                         (1, 3, 0.3333))
        self.assertEqual(active["current_day"]["title"], "Speed day")

        friend = self.make_player("ravi")
        ProgramService.start(friend, self.pro)
        self.assertIsNone(shown("pro-plan"))  # someone else's

    def test_the_list_runs_a_constant_number_of_queries(self):
        # One enrollment shown in each measurement: an empty ``__in`` skips its query.
        ProgramService.start(self.player, self.kickstart)
        ProgramService.skip_day(self.player, self.kickstart)
        self.client.get(program_url())  # warm the plan cache
        with CaptureQueriesContext(connection) as few:
            self.client.get(program_url())

        for index in range(3):
            program = self.make_program(f"more-{index}", [[self.basics, self.speed_day],
                                                          [self.anywhere, self.basics]])
            ProgramService.start(self.player, program, switch=True)
            for _ in range(4):
                ProgramService.skip_day(self.player, program)  # completed: shown
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(program_url())
        self.assertEqual(len(slugs(response)), 6)
        self.assertEqual(len(many), len(few))


class ProgramDetailTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        self.program = self.make_program("kickstart", [[self.basics, self.speed_day],
                                                       [self.anywhere]])
        self.w1d1, self.w1d2, self.w2d1 = self.days_of(self.program)

    def detail(self, program=None):
        response = self.client.get(program_url(program or self.program))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_the_detail_before_starting(self):
        data = self.detail()
        self.assertEqual(set(data), ITEM_KEYS | {"description", "weeks"})
        self.assertEqual(data["description"], "First paragraph.\n\nSecond.")
        week = data["weeks"][0]
        self.assertEqual((week["number"], week["title"], week["notes"]),
                         (1, "Week 1 title", "Week 1 notes"))
        day = week["days"][0]
        self.assertEqual(day["id"], str(self.w1d1.id))
        self.assertEqual((day["order"], day["title"], day["notes"], day["state"]),
                         (1, "Basics", "Tip 1.1", "upcoming"))
        self.assertIsNone(day["completed_at"])
        self.assertIsNone(day["session_id"])
        routine = day["routine"]
        self.assertEqual(routine["id"], str(self.basics.id))
        self.assertEqual(routine["name"], "Basics")
        self.assertEqual(routine["exercises_count"], 2)
        self.assertEqual(routine["preview"], ["Toe taps", "Squats"])
        self.assertEqual((routine["locked"], routine["available"]), (False, True))
        self.assertIsInstance(routine["estimated_minutes"], int)
        self.assertEqual([len(week["days"]) for week in data["weeks"]], [2, 1])

    def test_each_days_state(self):
        ProgramService.start(self.player, self.program)
        session_id = self.log_day(self.w1d1).data["data"]["session"]["id"]
        ProgramService.skip_day(self.player, self.program)

        days = [day for week in self.detail()["weeks"] for day in week["days"]]
        self.assertEqual([day["state"] for day in days], ["done", "skipped", "current"])
        self.assertEqual(days[0]["session_id"], session_id)
        self.assertIsNotNone(days[0]["completed_at"])
        self.assertIsNone(days[1]["session_id"])
        self.assertIsNotNone(days[1]["completed_at"])
        self.assertIsNone(days[2]["completed_at"])

        # a restart reads from the new enrollment, not the old completions
        ProgramService.leave(self.player, self.program)
        ProgramService.start(self.player, self.program)
        days = [day for week in self.detail()["weeks"] for day in week["days"]]
        self.assertEqual([day["state"] for day in days], ["current", "upcoming", "upcoming"])

    def test_a_routine_unpublished_since_reads_as_unavailable(self):
        TrainingRoutine.objects.filter(pk=self.basics.pk).update(is_published=False)
        day = self.detail()["weeks"][0]["days"][0]
        self.assertFalse(day["routine"]["available"])

    def test_a_locked_program_is_fully_readable(self):
        pro = self.make_program("pro-plan", [[self.pro_routine]], access=catalog.PRO)
        self.go_live()
        data = self.detail(pro)
        self.assertTrue(data["locked"])
        self.assertTrue(data["weeks"][0]["days"][0]["routine"]["locked"])

    def test_an_unpublished_or_unknown_program_is_not_found(self):
        hidden = self.make_program("hidden", [[self.anywhere]], published=False)
        for program in (hidden, uuid.uuid4()):
            response = self.client.get(program_url(program))
            self.assert_error(response, 404, "not_found")
            self.assertEqual(response.data["data"]["errors"]["non_field_errors"],
                             "This program wasn't found.")


class ProgramWriteTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        self.program = self.make_program("kickstart", [[self.basics, self.speed_day]])
        self.other = self.make_program("other", [[self.anywhere]], name="Other plan")

    def test_start(self):
        response = self.start(self.program)
        self.assertEqual(response.status_code, 201, response.data)
        program = response.data["data"]["program"]
        self.assertEqual(program["id"], str(self.program.id))
        self.assertEqual(program["enrollment"]["status"], "active")
        self.assertEqual(program["enrollment"]["current_day"]["id"],
                         str(self.days_of(self.program)[0].id))
        self.assertEqual(program["weeks"][0]["days"][0]["state"], "current")

        again = self.start(self.program)
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["message"], "Already following")
        self.assertEqual(ProgramEnrollment.objects.filter(user=self.player).count(), 1)

    def test_another_program_needs_a_switch(self):
        self.start(self.program)
        response = self.start(self.other)
        self.assert_error(response, 409, "program_active")
        data = response.data["data"]
        self.assertEqual(data["active_program"],
                         {"id": str(self.program.id), "name": "Kickstart"})
        self.assertEqual(data["errors"]["non_field_errors"],
                         "You're following Kickstart. Switch to this program?")

        response = self.start(self.other, switch=True)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.enrollment(program=self.program).status, "left")
        self.assertEqual(self.enrollment(status="active").program, self.other)

    def test_switch_must_be_a_boolean(self):
        for value in ("yes", 1, None, ["true"]):
            response = self.start(self.program, switch=value)
            self.assert_error(response, 400, "invalid", "switch")
        self.assertFalse(ProgramEnrollment.objects.exists())

    def test_a_pro_program_is_refused_without_the_pro_library(self):
        pro = self.make_program("pro-plan", [[self.pro_routine]], access=catalog.PRO)
        self.go_live()
        response = self.start(pro)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["data"]["code"], "plan_required")
        self.assertEqual(response.data["data"]["feature"], "person.training_pro_library")
        self.assertFalse(ProgramEnrollment.objects.exists())

    def test_unknown_or_unpublished_is_not_found_everywhere(self):
        hidden = self.make_program("hidden", [[self.anywhere]], published=False)
        for program in (hidden, uuid.uuid4()):
            self.assert_error(self.start(program), 404, "not_found")
        for suffix in ("/skip-day", "/leave"):
            # not following it
            self.assert_error(self.client.post(program_url(self.program, suffix)), 404,
                              "not_found")
            self.assert_error(self.client.post(program_url(uuid.uuid4(), suffix)), 404,
                              "not_found")

    def test_skip_day(self):
        self.start(self.program)
        response = self.client.post(program_url(self.program, "/skip-day"))
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["summary"]["day_done"],
                         {"week": 1, "order": 1, "title": "Basics", "kind": "skipped"})
        self.assertEqual(data["summary"]["current_day"]["title"], "Speed day")
        self.assertFalse(data["summary"]["completed"])
        self.assertEqual(data["new_badges"], [])
        self.assertEqual([day["state"] for day in data["program"]["weeks"][0]["days"]],
                         ["skipped", "current"])

    def test_skipping_the_last_day_completes_and_earns_the_badge(self):
        call_command("seed_badges", stdout=StringIO())
        self.start(self.other)
        response = self.client.post(program_url(self.other, "/skip-day"))
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertTrue(data["summary"]["completed"])
        self.assertEqual(data["summary"]["status"], "completed")
        self.assertEqual([badge["key"] for badge in data["new_badges"]], ["program_finisher"])
        self.assertEqual(data["program"]["enrollment"]["status"], "completed")

    def test_leave(self):
        self.start(self.program)
        self.client.post(program_url(self.program, "/skip-day"))
        response = self.client.post(program_url(self.program, "/leave"))
        self.assertEqual(response.status_code, 200, response.data)
        program = response.data["data"]["program"]
        self.assertIsNone(program["enrollment"])  # a left one is never shown
        self.assertEqual([day["state"] for day in program["weeks"][0]["days"]],
                         ["upcoming", "upcoming"])
        self.assertEqual(len(self.completions(self.enrollment())), 1)  # kept
        self.assert_error(self.client.post(program_url(self.program, "/leave")), 404,
                          "not_found")

    def test_a_program_unpublished_since_can_still_be_skipped_and_left(self):
        self.start(self.program)
        TrainingProgram.objects.filter(pk=self.program.pk).update(is_published=False)
        self.assert_error(self.client.get(program_url(self.program)), 404, "not_found")
        response = self.client.post(program_url(self.program, "/skip-day"))
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(program_url(self.program, "/leave"))
        self.assertEqual(response.status_code, 200, response.data)

    def test_an_org_actor_is_told_to_switch_to_personal(self):
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        for response in (
            self.client.get(program_url()),
            self.client.get(program_url(self.program)),
            self.start(self.program),
            self.client.post(program_url(self.program, "/skip-day")),
            self.client.post(program_url(self.program, "/leave")),
        ):
            self.assert_error(response, 403, "switch_to_personal")

    def test_a_coach_is_players_only(self):
        self.auth(make_coach("coachy"))
        for response in (
            self.client.get(program_url()),
            self.client.get(program_url(self.program)),
            self.start(self.program),
            self.client.post(program_url(self.program, "/skip-day")),
            self.client.post(program_url(self.program, "/leave")),
        ):
            self.assert_error(response, 403, "players_only")
        self.assertFalse(ProgramEnrollment.objects.exists())


class SessionHookTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        call_command("seed_badges", stdout=StringIO())
        self.program = self.make_program("kickstart", [[self.basics, self.basics]])
        self.first, self.second = self.days_of(self.program)
        self.start(self.program)

    def test_the_current_day_counts(self):
        response = self.log_day(self.first)
        self.assertEqual(response.status_code, 201, response.data)
        program = response.data["data"]["program"]
        self.assertEqual(program["day_done"],
                         {"week": 1, "order": 1, "title": "Basics", "kind": "done"})
        self.assertEqual(program["current_day"]["id"], str(self.second.id))
        self.assertFalse(program["completed"])
        self.assertNotIn("program_finisher",
                         [badge["key"] for badge in response.data["data"]["new_badges"]])
        completion = ProgramDayCompletion.objects.get(day=self.first)
        self.assertEqual(str(completion.session_id), response.data["data"]["session"]["id"])

    def test_the_last_day_completes_and_earns_the_badge_in_the_same_answer(self):
        self.log_day(self.first)
        response = self.log_day(self.second)
        data = response.data["data"]
        self.assertTrue(data["program"]["completed"])
        self.assertEqual(data["program"]["status"], "completed")
        self.assertIn("program_finisher", [badge["key"] for badge in data["new_badges"]])

    def test_a_resend_counts_nothing_twice(self):
        client_id = uuid.uuid4()
        first = self.log_day(self.first, client_id=client_id)
        self.assertEqual(first.status_code, 201, first.data)
        again = self.log_day(self.first, client_id=client_id)
        self.assertEqual(again.status_code, 200, again.data)
        self.assertIsNone(again.data["data"]["program"])
        self.assertEqual(ProgramDayCompletion.objects.count(), 1)
        self.assertEqual(self.enrollment().current_day, self.second)

    def test_another_day_or_no_day_saves_the_session_and_counts_nothing(self):
        for day_id in (str(self.second.id), str(uuid.uuid4()), None, ""):
            response = self.log(self.basic_drill_sets(), program_day_id=day_id)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertIsNone(response.data["data"]["program"])
        response = self.log(self.basic_drill_sets())
        self.assertIsNone(response.data["data"]["program"])
        self.assertFalse(ProgramDayCompletion.objects.exists())

    def test_a_malformed_day_id_is_refused(self):
        for value in ("not-a-uuid", 12):
            response = self.log(self.basic_drill_sets(), program_day_id=value)
            self.assert_error(response, 400, "invalid", "program_day_id")
        self.assertFalse(TrainingSession.objects.exists())


class HomeTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        settings = self.settings_for()
        settings.goals.set([TrainingGoal.objects.get(key="ball_control")])
        self.plain = self.make_program("plain", [[self.anywhere]], order=1)
        self.goal_match = self.make_program(
            "goal-match", [[self.basics]], order=5,
            goals=[TrainingGoal.objects.get(key="ball_control")],
        )
        self.pro = self.make_program("pro-plan", [[self.pro_routine]], access=catalog.PRO,
                                     order=0)
        self.make_program("cricket-plan", [[self.anywhere]], sports=[self.cricket])
        self.make_program("hidden", [[self.anywhere]], published=False)

    def home(self):
        response = self.client.get(f"{BASE}/home")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_suggestions_rank_goals_then_order_and_free_first_without_pro(self):
        data = self.home()
        self.assertIsNone(data["program"])
        self.assertEqual([item["slug"] for item in data["programs_suggested"]],
                         ["goal-match", "pro-plan", "plain"])
        self.assertEqual(set(data["programs_suggested"][0]), ITEM_KEYS)

        self.go_live()
        self.assertEqual([item["slug"] for item in self.home()["programs_suggested"]],
                         ["goal-match", "plain", "pro-plan"])

    def test_at_most_four_suggestions(self):
        for index in range(3):
            self.make_program(f"more-{index}", [[self.anywhere]], order=10 + index)
        self.assertEqual(len(self.home()["programs_suggested"]), 4)

    def test_an_active_program_replaces_the_suggestions(self):
        ProgramService.start(self.player, self.goal_match)
        data = self.home()
        self.assertEqual(data["programs_suggested"], [])
        program = data["program"]
        self.assertEqual((program["program_id"], program["status"], program["done_days"],
                          program["total_days"]), (str(self.goal_match.id), "active", 0, 1))
        self.assertEqual(program["current_day"]["title"], "Basics")
        routine = program["routine"]
        self.assertEqual((routine["id"], routine["name"], routine["exercises_count"]),
                         (str(self.basics.id), "Basics", 2))
        self.assertIsInstance(routine["estimated_minutes"], int)

        ProgramService.skip_day(self.player, self.goal_match)  # completed
        data = self.home()
        self.assertIsNone(data["program"])
        self.assertEqual(len(data["programs_suggested"]), 3)

    def test_home_still_needs_a_player(self):
        self.auth(make_user("scouty", role=User.Role.SCOUT))
        self.assert_error(self.client.get(f"{BASE}/home"), 403, "players_only")
        self.auth(self.player)
        self.assertEqual(self.client.get(session_url()).status_code, 200)
