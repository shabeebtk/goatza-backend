"""
Import Goatza's training library from a JSON file:

    python manage.py import_training_library <path> [--dry-run] [--publish]

Upserts LIBRARY exercises, OFFICIAL routines and PROGRAMS by slug, in one
transaction. Never deletes an exercise, a routine or a program. Prints
created / updated / skipped, with the reason for every skipped row (and every
kept program day or week). ``--dry-run`` rolls everything back.
``--publish`` sets ``is_published=True`` on rows it CREATES (existing rows
keep their flag).

Every model rule applies (full_clean on save), and so do the cross-row rules
(``apps/training/sports.py``): a category that covers the exercise's sports,
positions of the exercise's sports, an official routine whose every item
covers its sports; and the program rules (``apps/training/program_rules.py``).
A failing row is skipped with its reason; the rest go in.

The shape (``"version": 1``)::

    {"version": 1,
     "exercises": [{
        "slug", "name", "sports": ["Football"] ([] = every sport),
        "category": "<key>", "level", "measure", "per_side", "spaces": [...],
        "equipment": ["<key>"...], "needs_partner", "focus": [...],
        "positions": [{"sport", "name"}], "summary", "steps", "cues",
        "mistakes", "easier": "<slug>", "harder": "<slug>",
        "defaults": {"sets", "reps", "seconds", "count", "distance_m",
                     "attempts", "weight_kg", "rest_seconds"},
        "access": "free"|"pro", "order",
        "media": [{"kind": "youtube", "label", "youtube_id", "start_seconds",
                   "end_seconds", "credit", "source_url"}]}],
     "routines": [{
        "slug", "name", "description", "sports", "focus", "level", "access",
        "goals": ["<key>"...], "order",
        "items": [{"exercise": "<slug>", "group", "sets", "reps", "seconds",
                   "count", "distance_m", "attempts", "weight_kg",
                   "rest_seconds", "notes"}]}],
     "programs": [{
        "slug", "name", "summary", "description", "sports" ([] = every sport),
        "level", "access", "goals": ["<key>"...], "order", "days_per_week",
        "weeks": [{"number", "title", "notes",
                   "days": [{"routine": "<slug>", "title"?, "notes"?}]}]}]}

YouTube media merge by ``youtube_id``; uploaded files are never touched.
A routine's items are REPLACED on update. ``easier`` / ``harder`` are
resolved after every exercise row exists. Programs come after the routines,
so a program can use a routine created by the same file (``--publish``
publishes both).

A PROGRAM is updated IN PLACE, because players' progress points at its days:
weeks are matched by ``number`` and days by (week, position in ``days``, 1..n),
updated and added. A week or day that is no longer in the file is removed
only when nothing references it (no completions, nobody's current day);
otherwise it is KEPT (a week with all its days) and reported ("kept: has
completions"). The program's final shape must then pass every rule, or the
whole program row is rolled back and skipped. A day's title and notes, and a
week's title and notes, are what the file says (absent = blank).
"""

import json

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.sports.models import Sport, SportPosition
from apps.training import catalog, program_rules
from apps.training import sports as sport_rules
from apps.training.models import (
    Exercise,
    ExerciseMedia,
    RoutineItem,
    TrainingCategory,
    TrainingEquipment,
    ProgramDay,
    ProgramWeek,
    TrainingGoal,
    TrainingProgram,
    TrainingRoutine,
)

EXERCISE_FIELDS = (
    "name", "level", "measure", "per_side", "spaces", "needs_partner",
    "focus", "summary", "steps", "cues", "mistakes", "access", "order",
)
TEXT_DEFAULTS = {
    "level": "", "spaces": [], "focus": [], "summary": "", "steps": [],
    "cues": [], "mistakes": [], "access": catalog.FREE, "order": 0,
    "per_side": False, "needs_partner": False,
}
ROUTINE_FIELDS = ("name", "description", "focus", "level", "access", "order")
ROUTINE_DEFAULTS = {
    "description": "", "focus": "", "level": "", "access": catalog.FREE, "order": 0,
}
PROGRAM_FIELDS = ("name", "summary", "description", "level", "access", "order", "days_per_week")
PROGRAM_DEFAULTS = {
    "summary": "", "description": "", "access": catalog.FREE, "order": 0, "days_per_week": 3,
}
KEPT_REASONS = {
    program_rules.REASON_COMPLETIONS: "has completions",
    program_rules.REASON_CURRENT: "someone's current day",
}


class RowError(Exception):
    pass


def _message(exc):
    if isinstance(exc, ValidationError):
        return "; ".join(exc.messages)
    if isinstance(exc, catalog.CatalogError):
        return f"{exc.field}: {exc.message}"
    return str(exc)


