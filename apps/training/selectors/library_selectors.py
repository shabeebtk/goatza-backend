"""
Reads for the library: the exercise list and detail, an exercise's history,
and the live screen's prefill.
"""

from django.db.models import Exists, OuterRef, Q, TextField
from django.db.models.functions import Cast

from apps.training import catalog
from apps.training import sports as sport_rules
from apps.training.errors import invalid, not_found
from apps.training.models import Exercise, SessionExercise, TrainingSettings
from apps.training.selectors.common import (
    bests_for,
    draft_animations_prefetch,
    exercise_queryset,
    history_limit,
    last_times,
    loggable_exercises_q,
    page,
    recent_sets,
    visible_exercises_q,
    window_start,
)
from apps.training.serializers import (
    exercise_detail,
    exercise_item,
    personal_best,
    primary_best,
    set_values,
)
from apps.training.services.access import (
    has_pro_library,
    history_days,
    player_sports,
    primary_sport_id,
)
from utils.validations import is_valid_uuid

PREFILL_MAX = 30

LIST_FIELDS = (
    ("category__order", False, "int"),
    ("order", False, "int"),
    ("name", False, "str"),
    ("id", False, "uuid"),
)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes")


def _needs_only(queryset, keys):
    """Exercises whose every piece of equipment is in ``keys``."""
    through = Exercise.equipment.through
    other = through.objects.filter(exercise=OuterRef("pk")).exclude(
        trainingequipment__key__in=list(keys)
    )
    return queryset.filter(~Exists(other))


def _in_spaces(queryset, spaces):
    """Exercises doable in one of ``spaces`` (none listed = anywhere)."""
    condition = Q(spaces=[])
    for space in spaces:
        condition |= Q(spaces__contains=[space])
    return queryset.filter(condition)


def _sport_filter(user, params):
    raw = (params.get("sport_id") or "").strip()
    if raw:
        if not is_valid_uuid(raw):
            raise invalid("Choose a valid sport.", "sport_id")
        return raw
    return primary_sport_id(player_sports(user))


def exercises_page(user, params) -> dict:
    """GET /training/exercises: filtered, cursor-paginated, 30 a page."""
    queryset = exercise_queryset().filter(visible_exercises_q(user))

    sport_id = _sport_filter(user, params)
    if sport_id:
        queryset = sport_rules.for_sports(queryset, [sport_id])

    category = (params.get("category") or "").strip()
    if category:
        queryset = queryset.filter(category__key=category)

    level = (params.get("level") or "").strip()
    if level:
        if level not in catalog.LEVEL_KEYS:
            raise invalid("Choose a valid level.", "level")
        queryset = queryset.filter(level=level)

    space = (params.get("space") or "").strip()
    if space:
        if space not in catalog.SPACE_KEYS:
            raise invalid("Choose a valid space.", "space")
        queryset = _in_spaces(queryset, [space])

    equipment = params.get("equipment")
    if equipment is not None:
        keys = [key.strip() for key in str(equipment).split(",") if key.strip()]
        queryset = _needs_only(queryset, keys)

    measure = (params.get("measure") or "").strip()
    if measure:
        if measure not in catalog.MEASURES:
            raise invalid("Choose a valid measure.", "measure")
        queryset = queryset.filter(measure=measure)

    q = (params.get("q") or "").strip()[:80]
    if q:
        queryset = queryset.annotate(focus_text=Cast("focus", TextField())).filter(
            Q(name__icontains=q) | Q(summary__icontains=q) | Q(focus_text__icontains=q)
        )

    if _truthy(params.get("mine")):
        queryset = queryset.filter(owner=user)

    if _truthy(params.get("fits")):
        settings = TrainingSettings.objects.filter(user=user).prefetch_related("equipment").first()
        spaces = list(settings.spaces or []) if settings else []
        owned = [item.key for item in settings.equipment.all()] if settings else []
        if spaces:
            queryset = _in_spaces(queryset, spaces)
        queryset = _needs_only(queryset, owned)

    queryset = queryset.order_by("category__order", "order", "name", "id")
    rows, next_cursor = page(
        queryset, LIST_FIELDS, params.get("cursor"),
        lambda row: (row.category.order, row.order, row.name, row.id),
    )
    return {"results": exercise_items(user, rows), "next_cursor": next_cursor}


