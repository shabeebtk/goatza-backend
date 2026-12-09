"""ProgramService: start, switch, moving on, skip, leave, the race, never undone, the purge."""

import datetime
import threading
import time
import uuid
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command
from apps.accounts.models import User
from apps.billing.errors import PlanError
from apps.training import catalog
from apps.training.errors import TrainingError
from apps.training.models import (
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    ProgramWeek,
    TrainingProgram,
    TrainingRoutine,
    TrainingSession,
)
from apps.training.services import program_service
from apps.training.services.program_service import ProgramService
from apps.training.tests.base import session_url
from apps.training.tests.programs_base import ProgramTestBase


class StartTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        self.program = self.make_program("kickstart", [[self.basics, self.speed_day], [self.anywhere]])
        self.other = self.make_program("other", [[self.anywhere]], name="Other plan")
        self.pro = self.make_program("pro", [[self.pro_routine]], access=catalog.PRO)

    def test_start_puts_the_player_on_the_first_day(self):
        enrollment, created = ProgramService.start(self.player, self.program)
        self.assertTrue(created)
        self.assertEqual(enrollment.status, "active")
        self.assertEqual(enrollment.current_day, self.days_of(self.program)[0])
        self.assertIsNotNone(enrollment.started_at)

    def test_an_unpublished_or_unknown_program_is_not_found(self):
        self.program.is_published = False
        self.program.save()
        for program in (self.program, str(uuid.uuid4()), "not-an-id"):
            with self.assertRaises(TrainingError) as caught:
                ProgramService.start(self.player, program)
            self.assertEqual(caught.exception.code, "not_found")

    def test_a_pro_program_needs_the_pro_library_once_plans_are_live(self):
        # plans off: everything open
        ProgramService.start(self.player, self.pro)
        ProgramService.leave(self.player, self.pro)

        self.go_live()
        with self.assertRaises(PlanError):
            ProgramService.start(self.player, self.pro)
        self.assertFalse(self.enrollment(status="active"))

        self.grant(self.player, "player_pro")
        _, created = ProgramService.start(self.player, self.pro)
        self.assertTrue(created)

    def test_another_active_program_needs_a_switch(self):
        first, _ = ProgramService.start(self.player, self.program)
        with self.assertRaises(TrainingError) as caught:
            ProgramService.start(self.player, self.other)
        error = caught.exception
        self.assertEqual((error.code, error.status_code), ("program_active", 409))
        self.assertEqual(error.message, "You're following Kickstart. Switch to this program?")
        self.assertEqual(error.extra["active_program"],
                         {"id": str(self.program.id), "name": "Kickstart"})

        second, created = ProgramService.start(self.player, self.other, switch=True)
        self.assertTrue(created)
        first.refresh_from_db()
        self.assertEqual(first.status, "left")
        self.assertIsNotNone(first.left_at)
        self.assertIsNone(first.current_day)
        self.assertEqual(ProgramEnrollment.objects.filter(user=self.player, status="active").get(), second)

    def test_the_same_program_again_is_idempotent(self):
        first, _ = ProgramService.start(self.player, self.program)
        again, created = ProgramService.start(self.player, self.program, switch=True)
        self.assertFalse(created)
        self.assertEqual(again, first)
        self.assertEqual(ProgramEnrollment.objects.filter(user=self.player).count(), 1)

    def test_a_started_pro_program_is_not_refused_after_a_downgrade(self):
        ProgramService.start(self.player, self.pro)  # plans off
        self.go_live()
        enrollment, created = ProgramService.start(self.player, self.pro)
        self.assertFalse(created)
        summary = ProgramService.skip_day(self.player, self.pro)  # moving on is never gated
        self.assertTrue(summary["completed"])

    def test_restarting_after_completed_or_left_is_a_new_enrollment(self):
        first, _ = ProgramService.start(self.player, self.other)
        ProgramService.skip_day(self.player, self.other)
        first.refresh_from_db()
        self.assertEqual(first.status, "completed")

        second, created = ProgramService.start(self.player, self.other)
        self.assertTrue(created)
        self.assertNotEqual(second.id, first.id)
        self.assertEqual(second.current_day, self.days_of(self.other)[0])
        self.assertEqual(self.completions(second), [])

        ProgramService.leave(self.player, self.other)
        third, created = ProgramService.start(self.player, self.other)
        self.assertTrue(created)
        self.assertEqual(ProgramEnrollment.objects.filter(user=self.player).count(), 3)

    def test_a_program_without_days_cannot_be_started(self):
        empty = TrainingProgram(slug="empty", name="Empty", level="beginner", is_published=True)
        empty.save()
        with self.assertRaises(TrainingError) as caught:
            ProgramService.start(self.player, empty)
        self.assertEqual(caught.exception.code, "not_found")

    def test_the_database_holds_one_active_program(self):
        day = self.days_of(self.program)[0]
        ProgramService.start(self.player, self.program)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProgramEnrollment.objects.bulk_create([
                ProgramEnrollment(user=self.player, program=self.program, current_day=day)
            ])


