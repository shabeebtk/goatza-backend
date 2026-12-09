"""
A player's own routines.

    POST  /training/routines                 → create (the plan's limit)
    PATCH /training/routines/<id>            → update (items: full replacement)
    POST  /training/routines/<id>/delete     → hard delete
    POST  /training/routines/<id>/copy       → copy an official one or their own

THE LIMIT (``person.training_routines``) is checked under the player's lock,
with the count of their own routines, before the code's ceiling
(ROUTINES_CEILING): ``PlanLimitReached`` propagates (the client opens the
upgrade sheet); ``"ceiling"`` is ``routine_limit``. Editing never adds a
routine, so it is never checked.

THE PRO DRILLS (``person.training_pro_library``): adding a Pro exercise needs
it. One already in the routine stays editable after a downgrade. Copying an
official Pro routine needs it.

Starting a session never goes through here: the phone runs it, and the
session save stamps ``last_used_at``.
"""

from django.db import transaction
from django.db.models import Q

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.training import catalog
from apps.training.errors import (
    ROUTINE_NOT_FOUND_MESSAGE,
    invalid,
    not_found,
    routine_limit,
)
from apps.training.models import Exercise, RoutineItem, TrainingRoutine
from apps.training.services.access import (
    account_of,
    lock_user,
    require_player,
    require_pro_library,
)
from apps.training.services.cleaning import (
    ABSENT,
    body_of,
    clean_int,
    clean_name,
    clean_sport_ids,
    clean_targets,
    clean_text,
)
from utils.validations import is_valid_uuid

COPY_SUFFIX = " (copy)"


def _check_limit(user):
    """Under ``lock_user``: room for one more routine, or a refusal."""
    account = account_of(user)
    used = TrainingRoutine.objects.filter(owner=user).count()
    result = entitlements.check_limit(
        account, FeatureKey.PERSON_TRAINING_ROUTINES, used,
        ceiling=catalog.ROUTINES_CEILING,
    )
    if result == "ceiling":
        raise routine_limit(entitlements.effective_limit(
            account, FeatureKey.PERSON_TRAINING_ROUTINES, ceiling=catalog.ROUTINES_CEILING
        ))


def _available_q(user):
    return (
        Q(owner__isnull=True, is_published=True, is_deleted=False)
        | Q(owner=user, is_deleted=False)
    )


def _clean_items(user, raw, *, kept_exercise_ids=frozenset()):
    """
    ``[(exercise, values)]`` in order. Each exercise must be available to the
    player (a published library row, or their own not-deleted custom one) —
    or already in this routine (``kept_exercise_ids``), which stays editable
    even after it was unpublished or deleted.
    """
    if not isinstance(raw, list) or not raw:
        raise invalid("Add at least one exercise.", "items")
    if len(raw) > catalog.ROUTINE_ITEMS_MAX:
        raise invalid(f"A routine can have up to {catalog.ROUTINE_ITEMS_MAX} exercises.", "items")

    ids = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise invalid("Each item must be an object.", f"items[{index}]")
        value = str(item.get("exercise_id") or "")
        if not is_valid_uuid(value):
            raise invalid("Choose an exercise.", f"items[{index}].exercise_id")
        ids.append(value)

    exercises = {
        str(row.id): row
        for row in Exercise.objects.filter(
            _available_q(user) | Q(id__in=list(kept_exercise_ids), owner__isnull=True)
            | Q(id__in=list(kept_exercise_ids), owner=user),
            id__in=ids,
        )
    }

    cleaned = []
    for index, item in enumerate(raw):
        prefix = f"items[{index}]."
        exercise = exercises.get(ids[index])
        if exercise is None:
            raise invalid("This exercise isn't available.", f"{prefix}exercise_id")
        targets = clean_targets(
            exercise.measure,
            {field: item.get(field) for field in catalog.TARGET_FIELDS},
            prefix, partial=True,
        )
        defaults = exercise.defaults_dict()
        for field in catalog.required_targets(exercise.measure):
            if field not in targets:
                fallback = defaults.get(field)
                targets[field] = fallback if fallback is not None else catalog.FALLBACK_TARGETS[field]
        values = {field: targets.get(field) for field in catalog.TARGET_FIELDS}
        values["sets"] = clean_int(
            item.get("sets", exercise.default_sets), f"{prefix}sets", 1, 20, "Sets"
        )
        values["rest_seconds"] = clean_int(
            item.get("rest_seconds", exercise.default_rest_seconds),
            f"{prefix}rest_seconds", 0, 600, "Rest",
        )
        values["group"] = clean_int(
            item.get("group"), f"{prefix}group", 0, 1000, "Group", allow_null=True
        )
        values["notes"] = clean_text(item.get("notes"), f"{prefix}notes", 200, "Notes")
        cleaned.append((exercise, values))
    return cleaned


