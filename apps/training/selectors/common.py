"""
Pieces every training read shares: the opaque cursor, the history window,
which exercises a player may see or log, and the prefetches that keep a page
at a constant number of queries.
"""

import base64
import binascii
import datetime
import json
import uuid

from django.db.models import Prefetch, Q

from apps.streaks.services.streak_service import StreakService
from apps.training.errors import BAD_CURSOR, invalid
from apps.training.models import (
    Exercise,
    ExerciseMedia,
    PersonalBest,
    RoutineItem,
    SessionExercise,
    SessionSet,
)
from apps.training.services.access import history_days

PAGE_SIZE = 30


# ---------------------------------------------------------------------------
# the cursor: billing's opaque base64 JSON, over any ordering
# ---------------------------------------------------------------------------

def encode_cursor(values) -> str:
    raw = json.dumps([
        value if isinstance(value, int) and not isinstance(value, bool) else str(value)
        for value in values
    ])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _parse_moment(value):
    moment = datetime.datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("naive")
    return moment


# How a cursor value is read back, per field kind. A forged value of the wrong
# kind is ``invalid`` on ``cursor`` before any query runs.
PARSERS = {
    "int": int,
    "str": str,
    "date": datetime.date.fromisoformat,
    "datetime": _parse_moment,
    "uuid": lambda value: uuid.UUID(str(value)),
}


def decode_cursor(value, kinds) -> list:
    try:
        padded = value + "=" * (-len(value) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded))
        if not isinstance(values, list) or len(values) != len(kinds):
            raise ValueError("shape")
        return [PARSERS[kind](raw) for kind, raw in zip(kinds, values)]
    except (ValueError, TypeError, AttributeError, binascii.Error, json.JSONDecodeError):
        raise invalid(BAD_CURSOR, "cursor")


def after(fields, values):
    """
    The keyset filter "after this row" for an ordering. ``fields`` are
    ``(lookup, descending, kind)``, the last one unique (the id).
    """
    condition = Q()
    for index, (lookup, descending, _) in enumerate(fields):
        step = Q(**{f"{lookup}__{'lt' if descending else 'gt'}": values[index]})
        for previous in range(index):
            step &= Q(**{fields[previous][0]: values[previous]})
        condition |= step
    return condition


def page(queryset, fields, cursor, key_of, size=PAGE_SIZE):
    """
    ``(rows, next_cursor)`` for a queryset already ordered by ``fields``.
    ``key_of(row)`` gives the row's values for ``fields``, in order.
    """
    cursor = (cursor or "").strip()
    if cursor:
        values = decode_cursor(cursor, [kind for _, _, kind in fields])
        queryset = queryset.filter(after(fields, values))
    rows = list(queryset[: size + 1])
    more = len(rows) > size
    rows = rows[:size]
    return rows, (encode_cursor(key_of(rows[-1])) if more and rows else None)


# ---------------------------------------------------------------------------
# the history window
# ---------------------------------------------------------------------------

def window_start(user, today=None):
    """
    The first local date the plan shows, or None for the whole history. With
    ``history_days`` = N: today − (N − 1), so "90 days" is today and the 89
    before it.
    """
    days = history_days(user)
    if days is None:
        return None
    today = today or StreakService.today_for(user)
    return today - datetime.timedelta(days=max(days, 1) - 1)


def history_limit(days, hidden_count) -> dict:
    return {"days": days, "hidden_count": hidden_count}


# ---------------------------------------------------------------------------
# which exercises
# ---------------------------------------------------------------------------

def visible_exercises_q(user):
    """Published library rows plus their own not-deleted custom rows."""
    return (
        Q(owner__isnull=True, is_published=True, is_deleted=False)
        | Q(owner=user, is_deleted=False)
    )


def loggable_exercises_q(user):
    """
    What a session may log: any library row that exists (published or not —
    a session started before a drill was unpublished must still save) or
    their own custom row (even one soft-deleted since).
    """
    return Q(owner__isnull=True) | Q(owner=user)


def _active_media_rows(with_animation=False):
    """
    The media a player sees, in order. The movement data of a 3D animation
    (up to 32 KB) is deferred unless asked for: lists only need its poster.
    """
    queryset = ExerciseMedia.objects.filter(is_active=True).order_by("order", "created_at")
    return queryset if with_animation else queryset.defer("animation")


def active_media_prefetch(prefix="", *, with_animation=False):
    return Prefetch(
        f"{prefix}media",
        queryset=_active_media_rows(with_animation),
        to_attr="active_media",
    )


