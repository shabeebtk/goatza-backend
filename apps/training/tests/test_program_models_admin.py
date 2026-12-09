"""Programs: the models, the cross-row rules, the admin forms and the import."""

import json
import os
import tempfile
from io import StringIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db.models import ProtectedError
from django.forms.models import inlineformset_factory
from django.test import Client, override_settings

from apps.training import catalog, program_rules
from apps.training.admin import (
    ProgramDayFormSet,
    ProgramWeekFormSet,
    TrainingProgramAdminForm,
)
from apps.training.models import (
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    ProgramWeek,
    TrainingProgram,
    TrainingRoutine,
)
from apps.training.services.program_service import ProgramService
from apps.training.tests.programs_base import ProgramTestBase

STARTER = os.path.join("apps", "training", "data", "library_starter.json")
KEEP_MESSAGE = "Unpublish the program instead, or add a new day."


def run(*args):
    out = StringIO()
    call_command(*args, stdout=out)
    return out.getvalue()


class RoutineRuleTests(ProgramTestBase):
    """Rule 1 and 2: official, published, Pro only in a Pro program, covering the sports."""

    def problems(self, routine, *, access=catalog.FREE, sports=None, setting=True):
        sport_ids = {self.football.id} if sports is None else {sport.id for sport in sports}
        return program_rules.routine_problems(
            routine, program_access=access, program_sport_ids=sport_ids, setting=setting,
        )

    def test_a_good_routine_has_no_problem(self):
        self.assertEqual(self.problems(self.basics), [])
        self.assertEqual(self.problems(self.anywhere), [])  # every sport covers Football
        self.assertEqual(self.problems(self.pro_routine, access=catalog.PRO), [])

    def test_a_players_own_routine_is_refused(self):
        own = TrainingRoutine(owner=self.player, name="Mine")
        own.save()
        self.assertIn("isn't a Goatza routine", self.problems(own)[0])

    def test_an_unpublished_routine_is_refused_only_when_it_is_being_set(self):
        TrainingRoutine.objects.filter(pk=self.basics.pk).update(is_published=False)
        self.basics.refresh_from_db()
        self.assertIn("isn't published", " ".join(self.problems(self.basics)))
        self.assertEqual(self.problems(self.basics, setting=False), [])

    def test_a_pro_routine_in_a_free_program(self):
        self.assertIn("is a Pro routine", " ".join(self.problems(self.pro_routine)))

    def test_a_routine_outside_the_programs_sports(self):
        cricket_only = self.official_routine("nets", "Nets", [self.squats], sports=[self.cricket])
        self.assertIn("doesn't cover every sport", " ".join(self.problems(cricket_only)))
        # a program for EVERY sport needs routines for every sport
        self.assertIn("doesn't cover every sport", " ".join(self.problems(self.basics, sports=[])))
        self.assertEqual(self.problems(self.anywhere, sports=[]), [])


class ShapeRuleTests(ProgramTestBase):

    def test_weeks_and_days_are_numbered_without_a_gap(self):
        self.assertEqual(program_rules.shape_problems({1: [1, 2], 2: [1]}, published=True), [])
        self.assertIn(program_rules.WEEK_GAP,
                      program_rules.shape_problems({1: [1], 3: [1]}, published=True))
        self.assertIn(program_rules.DAY_GAP.format(week=1),
                      program_rules.shape_problems({1: [1, 3]}, published=True))
        self.assertIn(program_rules.TOO_MANY_DAYS.format(week=1),
                      program_rules.shape_problems({1: list(range(1, 9))}, published=True))

    def test_an_empty_program(self):
        self.assertIn(program_rules.NO_DAYS,
                      program_rules.shape_problems({}, published=False, require_days=True))
        self.assertIn(program_rules.NO_DAYS, program_rules.shape_problems({1: []}, published=True))
        # a draft in the admin: weeks before their days
        self.assertEqual(program_rules.shape_problems({1: [], 2: []}, published=False), [])
        self.assertIn(program_rules.EMPTY_WEEK.format(week=2),
                      program_rules.shape_problems({1: [1], 2: []}, published=True))