class MovingOnTests(ProgramTestBase):

    def setUp(self):
        super().setUp()
        self.program = self.make_program(
            "kickstart", [[self.basics, self.speed_day], [self.anywhere]]
        )
        self.w1d1, self.w1d2, self.w2d1 = self.days_of(self.program)
        self.enrollment_row, _ = ProgramService.start(self.player, self.program)

    def session(self):
        started = timezone.now() - datetime.timedelta(hours=1)
        session = TrainingSession(
            user=self.player, client_id=uuid.uuid4(), name="S", started_at=started,
            ended_at=started + datetime.timedelta(minutes=30), duration_seconds=1800,
            local_date=self.today, timezone="Asia/Kolkata",
        )
        session.save()
        return session

    def test_only_the_current_day_counts(self):
        for day_id in (self.w1d2.id, self.w2d1.id, uuid.uuid4(), "junk", None, ""):
            self.assertIsNone(
                ProgramService.complete_day_from_session(self.player, self.session(), day_id)
            )
        self.assertEqual(self.completions(self.enrollment_row), [])

        other_player = self.make_player("ravi")
        self.assertIsNone(ProgramService.complete_day_from_session(
            other_player, self.session(), self.w1d1.id
        ))

    def test_the_order_runs_across_weeks_and_the_last_day_completes(self):
        session = self.session()
        summary = ProgramService.complete_day_from_session(self.player, session, self.w1d1.id)
        self.assertEqual(summary["day_done"],
                         {"week": 1, "order": 1, "title": "Basics", "kind": "done"})
        self.assertEqual(summary["current_day"],
                         {"id": str(self.w1d2.id), "week": 1, "order": 2, "title": "Speed day"})
        self.assertEqual((summary["done_days"], summary["total_days"]), (1, 3))
        self.assertEqual(summary["progress"], 0.3333)
        self.assertFalse(summary["completed"])
        self.assertEqual(summary["status"], "active")

        summary = ProgramService.complete_day_from_session(self.player, self.session(), self.w1d2.id)
        self.assertEqual(summary["current_day"]["week"], 2)

        summary = ProgramService.complete_day_from_session(self.player, self.session(), self.w2d1.id)
        self.assertTrue(summary["completed"])
        self.assertEqual(summary["status"], "completed")
        self.assertIsNone(summary["current_day"])
        self.assertEqual(summary["progress"], 1.0)
        self.enrollment_row.refresh_from_db()
        self.assertEqual(self.enrollment_row.status, "completed")
        self.assertIsNotNone(self.enrollment_row.completed_at)
        self.assertEqual(self.completions(self.enrollment_row),
                         [(1, 1, "done"), (1, 2, "done"), (2, 1, "done")])
        completion = ProgramDayCompletion.objects.get(day=self.w1d1)
        self.assertEqual(completion.session, session)

    def test_moving_on_is_forward_only_past_days_with_a_completion(self):
        # A day added later BEHIND the player is not part of their run.
        ProgramService.skip_day(self.player, self.program)           # W1D1
        ProgramService.skip_day(self.player, self.program)           # W1D2 → on W2D1
        ProgramDay(week=self.w1d1.week, order=3, routine=self.anywhere).save()
        summary = ProgramService.skip_day(self.player, self.program)
        self.assertTrue(summary["completed"])
        self.assertEqual(summary["total_days"], 4)
        self.assertEqual(summary["done_days"], 3)
        self.assertEqual(summary["progress"], 1.0)  # completed reads as 1

    def test_skip_moves_on_like_a_done_day(self):
        summary = ProgramService.skip_day(self.player, self.program)
        self.assertEqual(summary["day_done"]["kind"], "skipped")
        self.assertEqual(summary["current_day"]["id"], str(self.w1d2.id))
        self.assertIsNone(ProgramDayCompletion.objects.get(day=self.w1d1).session)

        ProgramService.skip_day(self.player, self.program)
        summary = ProgramService.skip_day(self.player, self.program)
        self.assertTrue(summary["completed"])
        self.assertEqual(self.completions(self.enrollment_row),
                         [(1, 1, "skipped"), (1, 2, "skipped"), (2, 1, "skipped")])

        with self.assertRaises(TrainingError) as caught:
            ProgramService.skip_day(self.player, self.program)  # not active any more
        self.assertEqual(caught.exception.code, "not_found")

    def test_leave(self):
        ProgramService.skip_day(self.player, self.program)
        left = ProgramService.leave(self.player, self.program)
        self.assertEqual(left.status, "left")
        self.assertIsNotNone(left.left_at)
        self.assertIsNone(left.current_day)
        self.assertEqual(self.completions(left), [(1, 1, "skipped")])  # kept

        for action in (ProgramService.leave, ProgramService.skip_day):
            with self.assertRaises(TrainingError) as caught:
                action(self.player, self.program)
            self.assertEqual(caught.exception.code, "not_found")

    def test_a_program_unpublished_after_starting_keeps_working(self):
        TrainingProgram.objects.filter(pk=self.program.pk).update(is_published=False)
        TrainingRoutine.objects.filter(pk=self.basics.pk).update(is_published=False)
        summary = ProgramService.complete_day_from_session(self.player, self.session(), self.w1d1.id)
        self.assertIsNotNone(summary)
        ProgramService.skip_day(self.player, self.program)
        ProgramService.leave(self.player, self.program)