def draft_animations_prefetch():
    """The 3D drills that are switched off, for staff to look at before anyone else does."""
    return Prefetch(
        "media",
        queryset=ExerciseMedia.objects.filter(
            is_active=False, kind=ExerciseMedia.Kind.ANIMATION,
        ).order_by("order", "created_at"),
        to_attr="draft_media",
    )


def exercise_queryset(*, with_animation=False):
    """``with_animation=True`` for a detail only (see ``_active_media_rows``)."""
    return (
        Exercise.objects
        .select_related("category")
        .prefetch_related(
            "sports", "equipment", active_media_prefetch(with_animation=with_animation),
        )
    )


def routine_items_prefetch(prefix=""):
    """A routine's items in order (``ordered_items``); ``prefix`` reaches it from a day."""
    return Prefetch(
        f"{prefix}items",
        queryset=(
            RoutineItem.objects
            .select_related("exercise__category")
            .prefetch_related(
                "exercise__equipment",
                Prefetch(
                    "exercise__media",
                    queryset=_active_media_rows(),
                    to_attr="active_media",
                ),
            )
            .order_by("order")
        ),
        to_attr="ordered_items",
    )


def session_exercises_prefetch(with_sets=False):
    queryset = SessionExercise.objects.order_by("order")
    if with_sets:
        queryset = (
            queryset.select_related("exercise__category")
            .prefetch_related(
                Prefetch("sets", queryset=SessionSet.objects.order_by("order")),
                Prefetch(
                    "exercise__media",
                    queryset=_active_media_rows(),
                    to_attr="active_media",
                ),
            )
        )
    return Prefetch("exercises", queryset=queryset, to_attr="ordered_exercises")


# ---------------------------------------------------------------------------
# bests and the last time
# ---------------------------------------------------------------------------

def bests_for(user, exercise_ids) -> dict:
    """``{exercise_id: [PersonalBest]}`` in one query."""
    found = {}
    rows = (
        PersonalBest.objects
        .filter(user=user, exercise_id__in=list(exercise_ids))
        .select_related("session_set__session_exercise")
        .order_by("metric", "bucket", "side")
    )
    for row in rows:
        found.setdefault(row.exercise_id, []).append(row)
    return found


def recent_sets(user, exercise_ids) -> dict:
    """
    ``{exercise_id: SessionSet}``: the player's most recent completed set of
    each exercise, in one query (Postgres DISTINCT ON).
    """
    rows = (
        SessionSet.objects.filter(
            session_exercise__session__user=user,
            session_exercise__session__is_deleted=False,
            session_exercise__exercise_id__in=list(exercise_ids),
        )
        .select_related("session_exercise")
        .order_by(
            "session_exercise__exercise_id",
            "-session_exercise__session__local_date",
            "-session_exercise__session__started_at",
            "-session_exercise__order",
            "-order",
        )
        .distinct("session_exercise__exercise_id")
    )
    return {row.session_exercise.exercise_id: row for row in rows}


def last_times(user, exercise_ids) -> dict:
    """
    ``{exercise_id: {session_id, local_date, sets [...]}}``: the most recent
    session (not deleted) that logged each exercise, with all of that
    session's sets of it. Two queries. Never clamped by the history window:
    it is the last time, whenever it was.
    """
    from apps.training.serializers import set_values

    rows = list(
        SessionExercise.objects
        .filter(
            session__user=user, session__is_deleted=False,
            exercise_id__in=list(exercise_ids),
        )
        .select_related("session")
        .order_by(
            "exercise_id", "-session__local_date", "-session__started_at", "-order",
        )
        .distinct("exercise_id")
    )
    if not rows:
        return {}
    # The same exercise can appear twice in one session: every row of it there.
    sessions = {row.exercise_id: row.session for row in rows}
    sets = (
        SessionSet.objects
        .filter(
            session_exercise__session_id__in=[session.id for session in sessions.values()],
            session_exercise__exercise_id__in=list(sessions),
        )
        .select_related("session_exercise")
        .order_by("session_exercise__order", "order")
    )
    grouped = {}
    for row in sets:
        exercise_id = row.session_exercise.exercise_id
        if row.session_exercise.session_id != sessions[exercise_id].id:
            continue
        grouped.setdefault(exercise_id, []).append(set_values(row))
    return {
        exercise_id: {
            "session_id": str(session.id),
            "local_date": session.local_date.isoformat(),
            "sets": grouped.get(exercise_id, []),
        }
        for exercise_id, session in sessions.items()
    }