class ModelTests(ProgramTestBase):

    def test_a_day_uses_an_official_routine(self):
        program = self.make_program("plan", [[self.basics]])
        own = TrainingRoutine(owner=self.player, name="Mine")
        own.save()
        week = program.weeks.get()
        with self.assertRaises(ValidationError):
            ProgramDay(week=week, order=2, routine=own).save()

    def test_ranges_and_uniques(self):
        program = self.make_program("plan", [[self.basics]])
        with self.assertRaises(ValidationError):
            ProgramWeek(program=program, number=25).save()
        with self.assertRaises(ValidationError):
            ProgramWeek(program=program, number=1).save()  # (program, number) taken
        week = program.weeks.get()
        with self.assertRaises(ValidationError):
            ProgramDay(week=week, order=8, routine=self.basics).save()
        with self.assertRaises(ValidationError):
            ProgramDay(week=week, order=1, routine=self.basics).save()
        with self.assertRaises(ValidationError):
            TrainingProgram(slug="x", name="X", level="beginner", days_per_week=8).save()
        with self.assertRaises(ValidationError):
            TrainingProgram(slug="y", name="Y", level="").save()

    def test_a_day_with_completions_or_someones_current_day_is_protected(self):
        program = self.make_program("plan", [[self.basics, self.speed_day]])
        first, second = self.days_of(program)
        enrollment, _ = ProgramService.start(self.player, program)
        with self.assertRaises(ProtectedError):
            first.delete()  # the current day
        ProgramService.skip_day(self.player, program)
        with self.assertRaises(ProtectedError):
            first.delete()  # completions
        with self.assertRaises(ProtectedError):
            second.delete()  # the current day now
        with self.assertRaises(ProtectedError):
            program.delete()  # someone followed it
        with self.assertRaises(ProtectedError):
            self.basics.delete()  # a routine in a program

    def test_the_enrollment_holds_its_own_shape(self):
        program = self.make_program("plan", [[self.basics]])
        day = self.days_of(program)[0]
        with self.assertRaises(ValidationError):
            ProgramEnrollment(user=self.player, program=program).save()  # active, no day
        with self.assertRaises(ValidationError):
            ProgramEnrollment(user=self.player, program=program, status="completed",
                              current_day=day).save()
        other = self.make_program("other", [[self.anywhere]])
        with self.assertRaises(ValidationError):
            ProgramEnrollment(user=self.player, program=other, current_day=day).save()


# ---------------------------------------------------------------------------
# the admin
# ---------------------------------------------------------------------------

