"""
SessionService: the ONLY writer of training sessions.

    POST  /training/sessions                → save a finished session
    PATCH /training/sessions/<id>           → edit (exercises: full replacement)
    POST  /training/sessions/<id>/delete    → soft delete

IDEMPOTENT FINISH. The phone runs the session and sends it ONCE, when it ends,
with its own ``client_id``. A session that already exists for (user,
client_id) answers 200 with the same shape and changes nothing, so the phone
can re-send a finish it is not sure landed. Two concurrent first sends: the
unique constraint decides, the loser's IntegrityError loads the winner.

LOGGING IS NEVER GATED. A Pro drill logs on any plan (the session may have
been started on Pro), and a library drill unpublished since still logs.

In ONE transaction: the session, its exercises (name, measure and per_side
snapshotted) and sets, the stats, the personal bests (``PBService``), the
markers on the sets that set a new best, the streak, then the program day
(``program_day_id``, optional: ``ProgramService.complete_day_from_session``
counts it only when it is the current day of the player's active program;
anything else is ignored and the session saves). PATCH and delete never
touch programs: a day once done stays done.
"""

import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from apps.streaks.services.streak_service import StreakService
from apps.training import catalog
from apps.training.errors import SESSION_NOT_FOUND_MESSAGE, invalid, not_found
from apps.training.models import (
    Exercise,
    SessionExercise,
    SessionSet,
    TrainingRoutine,
    TrainingSession,
    timezone_loads,
)
from apps.training.selectors.common import loggable_exercises_q, window_start
from apps.training.services.access import player_sports, primary_sport_id, require_player
from apps.training.services.cleaning import body_of, clean_int, clean_text
from apps.training.services.pb_service import PBService
from apps.training.services.program_service import ProgramService
from utils.validations import is_valid_uuid

FUTURE_GRACE = datetime.timedelta(minutes=5)
MAX_DURATION = 43200
DEFAULT_NAME = "Training"
BALL_MASTERY = "ball_mastery"
# The measures whose "seconds" is work time (not a stopwatch result).
WORK_TIME_MEASURES = ("time", "count_in_time", "rounds")
COUNT_MEASURES = ("count", "count_in_time")


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------

def compute_stats(exercises) -> dict:
    """
    ``exercises``: ``[(measure, category_key, [set dicts])]``. Pinned by tests.

    {exercises (with ≥ 1 set), sets, reps, count, made, attempts, distance_m,
     volume_kg (Σ weight_kg × reps), work_seconds (Σ seconds over the time,
     count_in_time and rounds measures), highlight {kind, value, of} | null}

    The highlight is raw numbers (the frontend words it in the player's
    units): the first that is > 0 of
      count    → "touches" when every count-measure exercise is in
                 ball_mastery, else "reps_touches"
      made     → "on_target", value made, of attempts
      reps     → "reps"
      distance → "distance" (metres)
      volume   → "volume" (kg)
    ``of`` is null except for on_target.
    """
    totals = {"reps": 0, "count": 0, "made": 0, "attempts": 0, "distance_m": 0}
    volume = Decimal("0")
    work = Decimal("0")
    sets_total = 0
    with_sets = 0
    count_categories = set()

    for measure_key, category_key, sets in exercises:
        if not sets:
            continue
        with_sets += 1
        if measure_key in COUNT_MEASURES:
            count_categories.add(category_key)
        for values in sets:
            sets_total += 1
            for field in totals:
                if values.get(field) is not None:
                    totals[field] += int(values[field])
            if values.get("weight_kg") is not None and values.get("reps") is not None:
                volume += Decimal(str(values["weight_kg"])) * values["reps"]
            if measure_key in WORK_TIME_MEASURES and values.get("seconds") is not None:
                work += Decimal(str(values["seconds"]))

    highlight = None
    if totals["count"] > 0:
        kind = "touches" if count_categories == {BALL_MASTERY} else "reps_touches"
        highlight = {"kind": kind, "value": totals["count"], "of": None}
    elif totals["made"] > 0:
        highlight = {"kind": "on_target", "value": totals["made"], "of": totals["attempts"]}
    elif totals["reps"] > 0:
        highlight = {"kind": "reps", "value": totals["reps"], "of": None}
    elif totals["distance_m"] > 0:
        highlight = {"kind": "distance", "value": totals["distance_m"], "of": None}
    elif volume > 0:
        highlight = {"kind": "volume", "value": catalog.number(volume.quantize(Decimal("0.01"))), "of": None}

    return {
        "exercises": with_sets,
        "sets": sets_total,
        **totals,
        "volume_kg": catalog.number(volume.quantize(Decimal("0.01"))),
        "work_seconds": catalog.number(work.quantize(Decimal("0.01"))),
        "highlight": highlight,
    }


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------