class Command(BaseCommand):
    help = "Import library exercises, official routines and programs from JSON (upsert by slug)"

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--dry-run", action="store_true", help="Roll everything back")
        parser.add_argument(
            "--publish", action="store_true",
            help="Publish the rows this run creates (existing rows keep their flag)",
        )

    def handle(self, *args, **options):
        try:
            with open(options["path"], encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"Can't read {options['path']}: {exc}")
        if not isinstance(data, dict) or data.get("version") != 1:
            raise CommandError('The file must be an object with "version": 1.')

        self.publish = options["publish"]
        self.counts = {
            "exercises": {"created": 0, "updated": 0, "skipped": 0},
            "routines": {"created": 0, "updated": 0, "skipped": 0},
            "programs": {"created": 0, "updated": 0, "skipped": 0},
        }
        self.reasons = []
        self.links = []

        with transaction.atomic():
            for index, row in enumerate(data.get("exercises") or []):
                self._row("exercises", index, row, self._exercise)
            self._link_variants()
            for index, row in enumerate(data.get("routines") or []):
                self._row("routines", index, row, self._routine)
            for index, row in enumerate(data.get("programs") or []):
                self._row("programs", index, row, self._program)
            if options["dry_run"]:
                transaction.set_rollback(True)

        for line in self.reasons:
            self.stdout.write(self.style.WARNING(line))
        for kind, counts in self.counts.items():
            self.stdout.write(
                f"{kind}: {counts['created']} created, {counts['updated']} "
                f"updated, {counts['skipped']} skipped"
            )
        if options["dry_run"]:
            self.stdout.write(self.style.NOTICE("Dry run: nothing was written."))
        else:
            self.stdout.write(self.style.SUCCESS("Import finished."))

    # ------------------------------------------------------------------

    def _row(self, kind, index, row, handler):
        slug = row.get("slug") if isinstance(row, dict) else None
        label = f"{kind}[{index}] {slug or '(no slug)'}"
        try:
            with transaction.atomic():
                if not isinstance(row, dict):
                    raise RowError("not an object")
                created = handler(row)
        except (RowError, ValidationError, catalog.CatalogError, ValueError, TypeError) as exc:
            self.counts[kind]["skipped"] += 1
            self.reasons.append(f"skipped {label}: {_message(exc)}")
            return
        self.counts[kind]["created" if created else "updated"] += 1

    def _goals(self, row):
        goal_keys = row.get("goals") or []
        goals = list(TrainingGoal.objects.filter(key__in=goal_keys))
        if len(goals) != len(set(goal_keys)):
            missing = set(goal_keys) - {goal.key for goal in goals}
            raise RowError(f"unknown goals: {', '.join(sorted(missing))}")
        return goals

    def _sports(self, names):
        if names is None:
            names = []
        if not isinstance(names, list):
            raise RowError("sports must be a list of names")
        found = []
        for name in names:
            sport = Sport.objects.filter(name__iexact=str(name).strip()).first()
            if sport is None:
                raise RowError(f'no sport named "{name}"')
            found.append(sport)
        return found

    # ------------------------------------------------------------------
    # exercises
    # ------------------------------------------------------------------

    def _exercise(self, row):
        slug = row.get("slug")
        if not slug:
            raise RowError("slug is required")

        sports = self._sports(row.get("sports"))
        sport_ids = {sport.id for sport in sports}

        category = TrainingCategory.objects.filter(key=row.get("category")).first()
        if category is None:
            raise RowError(f'no category "{row.get("category")}"')
        if not sport_rules.covers_all(sport_rules.sport_ids_of(category), sport_ids):
            raise RowError(sport_rules.CATEGORY_MESSAGE)

        equipment_keys = row.get("equipment") or []
        equipment = list(TrainingEquipment.objects.filter(key__in=equipment_keys))
        if len(equipment) != len(set(equipment_keys)):
            missing = set(equipment_keys) - {item.key for item in equipment}
            raise RowError(f"unknown equipment: {', '.join(sorted(missing))}")

        positions = []
        for item in row.get("positions") or []:
            position = SportPosition.objects.filter(
                sport__name__iexact=item.get("sport", ""),
                name__iexact=item.get("name", ""),
            ).first()
            if position is None:
                raise RowError(f"unknown position {item}")
            if sport_ids and position.sport_id not in sport_ids:
                raise RowError(sport_rules.POSITION_MESSAGE)
            positions.append(position)

        media = row.get("media") or []
        for item in media:
            if item.get("kind") != ExerciseMedia.Kind.YOUTUBE:
                raise RowError("only YouTube media can be imported; upload files in the admin")

        exercise = Exercise.objects.filter(owner__isnull=True, slug=slug).first()
        created = exercise is None
        if created:
            exercise = Exercise(slug=slug, is_published=self.publish)

        for name in EXERCISE_FIELDS:
            if name in row:
                setattr(exercise, name, row[name])
            elif created and name in TEXT_DEFAULTS:
                setattr(exercise, name, TEXT_DEFAULTS[name])
        exercise.category = category

        defaults = row.get("defaults") or {}
        exercise.default_sets = defaults.get("sets", exercise.default_sets if not created else 3)
        exercise.default_rest_seconds = defaults.get(
            "rest_seconds", exercise.default_rest_seconds if not created else 60
        )
        targets = catalog.validate_targets(
            exercise.measure,
            {field: defaults.get(field) for field in catalog.TARGET_FIELDS},
        )
        for field in catalog.TARGET_FIELDS:
            setattr(exercise, f"default_{field}", targets.get(field))

        exercise.save()
        exercise.sports.set(sports)
        exercise.equipment.set(equipment)
        exercise.positions.set(positions)

        for order, item in enumerate(media):
            self._youtube(exercise, item, order)

        self.links.append((exercise, row.get("easier"), row.get("harder")))
        return created

    def _youtube(self, exercise, item, order):
        youtube_id = item.get("youtube_id") or ""
        media = ExerciseMedia.objects.filter(
            exercise=exercise, kind=ExerciseMedia.Kind.YOUTUBE, youtube_id=youtube_id
        ).first() or ExerciseMedia(
            exercise=exercise, kind=ExerciseMedia.Kind.YOUTUBE, youtube_id=youtube_id
        )
        media.label = item.get("label", media.label or "")
        media.start_seconds = item.get("start_seconds") or 0
        media.end_seconds = item.get("end_seconds")
        media.credit = item.get("credit", "") or ""
        media.source_url = item.get("source_url", "") or ""
        media.order = item.get("order", order)
        media.save()

    def _link_variants(self):
        for exercise, easier, harder in self.links:
            changed = False
            for field, slug in (("easier", easier), ("harder", harder)):
                if slug is None:
                    continue
                target = None
                if slug:
                    target = Exercise.objects.filter(owner__isnull=True, slug=slug).first()
                    if target is None:
                        self.reasons.append(
                            f"exercise {exercise.slug}: {field} \"{slug}\" not found, left empty"
                        )
                setattr(exercise, field, target)
                changed = True
            if changed:
                try:
                    with transaction.atomic():
                        exercise.save()
                except ValidationError as exc:
                    self.reasons.append(f"exercise {exercise.slug}: {_message(exc)}")

    # ------------------------------------------------------------------
    # routines
    # ------------------------------------------------------------------

    def _routine(self, row):
        slug = row.get("slug")
        if not slug:
            raise RowError("slug is required")

        sports = self._sports(row.get("sports"))
        sport_ids = {sport.id for sport in sports}

        goals = self._goals(row)

        items = row.get("items") or []
        if not items:
            raise RowError("a routine needs at least one item")
        if len(items) > catalog.ROUTINE_ITEMS_MAX:
            raise RowError(f"at most {catalog.ROUTINE_ITEMS_MAX} items")

        resolved = []
        for index, item in enumerate(items):
            exercise = (
                Exercise.objects.filter(owner__isnull=True, slug=item.get("exercise"))
                .prefetch_related("sports").first()
            )
            if exercise is None:
                raise RowError(f'items[{index}]: no library exercise "{item.get("exercise")}"')
            if not sport_rules.covers_all(sport_rules.sport_ids_of(exercise), sport_ids):
                raise RowError(
                    f"items[{index}]: "
                    + sport_rules.ROUTINE_ITEM_MESSAGE.format(name=exercise.name)
                )
            resolved.append((exercise, item))

        routine = TrainingRoutine.objects.filter(owner__isnull=True, slug=slug).first()
        created = routine is None
        if created:
            routine = TrainingRoutine(slug=slug, is_published=self.publish)
        for name in ROUTINE_FIELDS:
            if name in row:
                setattr(routine, name, row[name])
            elif created and name in ROUTINE_DEFAULTS:
                setattr(routine, name, ROUTINE_DEFAULTS[name])
        routine.save()
        routine.sports.set(sports)
        routine.goals.set(goals)

        routine.items.all().delete()
        for order, (exercise, item) in enumerate(resolved):
            defaults = exercise.defaults_dict()
            values = {
                field: item[field] if field in item else defaults[field]
                for field in catalog.TARGET_FIELDS
            }
            targets = catalog.validate_targets(exercise.measure, values)
            RoutineItem(
                routine=routine,
                exercise=exercise,
                order=order,
                group=item.get("group"),
                sets=item.get("sets", exercise.default_sets),
                rest_seconds=item.get("rest_seconds", exercise.default_rest_seconds),
                notes=item.get("notes", "") or "",
                **{field: targets.get(field) for field in catalog.TARGET_FIELDS},
            ).save()
        return created

    # ------------------------------------------------------------------
    # programs
    # ------------------------------------------------------------------

    def _program(self, row):
        slug = row.get("slug")
        if not slug:
            raise RowError("slug is required")

        sports = self._sports(row.get("sports"))
        sport_ids = {sport.id for sport in sports}
        goals = self._goals(row)
        plan = self._program_plan(row.get("weeks"))

        program = TrainingProgram.objects.filter(slug=slug).first()
        created = program is None
        if created:
            program = TrainingProgram(slug=slug, is_published=self.publish)
        for name in PROGRAM_FIELDS:
            if name in row:
                setattr(program, name, row[name])
            elif created and name in PROGRAM_DEFAULTS:
                setattr(program, name, PROGRAM_DEFAULTS[name])
        program.save()
        program.sports.set(sports)
        program.goals.set(goals)

        problems, kept = [], []
        weeks = {week.number: week for week in program.weeks.all()}
        for number, (week_row, days) in plan.items():
            week = weeks.get(number) or ProgramWeek(program=program, number=number)
            week.title = week_row.get("title") or ""
            week.notes = week_row.get("notes") or ""
            week.save()

            stored = {day.order: day for day in week.days.select_related("routine")}
            for order, (day_row, routine) in days.items():
                day = stored.get(order) or ProgramDay(week=week, order=order)
                setting = day.pk is None or day.routine_id != routine.id
                problems += [
                    f"Week {number} · Day {order}: {problem}"
                    for problem in program_rules.routine_problems(
                        routine, program_access=program.access,
                        program_sport_ids=sport_ids, setting=setting,
                    )
                ]
                day.routine = routine
                day.title = day_row.get("title") or ""
                day.notes = day_row.get("notes") or ""
                day.save()
            for order, day in stored.items():
                if order in days:
                    continue
                if not self._removed(day, f"Week {number} · Day {order}", kept):
                    problems += self._kept_day_problems(day, program, sport_ids)

        for number, week in weeks.items():
            if number in plan:
                continue
            days = list(week.days.select_related("week", "routine"))
            reasons = [
                reason for reason in map(program_rules.protection_reason, days) if reason
            ]
            if reasons:
                kept.append(f"Week {number} kept: {KEPT_REASONS[reasons[0]]}")
                for day in days:
                    problems += self._kept_day_problems(day, program, sport_ids)
            else:
                week.delete()

        shape = {}
        for week_number, order in ProgramDay.objects.filter(
            week__program=program
        ).values_list("week__number", "order"):
            shape.setdefault(week_number, []).append(order)
        for number in program.weeks.values_list("number", flat=True):
            shape.setdefault(number, [])
        problems += program_rules.shape_problems(
            shape, published=program.is_published, require_days=True
        )
        if problems:
            raise RowError("; ".join(dict.fromkeys(problems)))

        for line in kept:
            self.reasons.append(f"program {slug}: {line}")
        return created

    def _program_plan(self, weeks_raw):
        """``{number: (week row, {order: (day row, routine)})}``, routines resolved."""
        if not isinstance(weeks_raw, list) or not weeks_raw:
            raise RowError("a program needs at least one week")
        plan = {}
        for index, week in enumerate(weeks_raw):
            if not isinstance(week, dict):
                raise RowError(f"weeks[{index}]: not an object")
            number = week.get("number")
            if isinstance(number, bool) or not isinstance(number, int):
                raise RowError(f"weeks[{index}]: number must be a whole number")
            if number in plan:
                raise RowError(f"weeks[{index}]: Week {number} is listed twice")
            days_raw = week.get("days") or []
            if not isinstance(days_raw, list):
                raise RowError(f"weeks[{index}]: days must be a list")
            days = {}
            for position, day in enumerate(days_raw, start=1):
                if not isinstance(day, dict):
                    raise RowError(f"weeks[{index}].days[{position - 1}]: not an object")
                routine = (
                    TrainingRoutine.objects.filter(owner__isnull=True, slug=day.get("routine"))
                    .prefetch_related("sports").first()
                )
                if routine is None:
                    raise RowError(
                        f"weeks[{index}].days[{position - 1}]: no official routine "
                        f"\"{day.get('routine')}\""
                    )
                days[position] = (day, routine)
            plan[number] = (week, days)
        return plan

    @staticmethod
    def _removed(day, label, kept) -> bool:
        """Delete a day no longer in the file, unless something points at it."""
        reason = program_rules.protection_reason(day)
        if reason is None:
            day.delete()
            return True
        kept.append(f"{label} kept: {KEPT_REASONS[reason]}")
        return False

    @staticmethod
    def _kept_day_problems(day, program, sport_ids) -> list:
        """A kept day's routine still meets the program's access and sports."""
        return [
            f"Week {day.week.number} · Day {day.order}: {problem}"
            for problem in program_rules.routine_problems(
                day.routine, program_access=program.access,
                program_sport_ids=sport_ids, setting=False,
            )
        ]