class AdminFormTests(ProgramTestBase):

    def day_formset(self, week, rows):
        """``rows``: ``[(order, routine, delete)]``; existing days first, in order."""
        FormSet = inlineformset_factory(
            ProgramWeek, ProgramDay, formset=ProgramDayFormSet,
            fields=("order", "routine", "title", "notes"), extra=0, can_delete=True,
        )
        existing = list(week.days.order_by("order"))
        data = {
            "days-TOTAL_FORMS": str(len(rows)),
            "days-INITIAL_FORMS": str(len(existing)),
            "days-MIN_NUM_FORMS": "0",
            "days-MAX_NUM_FORMS": "1000",
        }
        for index, (order, routine, delete) in enumerate(rows):
            if index < len(existing):
                data[f"days-{index}-id"] = str(existing[index].id)
            data[f"days-{index}-week"] = str(week.id)
            data[f"days-{index}-order"] = str(order)
            data[f"days-{index}-routine"] = str(routine.id)
            if delete:
                data[f"days-{index}-DELETE"] = "on"
        return FormSet(data, instance=week, prefix="days")

    def week_formset(self, program, rows):
        """``rows``: ``[(number, delete)]``; existing weeks first, in order."""
        FormSet = inlineformset_factory(
            TrainingProgram, ProgramWeek, formset=ProgramWeekFormSet,
            fields=("number", "title", "notes"), extra=0, can_delete=True,
        )
        existing = list(program.weeks.order_by("number"))
        data = {
            "weeks-TOTAL_FORMS": str(len(rows)),
            "weeks-INITIAL_FORMS": str(len(existing)),
            "weeks-MIN_NUM_FORMS": "0",
            "weeks-MAX_NUM_FORMS": "1000",
        }
        for index, (number, delete) in enumerate(rows):
            if index < len(existing):
                data[f"weeks-{index}-id"] = str(existing[index].id)
            data[f"weeks-{index}-program"] = str(program.id)
            data[f"weeks-{index}-number"] = str(number)
            if delete:
                data[f"weeks-{index}-DELETE"] = "on"
        return FormSet(data, instance=program, prefix="weeks")

    def errors(self, formset):
        self.assertFalse(formset.is_valid())
        return " ".join(str(error) for error in formset.non_form_errors())

    def test_days_can_be_added_in_order(self):
        program = self.make_program("plan", [[self.basics]])
        week = program.weeks.get()
        formset = self.day_formset(week, [(1, self.basics, False), (2, self.speed_day, False)])
        self.assertTrue(formset.is_valid(), formset.non_form_errors() or formset.errors)
        formset.save()
        self.assertEqual(week.days.count(), 2)

    def test_the_day_rules(self):
        program = self.make_program("plan", [[self.basics]])
        week = program.weeks.get()
        self.assertIn("no gap", self.errors(
            self.day_formset(week, [(1, self.basics, False), (3, self.speed_day, False)])
        ))
        self.assertIn("is a Pro routine", self.errors(
            self.day_formset(week, [(1, self.basics, False), (2, self.pro_routine, False)])
        ))
        cricket_only = self.official_routine("nets", "Nets", [self.squats], sports=[self.cricket])
        self.assertIn("doesn't cover every sport", self.errors(
            self.day_formset(week, [(1, self.basics, False), (2, cricket_only, False)])
        ))
        hidden = self.official_routine("hidden", "Hidden", [self.squats], sports=[self.football])
        TrainingRoutine.objects.filter(pk=hidden.pk).update(is_published=False)
        self.assertIn("isn't published", self.errors(
            self.day_formset(week, [(1, self.basics, False), (2, hidden, False)])
        ))
        # a published program's week needs a day
        self.assertIn("has no days", self.errors(self.day_formset(week, [(1, self.basics, True)])))

    def test_an_unchanged_day_whose_routine_was_unpublished_still_saves(self):
        program = self.make_program("plan", [[self.basics]])
        week = program.weeks.get()
        TrainingRoutine.objects.filter(pk=self.basics.pk).update(is_published=False)
        formset = self.day_formset(week, [(1, self.basics, False), (2, self.speed_day, False)])
        self.assertTrue(formset.is_valid(), formset.non_form_errors() or formset.errors)

    def test_a_protected_day_cannot_be_removed(self):
        program = self.make_program("plan", [[self.basics, self.speed_day]])
        week = program.weeks.get()
        ProgramService.start(self.player, program)

        # someone's current day (removing Day 1, Day 2 becomes Day 1)
        message = self.errors(
            self.day_formset(week, [(1, self.basics, True), (1, self.speed_day, False)])
        )
        self.assertIn("Week 1 · Day 1 can't be removed: it's a player's current day", message)
        self.assertIn(KEEP_MESSAGE, message)

        # completions
        ProgramService.skip_day(self.player, program)
        message = self.errors(
            self.day_formset(week, [(1, self.basics, True), (1, self.speed_day, False)])
        )
        self.assertIn("players have completed it", message)
        self.assertIn(KEEP_MESSAGE, message)

    def test_the_week_rules(self):
        program = self.make_program("plan", [[self.basics], [self.speed_day]])
        self.assertIn("Weeks must be numbered", self.errors(
            self.week_formset(program, [(1, False), (3, False)])
        ))
        # removing week 2 is fine; week 1 then has to stay week 1
        formset = self.week_formset(program, [(1, False), (2, True)])
        self.assertTrue(formset.is_valid(), formset.non_form_errors())
        # a new, empty week can't go into a published program
        self.assertIn("has no days", self.errors(
            self.week_formset(program, [(1, False), (2, False), (3, False)])
        ))

    def test_a_week_with_a_protected_day_cannot_be_removed(self):
        program = self.make_program("plan", [[self.basics], [self.speed_day]])
        ProgramService.start(self.player, program)
        ProgramService.skip_day(self.player, program)  # now on Week 2 · Day 1
        message = self.errors(self.week_formset(program, [(1, False), (2, True)]))
        self.assertIn("Week 2 · Day 1 can't be removed", message)
        self.assertIn(KEEP_MESSAGE, message)

    def test_the_program_form_checks_every_day_against_new_access_and_sports(self):
        program = self.make_program("plan", [[self.pro_routine]], access=catalog.PRO)

        def form(**changes):
            data = {
                "slug": program.slug, "name": program.name, "summary": "", "description": "",
                "sports": [str(self.football.id)], "level": "beginner", "goals": [],
                "access": catalog.PRO, "order": "0", "days_per_week": "3",
            }
            data.update(changes)
            return TrainingProgramAdminForm(data, instance=program)

        self.assertTrue(form().is_valid(), form().errors)
        made_free = form(access=catalog.FREE)
        self.assertFalse(made_free.is_valid())
        self.assertIn("is a Pro routine", " ".join(made_free.non_field_errors()))
        for_every_sport = form(sports=[])
        self.assertFalse(for_every_sport.is_valid())
        self.assertIn("doesn't cover every sport", " ".join(for_every_sport.non_field_errors()))