def _write_items(routine, cleaned):
    RoutineItem.objects.filter(routine=routine).delete()
    RoutineItem.objects.bulk_create([
        RoutineItem(routine=routine, exercise=exercise, order=order, **values)
        for order, (exercise, values) in enumerate(cleaned)
    ])


def _own(user, routine_id, *, lock=False):
    queryset = TrainingRoutine.objects.filter(id=routine_id, owner=user)
    if lock:
        queryset = queryset.select_for_update()
    routine = queryset.first()
    if routine is None:
        raise not_found(ROUTINE_NOT_FOUND_MESSAGE)
    return routine


class RoutineService:

    @staticmethod
    def create(actor, payload) -> TrainingRoutine:
        user = require_player(actor)
        body = body_of(payload)

        name = clean_name(body.get("name"))
        description = clean_text(body.get("description"), "description", 500, "Description")
        folder = clean_text(body.get("folder"), "folder", 40, "Folder")
        sport_ids = clean_sport_ids(user, body.get("sport_ids", ABSENT), absent_default="every")
        cleaned = _clean_items(user, body.get("items"))

        with transaction.atomic():
            user = lock_user(user)
            _check_limit(user)
            if any(exercise.access == catalog.PRO for exercise, _ in cleaned):
                require_pro_library(user)

            routine = TrainingRoutine(
                owner=user, name=name, description=description, folder=folder,
                access=catalog.FREE, is_published=False,
            )
            routine.save()
            routine.sports.set(sport_ids)
            _write_items(routine, cleaned)
        return routine

    @staticmethod
    def update(actor, routine_id, payload) -> TrainingRoutine:
        user = require_player(actor)
        body = body_of(payload)

        with transaction.atomic():
            routine = _own(user, routine_id, lock=True)
            if "name" in body:
                routine.name = clean_name(body["name"])
            if "description" in body:
                routine.description = clean_text(body["description"], "description", 500, "Description")
            if "folder" in body:
                routine.folder = clean_text(body["folder"], "folder", 40, "Folder")
            sport_ids = None
            if "sport_ids" in body:
                sport_ids = clean_sport_ids(user, body["sport_ids"], absent_default="every")
            cleaned = None
            if "items" in body:
                kept = set(
                    RoutineItem.objects.filter(routine=routine).values_list("exercise_id", flat=True)
                )
                cleaned = _clean_items(
                    user, body["items"], kept_exercise_ids={str(value) for value in kept}
                )
                if any(
                    exercise.access == catalog.PRO and exercise.id not in kept
                    for exercise, _ in cleaned
                ):
                    require_pro_library(user)

            routine.save()
            if sport_ids is not None:
                routine.sports.set(sport_ids)
            if cleaned is not None:
                _write_items(routine, cleaned)
        return routine

    @staticmethod
    def delete(actor, routine_id):
        user = require_player(actor)
        with transaction.atomic():
            _own(user, routine_id, lock=True).delete()

    @staticmethod
    def copy(actor, routine_id) -> TrainingRoutine:
        user = require_player(actor)

        source = (
            TrainingRoutine.objects.filter(id=routine_id, owner=user).first()
            or TrainingRoutine.objects.filter(
                id=routine_id, owner__isnull=True, is_published=True
            ).first()
        )
        if source is None:
            raise not_found(ROUTINE_NOT_FOUND_MESSAGE)

        with transaction.atomic():
            user = lock_user(user)
            _check_limit(user)
            if source.is_official and source.access == catalog.PRO:
                require_pro_library(user)

            name = source.name
            if not source.is_official:
                name = name[: 80 - len(COPY_SUFFIX)].rstrip() + COPY_SUFFIX

            routine = TrainingRoutine(
                owner=user,
                name=name,
                description=source.description,
                focus=source.focus,
                level=source.level,
                folder="" if source.is_official else source.folder,
                access=catalog.FREE,
                is_published=False,
                copied_from=source,
            )
            routine.save()
            routine.sports.set(source.sports.all())
            RoutineItem.objects.bulk_create([
                RoutineItem(
                    routine=routine, exercise_id=item.exercise_id, order=item.order,
                    group=item.group, sets=item.sets, reps=item.reps,
                    seconds=item.seconds, count=item.count,
                    distance_m=item.distance_m, attempts=item.attempts,
                    weight_kg=item.weight_kg, rest_seconds=item.rest_seconds,
                    notes=item.notes,
                )
                for item in source.items.order_by("order")
            ])
        return routine
