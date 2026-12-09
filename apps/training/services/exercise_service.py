"""
Custom exercises: a player's own drills, private to them, always free, never
published, soft deleted.

    POST  /training/exercises                → create
    PATCH /training/exercises/<id>           → update (their own only)
    POST  /training/exercises/<id>/delete    → soft delete

Routines that use a deleted one keep it (the client shows it as "removed");
sessions keep pointing at it.
"""

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.training import catalog
from apps.training import sports as sport_rules
from apps.training.errors import (
    EXERCISE_NOT_FOUND_MESSAGE,
    custom_limit,
    invalid,
    not_found,
)
from apps.training.models import (
    Exercise,
    ExerciseMedia,
    RoutineItem,
    SessionExercise,
    TrainingCategory,
    TrainingEquipment,
)
from apps.training.services.access import lock_user, require_player
from apps.training.services.cleaning import (
    ABSENT,
    body_of,
    clean_bool,
    clean_int,
    clean_keys,
    clean_name,
    clean_sport_ids,
    clean_targets,
    clean_text,
    clean_text_list,
    parse_youtube_url,
)

YOUR_LINK = "Your link"


def _category(value):
    category = (
        TrainingCategory.objects.filter(key=value, is_active=True)
        .prefetch_related("sports").first()
        if isinstance(value, str) else None
    )
    if category is None:
        raise invalid("Choose a category.", "category")
    return category


def _measure(value):
    if value not in catalog.MEASURES:
        raise invalid("Choose a valid measure.", "measure")
    return value


def _equipment(value):
    keys = clean_keys(
        value, "equipment",
        set(TrainingEquipment.objects.filter(is_active=True).values_list("key", flat=True)),
        "Equipment",
    )
    return list(TrainingEquipment.objects.filter(key__in=keys))


def _defaults(measure_key, raw, current=None):
    """
    ``{default_* field: value}`` for the measure. Targets the player gave are
    validated; a required one they left out falls back to what the exercise
    had, else ``catalog.FALLBACK_TARGETS``.
    """
    if raw is not None and not isinstance(raw, dict):
        raise invalid("defaults must be an object.", "defaults")
    raw = raw or {}
    current = current or {}

    targets = clean_targets(
        measure_key,
        {field: raw.get(field) for field in catalog.TARGET_FIELDS},
        "defaults.", partial=True,
    )
    for field in catalog.required_targets(measure_key):
        if field not in targets:
            kept = current.get(field)
            targets[field] = kept if kept is not None else catalog.FALLBACK_TARGETS[field]
    # Keep the optional targets it already had that still fit the measure.
    allowed = dict(catalog.measure(measure_key)["targets"])
    for field, value in current.items():
        if field in allowed and field not in targets and value is not None and field not in raw:
            targets[field] = value

    values = {f"default_{field}": targets.get(field) for field in catalog.TARGET_FIELDS}
    if "sets" in raw:
        values["default_sets"] = clean_int(raw["sets"], "defaults.sets", 1, 20, "Sets")
    if "rest_seconds" in raw:
        values["default_rest_seconds"] = clean_int(
            raw["rest_seconds"], "defaults.rest_seconds", 0, 600, "Rest"
        )
    return values


def _own_custom(user, exercise_id):
    exercise = (
        Exercise.objects.filter(id=exercise_id, owner=user, is_deleted=False)
        .prefetch_related("sports")
        .first()
    )
    if exercise is None:
        raise not_found(EXERCISE_NOT_FOUND_MESSAGE)
    return exercise


def _set_link(exercise, youtube):
    """Replace the player's own link (``youtube`` None removes it)."""
    exercise.media.filter(kind=ExerciseMedia.Kind.YOUTUBE).delete()
    if youtube is not None:
        youtube_id, start = youtube
        ExerciseMedia(
            exercise=exercise, kind=ExerciseMedia.Kind.YOUTUBE, label=YOUR_LINK,
            youtube_id=youtube_id, start_seconds=start, credit="",
        ).save()


def _save(exercise):
    try:
        exercise.save()
    except ValidationError as exc:
        raise invalid(" ".join(exc.messages))