# The plain static storage, for the reason apps/pwa/tests/test_admin.py gives:
# the settings' Manifest storage raises on any static file collectstatic has not
# written, which is every file on a fresh checkout or in CI.
@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    },
)
class AdminPageTests(ProgramTestBase):
    """The pages render (the annotations, the inlines, the read-only enrollments)."""

    def test_the_program_pages_render(self):
        admin_user = get_user_model().objects.create_superuser(
            email="founder@example.com", password="pass1234"
        )
        program = self.make_program("plan", [[self.basics, self.speed_day], [self.anywhere]])
        enrollment, _ = ProgramService.start(self.player, program)
        browser = Client()
        browser.force_login(admin_user)

        pages = [
            "/admin/training/trainingprogram/",
            f"/admin/training/trainingprogram/{program.id}/change/",
            f"/admin/training/programweek/{program.weeks.first().id}/change/",
            "/admin/training/programenrollment/",
            f"/admin/training/programenrollment/{enrollment.id}/change/",
        ]
        for url in pages:
            response = browser.get(url)
            self.assertEqual(response.status_code, 200, url)
        listing = browser.get("/admin/training/trainingprogram/").content.decode()
        self.assertIn("2 / 3", listing)  # weeks / days

        # the week page adds and deletes no week (that is the program's page)
        self.assertEqual(browser.get("/admin/training/programweek/add/").status_code, 403)


# ---------------------------------------------------------------------------
# the import
# ---------------------------------------------------------------------------

class ProgramImportTests(ProgramTestBase):

    def write(self, programs):
        data = {"version": 1, "programs": programs}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(data, handle)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def row(self, plan, /, **fields):
        """``plan``: ``[[routine slug, …], …]``; ``fields`` override the row (``weeks`` too)."""
        row = {
            "slug": "kickstart", "name": "Kickstart", "summary": "Short", "description": "Long",
            "sports": ["Football"], "level": "beginner", "access": "free",
            "goals": ["ball_control"], "order": 5, "days_per_week": 3,
            "weeks": [
                {"number": number, "title": f"W{number}", "notes": f"Notes {number}",
                 "days": [{"routine": slug, "notes": f"tip {slug}"} for slug in slugs]}
                for number, slugs in enumerate(plan, start=1)
            ],
        }
        row.update(fields)
        return row

    def test_it_creates_a_program(self):
        path = self.write([self.row([["basics", "speed-day"], ["anywhere"]])])
        output = run("import_training_library", path, "--publish")
        self.assertIn("programs: 1 created, 0 updated, 0 skipped", output)
        program = TrainingProgram.objects.get(slug="kickstart")
        self.assertTrue(program.is_published)
        self.assertEqual(program.order, 5)
        self.assertEqual(list(program.sports.all()), [self.football])
        self.assertEqual(list(program.goals.values_list("key", flat=True)), ["ball_control"])
        self.assertEqual(
            [(day.week.number, day.order, day.routine.slug, day.notes) for day in self.days_of(program)],
            [(1, 1, "basics", "tip basics"), (1, 2, "speed-day", "tip speed-day"),
             (2, 1, "anywhere", "tip anywhere")],
        )

    def test_an_update_happens_in_place_and_keeps_referenced_rows(self):
        path = self.write([self.row([["basics", "speed-day", "anywhere"], ["anywhere"], ["basics"]])])
        run("import_training_library", path, "--publish")
        program = TrainingProgram.objects.get(slug="kickstart")
        before = {(day.week.number, day.order): day.id for day in self.days_of(program)}

        ProgramService.start(self.player, program)
        ProgramService.skip_day(self.player, program)   # W1D1 skipped, on W1D2
        enrollment = self.enrollment()

        # Week 1 loses its days 2 and 3, Week 3 goes; Week 1 Day 1 changes routine.
        path = self.write([self.row([["anywhere"], ["anywhere"]], name="Kickstart 2")])
        output = run("import_training_library", path, "--publish")
        self.assertIn("programs: 0 created, 1 updated, 0 skipped", output)
        self.assertIn("program kickstart: Week 1 · Day 2 kept: someone's current day", output)

        program.refresh_from_db()
        self.assertEqual(program.name, "Kickstart 2")
        after = {(day.week.number, day.order): day for day in self.days_of(program)}
        # in place: the same rows (ids), the completion and the current day intact
        self.assertEqual(after[(1, 1)].id, before[(1, 1)])
        self.assertEqual(after[(1, 1)].routine, self.anywhere)
        self.assertEqual(after[(1, 2)].id, before[(1, 2)])           # kept
        self.assertNotIn((1, 3), after)                              # nothing pointed at it
        self.assertNotIn((3, 1), after)                              # nor at Week 3
        self.assertEqual(self.completions(enrollment), [(1, 1, "skipped")])
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.current_day_id, before[(1, 2)])

    def test_a_removed_week_with_completions_is_kept_and_reported(self):
        path = self.write([self.row([["basics"], ["anywhere"]])])
        run("import_training_library", path, "--publish")
        program = TrainingProgram.objects.get(slug="kickstart")
        ProgramService.start(self.player, program)
        ProgramService.skip_day(self.player, program)
        ProgramService.skip_day(self.player, program)  # completed: both days have completions

        path = self.write([self.row([["basics"]])])
        output = run("import_training_library", path)
        self.assertIn("program kickstart: Week 2 kept: has completions", output)
        self.assertEqual(program.weeks.count(), 2)

    def test_the_rules_apply_and_a_bad_program_is_rolled_back(self):
        path = self.write([self.row([["basics"]])])
        run("import_training_library", path, "--publish")

        for weeks, fields, reason in (
            ([["pro-routine"]], {}, "is a Pro routine"),
            ([["nope"]], {}, 'no official routine "nope"'),
            ([], {}, "at least one week"),
            ([["basics"]], {"weeks": [{"number": 1, "days": [{"routine": "basics"}]},
                                      {"number": 3, "days": [{"routine": "basics"}]}]},
             "Weeks must be numbered"),
            ([["basics"]], {"weeks": [{"number": 1, "days": []}]}, "at least one day"),
        ):
            path = self.write([self.row(weeks, name="Changed", **fields)])
            output = run("import_training_library", path)
            self.assertIn("programs: 0 created, 0 updated, 1 skipped", output, reason)
            self.assertIn(reason, output)
        program = TrainingProgram.objects.get(slug="kickstart")
        self.assertEqual(program.name, "Kickstart")  # every bad run rolled back
        self.assertEqual([day.routine for day in self.days_of(program)], [self.basics])

    def test_dry_run_writes_nothing(self):
        path = self.write([self.row([["basics"]])])
        output = run("import_training_library", path, "--publish", "--dry-run")
        self.assertIn("programs: 1 created", output)
        self.assertIn("Dry run", output)
        self.assertFalse(TrainingProgram.objects.exists())
        self.assertFalse(ProgramWeek.objects.exists())

    def test_publish_only_on_rows_it_creates(self):
        path = self.write([self.row([["basics"]])])
        run("import_training_library", path)
        program = TrainingProgram.objects.get(slug="kickstart")
        self.assertFalse(program.is_published)
        run("import_training_library", path, "--publish")
        program.refresh_from_db()
        self.assertFalse(program.is_published)


