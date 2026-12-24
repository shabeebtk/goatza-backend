"""
The training library import — the work behind ``manage.py
import_training_library`` and the admin connector's
``import_training_library`` tool, which both call ``import_library``.

Upserts LIBRARY exercises, OFFICIAL routines and PROGRAMS by slug, in one
transaction. Never deletes an exercise, a routine or a program. Reports
created / updated / skipped, with the reason for every skipped row (and every
kept program day or week). ``dry_run`` rolls everything back. ``publish``
sets ``is_published=True`` on rows it CREATES (existing rows keep their flag).
The file shape and every rule are in the command's docstring
(apps/training/management/commands/import_training_library.py).
"""


from django.core.exceptions import ValidationError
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


class LibraryImporter:
    """One import run. ``run(data)`` upserts every row (each in its own
    savepoint) and fills ``counts``, ``reasons`` and ``rows``."""

    def __init__(self, *, publish=False):
        self.publish = publish
        self.counts = {
            "exercises": {"created": 0, "updated": 0, "skipped": 0},
            "routines": {"created": 0, "updated": 0, "skipped": 0},
            "programs": {"created": 0, "updated": 0, "skipped": 0},
        }
        self.reasons = []
        self.rows = []
        self.links = []

    def run(self, data):
        for index, row in enumerate(data.get("exercises") or []):
            self._row("exercises", index, row, self._exercise)
        self._link_variants()
        for index, row in enumerate(data.get("routines") or []):
            self._row("routines", index, row, self._routine)
        for index, row in enumerate(data.get("programs") or []):
            self._row("programs", index, row, self._program)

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
            self.rows.append({
                "kind": kind, "index": index, "slug": slug,
                "result": "skipped", "reason": _message(exc),
            })
            return
        result = "created" if created else "updated"
        self.counts[kind][result] += 1
        self.rows.append({"kind": kind, "index": index, "slug": slug, "result": result})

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
            if item.get("kind") not in (ExerciseMedia.Kind.YOUTUBE, ExerciseMedia.Kind.ANIMATION):
                raise RowError(
                    "only YouTube clips and 3D animations can be imported; upload files in the admin"
                )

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
            if item["kind"] == ExerciseMedia.Kind.ANIMATION:
                self._animation(exercise, item, order)
            else:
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

    def _animation(self, exercise, item, order):
        """One 3D animation per label, updated in place; its poster and its on/off switch are kept."""
        label = item.get("label") or ExerciseMedia.ANIMATION_LABEL
        media = ExerciseMedia.objects.filter(
            exercise=exercise, kind=ExerciseMedia.Kind.ANIMATION, label=label
        ).first() or ExerciseMedia(
            exercise=exercise, kind=ExerciseMedia.Kind.ANIMATION, label=label,
        )
        media.animation = item.get("animation")
        media.order = item.get("order", order)
        media.is_active = item.get("is_active", media.is_active)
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


class LibraryImportError(ValueError):
    """The payload as a whole is unusable (not a version-1 object)."""


VERSION_MESSAGE = 'The file must be an object with "version": 1.'


def import_library(payload, *, dry_run=False, publish=False) -> dict:
    """
    Import a version-1 library payload. Returns ``{"counts": {exercises,
    routines, programs: {created, updated, skipped}}, "reasons": [lines],
    "rows": [{kind, index, slug, result, reason?}], "dry_run": bool}``.
    Raises LibraryImportError for a payload that is not ``{"version": 1, …}``.
    """
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise LibraryImportError(VERSION_MESSAGE)
    importer = LibraryImporter(publish=publish)
    with transaction.atomic():
        importer.run(payload)
        if dry_run:
            transaction.set_rollback(True)
    return {
        "counts": importer.counts,
        "reasons": importer.reasons,
        "rows": importer.rows,
        "dry_run": bool(dry_run),
    }