def _moment(value, field):
    moment = parse_datetime(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        raise invalid("Send an ISO 8601 time with an offset.", field)
    return moment


def _local_date(value, user):
    day = parse_date(value) if isinstance(value, str) else None
    if day is None:
        raise invalid("Send a date as YYYY-MM-DD.", "local_date")
    today = StreakService.today_for(user)
    if day < today - datetime.timedelta(days=365) or day > today + datetime.timedelta(days=1):
        raise invalid("The date must be within the last year.", "local_date")
    return day


def _clean_exercises(user, raw):
    """
    ``[(exercise, row values, [set values])]`` ordered by ``order``. Every
    error names its exact field, e.g. ``exercises[2].sets[0].count``.
    """
    if not isinstance(raw, list) or not raw:
        raise invalid("Log at least one exercise.", "exercises")
    if len(raw) > catalog.SESSION_EXERCISES_MAX:
        raise invalid(
            f"A session can have up to {catalog.SESSION_EXERCISES_MAX} exercises.", "exercises"
        )

    ids = []
    for index, row in enumerate(raw):
        if not isinstance(row, dict):
            raise invalid("Each exercise must be an object.", f"exercises[{index}]")
        value = str(row.get("exercise_id") or "")
        if not is_valid_uuid(value):
            raise invalid("Choose an exercise.", f"exercises[{index}].exercise_id")
        ids.append(value)

    found = {
        str(exercise.id): exercise
        for exercise in Exercise.objects.filter(loggable_exercises_q(user), id__in=ids)
        .select_related("category")
    }

    cleaned = []
    total_sets = 0
    for index, row in enumerate(raw):
        prefix = f"exercises[{index}]"
        exercise = found.get(ids[index])
        if exercise is None:
            raise invalid("This exercise can't be logged.", f"{prefix}.exercise_id")
        order = clean_int(row.get("order", index), f"{prefix}.order", 0, 1000, "Order")
        group = clean_int(row.get("group"), f"{prefix}.group", 0, 1000, "Group", allow_null=True)
        notes = clean_text(row.get("notes"), f"{prefix}.notes", 200, "Notes")

        sets_raw = row.get("sets")
        if not isinstance(sets_raw, list) or not sets_raw:
            raise invalid("Log at least one set.", f"{prefix}.sets")
        if len(sets_raw) > catalog.SETS_PER_EXERCISE_MAX:
            raise invalid(
                f"Up to {catalog.SETS_PER_EXERCISE_MAX} sets per exercise.", f"{prefix}.sets"
            )
        total_sets += len(sets_raw)
        if total_sets > catalog.SESSION_SETS_MAX:
            raise invalid(f"A session can have up to {catalog.SESSION_SETS_MAX} sets.", "exercises")

        sets = []
        for set_index, set_raw in enumerate(sets_raw):
            set_prefix = f"{prefix}.sets[{set_index}]"
            if not isinstance(set_raw, dict):
                raise invalid("Each set must be an object.", set_prefix)
            side = set_raw.get("side") or ""
            if exercise.per_side:
                if side not in ("left", "right"):
                    raise invalid("Choose left or right.", f"{set_prefix}.side")
            elif side:
                raise invalid("This drill isn't logged per side.", f"{set_prefix}.side")
            try:
                values = catalog.validate_set(exercise.measure, set_raw)
            except catalog.CatalogError as exc:
                raise invalid(exc.message, f"{set_prefix}.{exc.field}")
            target = set_raw.get("target")
            if target is not None:
                if not isinstance(target, dict):
                    raise invalid("The target must be an object.", f"{set_prefix}.target")
                try:
                    target = catalog.validate_targets(exercise.measure, target, partial=True)
                except catalog.CatalogError as exc:
                    raise invalid(exc.message, f"{set_prefix}.target.{exc.field}")
                target = {key: catalog.number(value) for key, value in target.items()}
            sets.append({
                "order": clean_int(set_raw.get("order", set_index), f"{set_prefix}.order", 0, 1000, "Order"),
                "side": side,
                "values": values,
                "target": target,
            })
        cleaned.append((exercise, {"order": order, "group": group, "notes": notes}, sets))

    cleaned.sort(key=lambda item: item[1]["order"])
    return cleaned


def _write_exercises(session, cleaned):
    rows, set_rows = [], []
    for exercise, values, sets in cleaned:
        row = SessionExercise(
            session=session, exercise=exercise, order=values["order"],
            group=values["group"], notes=values["notes"],
            name=exercise.name, measure=exercise.measure, per_side=exercise.per_side,
        )
        rows.append(row)
        for set_values in sorted(sets, key=lambda item: item["order"]):
            set_rows.append(SessionSet(
                session_exercise=row, order=set_values["order"], side=set_values["side"],
                target=set_values["target"], pb_metrics=[], **set_values["values"],
            ))
    SessionExercise.objects.bulk_create(rows)
    SessionSet.objects.bulk_create(set_rows)


def _stats_of(cleaned) -> dict:
    return compute_stats([
        (exercise.measure, exercise.category.key, [item["values"] for item in sets])
        for exercise, _, sets in cleaned
    ])


def _routine_for(user, routine_id):
    if not routine_id or not is_valid_uuid(str(routine_id)):
        return None
    return (
        TrainingRoutine.objects.filter(id=routine_id, owner=user).first()
        or TrainingRoutine.objects.filter(id=routine_id, owner__isnull=True).first()
    )


def _sport_for(user, raw, routine):
    sports = player_sports(user)
    own = {str(row.sport_id): row.sport_id for row in sports}
    if raw and str(raw) in own:
        return own[str(raw)]
    if routine is not None:
        routine_sports = list(routine.sports.values_list("id", flat=True))
        if len(routine_sports) == 1:
            return routine_sports[0]
    return primary_sport_id(sports)


def _own_session(user, session_id, *, lock=False):
    """Their own, not deleted, inside the history window; else not_found."""
    queryset = TrainingSession.objects.filter(id=session_id, user=user, is_deleted=False)
    if lock:
        queryset = queryset.select_for_update()
    session = queryset.first()
    if session is None:
        raise not_found(SESSION_NOT_FOUND_MESSAGE)
    start = window_start(user)
    if start is not None and session.local_date < start:
        raise not_found(SESSION_NOT_FOUND_MESSAGE)
    return session


def _session_exercise_ids(session):
    return set(SessionExercise.objects.filter(session=session).values_list("exercise_id", flat=True))


def _check_span(started_at, ended_at, field):
    """
    The session's end is not in the future (the start's grace, for clock
    drift) and the session is at most MAX_DURATION long. Without these a live
    session left running overnight, or an end typed a day ahead, was stored
    as it came.
    """
    if ended_at > timezone.now() + FUTURE_GRACE:
        raise invalid("The end can't be in the future.", field)
    if (ended_at - started_at).total_seconds() > MAX_DURATION:
        raise invalid("A session can be at most 12 hours long.", field)


class SessionService:

    @staticmethod
    def create(actor, payload):
        """
        ``(session, new_pbs, created, program)``: ``program`` is the program
        summary when the session completed the current day of the player's
        active program, else None. A re-send (``created`` False) answers
        ``[]`` and None: the first answer had them, and the day is recorded.
        """
        user = require_player(actor)
        body = body_of(payload)

        client_id = str(body.get("client_id") or "")
        if not is_valid_uuid(client_id):
            raise invalid("client_id must be a UUID.", "client_id")

        existing = TrainingSession.objects.filter(user=user, client_id=client_id).first()
        if existing is not None:
            return existing, [], False, None

        program_day_id = body.get("program_day_id")
        if program_day_id in (None, ""):
            program_day_id = None
        elif not is_valid_uuid(str(program_day_id)):
            raise invalid("program_day_id must be a UUID.", "program_day_id")

        source = body.get("source", TrainingSession.Source.LIVE)
        if source not in TrainingSession.Source.values:
            raise invalid("source is live or logged.", "source")

        started_at = _moment(body.get("started_at"), "started_at")
        ended_at = _moment(body.get("ended_at"), "ended_at")
        if started_at > timezone.now() + FUTURE_GRACE:
            raise invalid("The start can't be in the future.", "started_at")
        if ended_at < started_at:
            raise invalid("The end can't be before the start.", "ended_at")
        _check_span(started_at, ended_at, "ended_at")
        duration = clean_int(body.get("duration_seconds"), "duration_seconds", 0, MAX_DURATION, "Duration")
        if duration > (ended_at - started_at).total_seconds() + 60:
            raise invalid("The duration is longer than the session.", "duration_seconds")

        local_date = _local_date(body.get("local_date"), user)
        tz_name = body.get("timezone")
        if not isinstance(tz_name, str) or len(tz_name) > 64 or not timezone_loads(tz_name):
            raise invalid("Choose a valid timezone.", "timezone")

        feel = clean_int(body.get("feel"), "feel", 1, 5, "Feel", allow_null=True)
        notes = clean_text(body.get("notes"), "notes", 1000, "Notes")
        routine = _routine_for(user, body.get("routine_id"))
        name = clean_text(body.get("name"), "name", 80, "Name")
        if not name:
            name = routine.name if routine is not None else DEFAULT_NAME
        sport_id = _sport_for(user, body.get("sport_id"), routine)
        cleaned = _clean_exercises(user, body.get("exercises"))

        with transaction.atomic():
            session = TrainingSession(
                user=user, client_id=client_id, name=name, routine=routine,
                sport_id=sport_id, source=source, started_at=started_at,
                ended_at=ended_at, duration_seconds=duration,
                local_date=local_date, timezone=tz_name, feel=feel, notes=notes,
                stats=_stats_of(cleaned),
            )
            try:
                with transaction.atomic():
                    session.save()
            except IntegrityError:
                winner = TrainingSession.objects.filter(user=user, client_id=client_id).first()
                if winner is None:
                    raise
                return winner, [], False, None

            _write_exercises(session, cleaned)
            new_pbs = PBService.recompute(
                user, [exercise.id for exercise, _, _ in cleaned], session=session
            )
            if new_pbs:
                session.pb_count = len(new_pbs)
                TrainingSession.objects.filter(pk=session.pk).update(pb_count=session.pb_count)
            if routine is not None:
                TrainingRoutine.objects.filter(pk=routine.pk).update(last_used_at=timezone.now())
            StreakService.recompute(user)
            program = ProgramService.complete_day_from_session(user, session, program_day_id)
        return session, new_pbs, True, program

    @staticmethod
    def update(actor, session_id, payload) -> TrainingSession:
        user = require_player(actor)
        body = body_of(payload)
        allowed = {"name", "notes", "feel", "local_date", "started_at", "duration_seconds", "exercises"}
        for key in body:
            if key not in allowed:
                raise invalid("This field can't be edited.", key)

        with transaction.atomic():
            session = _own_session(user, session_id, lock=True)
            if "name" in body:
                session.name = clean_text(body["name"], "name", 80, "Name") or session.name
            if "notes" in body:
                session.notes = clean_text(body["notes"], "notes", 1000, "Notes")
            if "feel" in body:
                session.feel = clean_int(body["feel"], "feel", 1, 5, "Feel", allow_null=True)
            if "local_date" in body:
                session.local_date = _local_date(body["local_date"], user)
            # Corrections after the fact: a session logged as 45 minutes that
            # ran 60, or a live one started late, can be fixed. So on an edit
            # the duration is only held to 0..MAX_DURATION (create keeps "no
            # longer than the session"), and a new start or duration moves
            # ended_at with it.
            if "started_at" in body:
                started_at = _moment(body["started_at"], "started_at")
                if started_at > timezone.now() + FUTURE_GRACE:
                    raise invalid("The start can't be in the future.", "started_at")
                session.started_at = started_at
            if "duration_seconds" in body:
                session.duration_seconds = clean_int(
                    body["duration_seconds"], "duration_seconds", 0, MAX_DURATION, "Duration"
                )
            if "started_at" in body or "duration_seconds" in body:
                session.ended_at = session.started_at + datetime.timedelta(seconds=session.duration_seconds)
                # Only when a time was sent: a name or notes edit never refuses
                # an old session. The refusal lands on the box that moved the end.
                _check_span(
                    session.started_at, session.ended_at,
                    "duration_seconds" if "duration_seconds" in body else "started_at",
                )

            before = _session_exercise_ids(session)
            cleaned = None
            if "exercises" in body:
                cleaned = _clean_exercises(user, body["exercises"])
                session.stats = _stats_of(cleaned)
            session.save()

            if cleaned is not None:
                SessionExercise.objects.filter(session=session).delete()
                _write_exercises(session, cleaned)
                after = {exercise.id for exercise, _, _ in cleaned}
                new_pbs = PBService.recompute(user, before | after, session=session)
                session.pb_count = len(new_pbs)
                TrainingSession.objects.filter(pk=session.pk).update(pb_count=session.pb_count)
            else:
                # Dates moved, maybe: achieved_on follows the session.
                PBService.recompute(user, before)
            StreakService.recompute(user)
        return session

    @staticmethod
    def delete(actor, session_id):
        user = require_player(actor)
        with transaction.atomic():
            session = _own_session(user, session_id, lock=True)
            TrainingSession.objects.filter(pk=session.pk).update(is_deleted=True)
            PBService.recompute(user, _session_exercise_ids(session))
            StreakService.recompute(user)
        return session