class ExerciseService:

    @staticmethod
    def create(actor, payload) -> Exercise:
        user = require_player(actor)
        body = body_of(payload)

        name = clean_name(body.get("name"))
        category = _category(body.get("category"))
        measure_key = _measure(body.get("measure"))
        per_side = clean_bool(body.get("per_side", False), "per_side")
        sport_ids = clean_sport_ids(
            user, body.get("sport_ids", ABSENT), absent_default="primary"
        )
        if not sport_rules.covers_all(sport_rules.sport_ids_of(category), sport_ids):
            raise invalid(sport_rules.CATEGORY_MESSAGE, "category")
        summary = clean_text(body.get("summary"), "summary", 200, "Summary")
        steps = clean_text_list(body.get("steps"), "steps", catalog.STEPS_MAX, 200, "Steps")
        spaces = clean_keys(body.get("spaces"), "spaces", catalog.SPACE_KEYS, "Space")
        equipment = _equipment(body.get("equipment"))
        defaults = _defaults(measure_key, body.get("defaults"))
        youtube = None
        if body.get("youtube_url"):
            youtube = parse_youtube_url(body.get("youtube_url"))

        with transaction.atomic():
            user = lock_user(user)
            used = Exercise.objects.filter(owner=user, is_deleted=False).count()
            if used >= catalog.CUSTOM_EXERCISES_CEILING:
                raise custom_limit(catalog.CUSTOM_EXERCISES_CEILING)

            exercise = Exercise(
                owner=user, name=name, category=category, measure=measure_key,
                per_side=per_side, summary=summary, steps=steps, spaces=spaces,
                access=catalog.FREE, is_published=False, **defaults,
            )
            _save(exercise)
            exercise.sports.set(sport_ids)
            exercise.equipment.set(equipment)
            if youtube is not None:
                _set_link(exercise, youtube)
        return exercise

    @staticmethod
    def update(actor, exercise_id, payload) -> Exercise:
        user = require_player(actor)
        body = body_of(payload)

        with transaction.atomic():
            exercise = _own_custom(user, exercise_id)
            exercise = Exercise.objects.select_for_update().get(pk=exercise.pk)
            current_sports = sport_rules.sport_ids_of(exercise)

            if "name" in body:
                exercise.name = clean_name(body["name"])
            category = exercise.category
            if "category" in body:
                category = _category(body["category"])
                exercise.category = category
            measure_changed = False
            if "measure" in body:
                new_measure = _measure(body["measure"])
                if new_measure != exercise.measure:
                    if SessionExercise.objects.filter(exercise=exercise).exists():
                        raise invalid(
                            "The measure can't change once a session has used this "
                            "exercise. Make a new one instead.", "measure",
                        )
                    exercise.measure = new_measure
                    measure_changed = True
            if "per_side" in body:
                exercise.per_side = clean_bool(body["per_side"], "per_side")
            sport_ids = current_sports
            if "sport_ids" in body:
                sport_ids = set(clean_sport_ids(user, body["sport_ids"], absent_default="none"))
            if "category" in body or "sport_ids" in body:
                category = TrainingCategory.objects.prefetch_related("sports").get(pk=category.pk)
                if not sport_rules.covers_all(sport_rules.sport_ids_of(category), sport_ids):
                    raise invalid(sport_rules.CATEGORY_MESSAGE, "category")
            if "summary" in body:
                exercise.summary = clean_text(body["summary"], "summary", 200, "Summary")
            if "steps" in body:
                exercise.steps = clean_text_list(body["steps"], "steps", catalog.STEPS_MAX, 200, "Steps")
            if "spaces" in body:
                exercise.spaces = clean_keys(body["spaces"], "spaces", catalog.SPACE_KEYS, "Space")
            if "defaults" in body or measure_changed:
                current = {} if measure_changed else exercise.defaults_dict()
                if measure_changed:
                    # What still fits the new measure carries over.
                    allowed = dict(catalog.measure(exercise.measure)["targets"])
                    current = {
                        field: value for field, value in exercise.defaults_dict().items()
                        if field in allowed
                    }
                for field, value in _defaults(
                    exercise.measure, body.get("defaults"), current
                ).items():
                    setattr(exercise, field, value)

            _save(exercise)
            if "sport_ids" in body:
                exercise.sports.set(sport_ids)
            if "equipment" in body:
                exercise.equipment.set(_equipment(body["equipment"]))
            if "youtube_url" in body:
                link = body["youtube_url"]
                _set_link(exercise, parse_youtube_url(link) if link else None)

            if measure_changed:
                # Routine items carry targets for the OLD measure: they take
                # the exercise's new defaults, so every routine stays valid.
                targets = {field: getattr(exercise, f"default_{field}") for field in catalog.TARGET_FIELDS}
                RoutineItem.objects.filter(exercise=exercise).update(**targets)
        return exercise

    @staticmethod
    def delete(actor, exercise_id):
        user = require_player(actor)
        with transaction.atomic():
            exercise = _own_custom(user, exercise_id)
            Exercise.objects.filter(pk=exercise.pk).update(is_deleted=True)