class NeverUndoneTests(ProgramTestBase):

    def test_deleting_the_session_keeps_the_completion(self):
        program = self.make_program("kickstart", [[self.basics, self.speed_day]])
        first = self.days_of(program)[0]
        self.assertEqual(self.start(program).status_code, 201)
        data = self.log_day(first).data["data"]
        session_id = data["session"]["id"]
        self.assertEqual(data["program"]["day_done"]["week"], 1)

        response = self.client.post(session_url(session_id, "/delete"))
        self.assertEqual(response.status_code, 200, response.data)

        completion = ProgramDayCompletion.objects.get(day=first)
        self.assertEqual(completion.kind, "done")
        self.assertEqual(str(completion.session_id), session_id)  # soft delete: the link stays
        enrollment = self.enrollment()
        self.assertEqual(enrollment.current_day, self.days_of(program)[1])

        # ...and the read says there is no session to open
        detail = self.client.get(f"/training/programs/{program.id}").data["data"]
        day = detail["weeks"][0]["days"][0]
        self.assertEqual(day["state"], "done")
        self.assertIsNone(day["session_id"])

        # a hard delete (the purge) sets it null
        TrainingSession.objects.filter(id=session_id).delete()
        completion.refresh_from_db()
        self.assertIsNone(completion.session_id)


class PurgeTests(ProgramTestBase):

    def test_the_purge_removes_enrollments_and_completions_only(self):
        program = self.make_program("kickstart", [[self.basics, self.speed_day]])
        other = self.make_program("other", [[self.anywhere]])
        ProgramService.start(self.player, other)
        ProgramService.skip_day(self.player, other)                    # completed, 1 completion
        ProgramService.start(self.player, program)
        self.log_day(self.days_of(program)[0])                         # 1 completion with a session

        friend = self.make_player("ravi")
        ProgramService.start(friend, program)
        ProgramService.skip_day(friend, program)

        counts = Command()._purge(User.objects.get(pk=self.player.pk))
        self.assertEqual(counts["program_completions"], 2)
        self.assertEqual(counts["program_enrollments"], 2)
        self.assertFalse(ProgramEnrollment.objects.filter(user=self.player).exists())
        self.assertFalse(ProgramDayCompletion.objects.filter(enrollment__user=self.player).exists())

        # Goatza's programs, and everyone else's progress, stay
        self.assertEqual(TrainingProgram.objects.count(), 2)
        self.assertEqual(ProgramWeek.objects.count(), 2)
        self.assertEqual(ProgramDay.objects.count(), 3)
        self.assertEqual(ProgramEnrollment.objects.filter(user=friend).count(), 1)
        self.assertEqual(ProgramDayCompletion.objects.filter(enrollment__user=friend).count(), 1)


class StartRaceTests(TransactionTestCase):
    """Two starts at once leave ONE active enrollment: the second waits on the player's lock.

    No ``serialized_rollback``: after another TransactionTestCase's flush the
    content types come back with new ids, and reloading the serialized ones
    then collides with them. Nothing here needs the migrations' seed data.
    """

    def test_a_concurrent_double_start_leaves_one_active(self):
        player = User.objects.create_user(
            email="race@example.com", password="pass1234", username="race_player",
            role=User.Role.PLAYER,
        )
        routine = TrainingRoutine(slug="race-routine", name="Race routine", is_published=True)
        routine.save()
        programs = []
        for slug in ("race-a", "race-b"):
            program = TrainingProgram(slug=slug, name=slug, level="beginner", is_published=True)
            program.save()
            week = ProgramWeek(program=program, number=1)
            week.save()
            ProgramDay(week=week, order=1, routine=routine).save()
            programs.append(program)

        original = program_service.lock_user

        def slow_lock(user):
            locked = original(user)
            time.sleep(0.3)  # hold it: the other start must wait here
            return locked

        barrier = threading.Barrier(2)
        results, errors = [], []

        def run(program):
            try:
                barrier.wait()
                results.append(ProgramService.start(player, program))
            except TrainingError as exc:
                errors.append(exc.code)
            except Exception as exc:  # pragma: no cover - the failure being guarded against
                errors.append(repr(exc))
            finally:
                connection.close()

        with patch.object(program_service, "lock_user", side_effect=slow_lock):
            # the same program twice: one created, one returned
            threads = [threading.Thread(target=run, args=(programs[0],)) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(sorted(created for _, created in results), [False, True])
            self.assertEqual(ProgramEnrollment.objects.filter(user=player, status="active").count(), 1)

            ProgramEnrollment.objects.filter(user=player).delete()
            results.clear()
            barrier = threading.Barrier(2)

            # two different programs at once, no switch: one starts, one is refused
            threads = [threading.Thread(target=run, args=(program,)) for program in programs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, ["program_active"])
        self.assertEqual(len(results), 1)
        self.assertEqual(ProgramEnrollment.objects.filter(user=player, status="active").count(), 1)