class StarterProgramTests(ProgramTestBase):
    """The starter brings its own drills and routines (it updates our "toe-taps")."""

    def test_the_starter_program_imports_cleanly(self):
        output = run("import_training_library", STARTER, "--publish")
        self.assertIn("programs: 1 created, 0 updated, 0 skipped", output)
        program = TrainingProgram.objects.get(slug="ball-mastery-kickstart")
        self.assertTrue(program.is_published)
        self.assertEqual(program.name, "Ball Mastery Kickstart")
        self.assertEqual(program.level, "beginner")
        self.assertEqual(program.access, catalog.FREE)
        self.assertEqual(program.days_per_week, 3)
        self.assertEqual(list(program.sports.all()), [self.football])
        self.assertEqual(sorted(program.goals.values_list("key", flat=True)),
                         ["ball_control", "weak_foot"])
        self.assertEqual(
            [(week.number, week.title) for week in program.weeks.all()],
            [(1, "Find your touch"), (2, "Speed it up")],
        )
        self.assertEqual(
            [day.routine.slug for day in self.days_of(program)],
            ["ball-mastery-basics", "speed-and-finishing", "ball-mastery-basics"] * 2,
        )
        self.assertTrue(all(day.notes for day in self.days_of(program)))
        self.assertIn("\n\n", program.description)

        # again: updated in place, nothing new
        output = run("import_training_library", STARTER, "--publish")
        self.assertIn("programs: 0 created, 1 updated, 0 skipped", output)
        self.assertEqual(ProgramDay.objects.filter(week__program=program).count(), 6)
        self.assertEqual(ProgramDayCompletion.objects.count(), 0)