def exercise_items(user, rows) -> list:
    """List items for exercises already loaded with ``exercise_queryset``."""
    has_pro = has_pro_library(user)
    ids = [row.id for row in rows]
    bests = bests_for(user, ids) if ids else {}
    recents = recent_sets(user, ids) if bests else {}
    return [
        exercise_item(
            row, has_pro=has_pro,
            pb=primary_best(row, bests.get(row.id), recents.get(row.id)),
        )
        for row in rows
    ]


def visible_exercise(user, exercise_id):
    """
    A library row that is published, or their own not-deleted custom one.
    Anything else — someone else's, unpublished, deleted, never there — is
    the same not_found. Staff also get the 3D drills that are switched off
    (``draft_media``), so a new one is seen in the app before players see it.
    """
    queryset = (
        exercise_queryset(with_animation=True)
        .select_related("easier", "harder")
        .prefetch_related("positions")
        .filter(visible_exercises_q(user), id=exercise_id)
    )
    if user.is_staff:
        queryset = queryset.prefetch_related(draft_animations_prefetch())
    exercise = queryset.first()
    if exercise is None:
        raise not_found()
    return exercise


def exercise_detail_payload(user, exercise) -> dict:
    has_pro = has_pro_library(user)
    bests = bests_for(user, [exercise.id]).get(exercise.id, [])
    recent = recent_sets(user, [exercise.id]).get(exercise.id) if bests else None
    locked = exercise.access == catalog.PRO and not has_pro
    pbs = [] if locked else [
        payload for payload in (personal_best(best, exercise.measure) for best in bests)
        if payload is not None
    ]
    last = None if locked else last_times(user, [exercise.id]).get(exercise.id)
    return exercise_detail(
        exercise, has_pro=has_pro,
        pb=primary_best(exercise, bests, recent), pbs=pbs, last=last,
    )


HISTORY_FIELDS = (
    ("session__local_date", True, "date"),
    ("session__started_at", True, "datetime"),
    ("id", True, "uuid"),
)


def exercise_history(user, exercise_id, cursor) -> dict:
    """
    GET /training/exercises/<id>/history: their completed sets of it,
    grouped by session, newest first, inside the history window.
    """
    exercise = Exercise.objects.filter(loggable_exercises_q(user), id=exercise_id).first()
    if exercise is None:
        raise not_found()

    rows = (
        SessionExercise.objects
        .filter(session__user=user, session__is_deleted=False, exercise=exercise)
        .select_related("session")
        .prefetch_related("sets")
        .order_by("-session__local_date", "-session__started_at", "-id")
    )
    start = window_start(user)
    hidden = 0
    if start is not None:
        hidden = rows.filter(session__local_date__lt=start).count()
        rows = rows.filter(session__local_date__gte=start)

    page_rows, next_cursor = page(
        rows, HISTORY_FIELDS, cursor,
        lambda row: (row.session.local_date.isoformat(), row.session.started_at.isoformat(), row.id),
    )
    return {
        "results": [
            {
                "session_id": str(row.session_id),
                "local_date": row.session.local_date.isoformat(),
                "name": row.session.name,
                "sets": [set_values(set_row) for set_row in sorted(row.sets.all(), key=lambda s: s.order)],
            }
            for row in page_rows
        ],
        "next_cursor": next_cursor,
        "history_limit": history_limit(history_days(user), hidden),
    }


def prefill(user, raw_ids) -> dict:
    """
    GET /training/prefill?exercise_ids=: the live screen's "Last time" column
    and the bests, for exercises they may log. A handful of queries.
    """
    ids = [value.strip() for value in str(raw_ids or "").split(",") if value.strip()]
    if not ids:
        raise invalid("Send exercise_ids.", "exercise_ids")
    if len(ids) > PREFILL_MAX:
        raise invalid(f"At most {PREFILL_MAX} exercises at a time.", "exercise_ids")
    if any(not is_valid_uuid(value) for value in ids):
        raise invalid("Every exercise id must be a valid id.", "exercise_ids")

    exercises = {
        row.id: row
        for row in Exercise.objects.filter(loggable_exercises_q(user), id__in=ids).only("id", "measure")
    }
    bests = bests_for(user, exercises)
    lasts = last_times(user, exercises)
    items = {}
    for exercise_id, exercise in exercises.items():
        items[str(exercise_id)] = {
            "last": lasts.get(exercise_id),
            "pbs": [
                payload for payload in (
                    personal_best(best, exercise.measure) for best in bests.get(exercise_id, [])
                ) if payload is not None
            ],
        }
    return {"items": items}
