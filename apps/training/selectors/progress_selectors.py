"""
Progress: one drill's best over time, and the weekly overview.

    GET /training/exercises/<id>/progress?metric=&bucket=&days=30|90|180|365|0
    GET /training/progress?weeks=4|12|26|52

THE WINDOW. The plan's history (``person.training_history_days``) clamps
both: ``days_shown`` = min(requested, history_days) (0 = all → history_days),
``weeks_shown`` = min(requested, ceil(history_days / 7)); ``limited`` says the
plan cut it. Ranges are measured from the player's own today
(``StreakService.today_for``): "90 days" is today and the 89 before it.

THE VALUES follow the personal-best rules exactly (``catalog.pb_value``,
``bucket_of``, ``metric_label``): ``best_set`` is weight × reps, a "min"
metric takes the lowest, a "max" metric ignores 0, buckets keep apples with
apples (30 s touches never against 60 s), sides apart, ties to the earliest.
Only NOT-deleted sessions count. The all-time ``pb`` is never clamped: it is
the same number the drill's page shows.

THE SERIES has ONE POINT PER DAY (the session's ``local_date``): that day's
best for the metric, bucket and side, by the same max / min rule. Its
``session_id`` is the session that holds that best, ties to the EARLIER
session, as the personal bests do. Two sessions on one day would otherwise be
two points at the same spot on a time axis. ``buckets[].sessions`` still
counts sessions.
"""

import datetime
import math

from django.db.models import Count, IntegerField, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce

from apps.streaks.services.streak_service import StreakService
from apps.training import catalog
from apps.training.errors import invalid, not_found
from apps.training.models import Exercise, SessionExercise, SessionSet, TrainingSession
from apps.training.selectors.common import visible_exercises_q
from apps.training.services.access import history_days

DAYS_CHOICES = (30, 90, 180, 365, 0)
DAYS_DEFAULT = 90
WEEKS_CHOICES = (4, 12, 26, 52)
WEEKS_DEFAULT = 12
SET_FIELDS = ("reps", "weight_kg", "seconds", "count", "distance_m", "made", "attempts", "rounds")


def _choice(params, name, choices, default):
    raw = params.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip()
    if not text.isdigit() or int(text) not in choices:
        listed = ", ".join(str(value) for value in choices)
        raise invalid(f"Choose one of {listed}.", name)
    return int(text)


def _better(metric, value, current) -> bool:
    if current is None:
        return True
    if metric["best"] == catalog.MAX:
        return value > current
    return value < current


def _metric_payload(metric, bucket=0) -> dict:
    return {
        "key": metric["key"],
        "label": catalog.metric_label(metric, bucket),
        "field": metric["field"],
        "best": metric["best"],
    }


# ---------------------------------------------------------------------------
# one drill
# ---------------------------------------------------------------------------

def progress_exercise(user, exercise_id):
    """
    Any exercise they may see (the detail's rule), or one they have logged:
    a locked Pro drill included (logging is never gated), and a library drill
    unpublished since, or their custom one deleted since, that they logged.
    Anything else is the detail's not_found.
    """
    logged = SessionExercise.objects.filter(session__user=user).values("exercise_id")
    exercise = (
        Exercise.objects
        .filter(Q(owner__isnull=True) | Q(owner=user))
        .filter(visible_exercises_q(user) | Q(id__in=logged))
        .filter(id=exercise_id)
        .first()
    )
    if exercise is None:
        raise not_found()
    return exercise


def days_range(user, requested, today=None) -> dict:
    """``{days_requested, days_shown, limited, start}`` (start None = everything)."""
    limit = history_days(user)
    shown, limited = requested, False
    if limit is not None:
        limit = max(int(limit), 1)
        if requested == 0 or requested > limit:
            shown, limited = limit, True
    start = None
    if shown:
        today = today or StreakService.today_for(user)
        start = today - datetime.timedelta(days=shown - 1)
    return {"days_requested": requested, "days_shown": shown, "limited": limited, "start": start}


def exercise_progress(user, exercise_id, params) -> dict:
    """GET /training/exercises/<id>/progress. One query for the sets."""
    exercise = progress_exercise(user, exercise_id)
    metrics = catalog.MEASURES[exercise.measure]["pb_metrics"]

    metric_key = (params.get("metric") or "").strip() or metrics[0]["key"]
    metric = next((row for row in metrics if row["key"] == metric_key), None)
    if metric is None:
        raise invalid("Choose one of this drill's metrics.", "metric")
    window = days_range(user, _choice(params, "days", DAYS_CHOICES, DAYS_DEFAULT))

    # Every set of theirs, oldest first (the PB order: ties go to the earliest).
    sets = list(
        SessionSet.objects
        .filter(
            session_exercise__session__user=user,
            session_exercise__session__is_deleted=False,
            session_exercise__exercise=exercise,
        )
        .order_by(
            "session_exercise__session__started_at",
            "session_exercise__session__id",
            "session_exercise__order",
            "order",
            "id",
        )
        .values(
            *SET_FIELDS, "side",
            "session_exercise__measure",
            "session_exercise__session_id",
            "session_exercise__session__local_date",
        )
    )
    # A drill's measure can't change once it is logged; the snapshot rules,
    # exactly as the personal bests read it.
    sets = [row for row in sets if row["session_exercise__measure"] == exercise.measure]

    bucketed = bool(metric.get("bucket"))
    buckets = []
    if bucketed:
        sessions_by_bucket = {}
        for row in sets:
            sessions_by_bucket.setdefault(catalog.bucket_of(metric, row), set()).add(
                row["session_exercise__session_id"]
            )
        buckets = [
            {"bucket": bucket, "label": catalog.metric_label(metric, bucket), "sessions": len(ids)}
            for bucket, ids in sorted(
                sessions_by_bucket.items(), key=lambda item: (-len(item[1]), item[0])
            )
        ]

    raw_bucket = params.get("bucket")
    if raw_bucket is not None and str(raw_bucket).strip() != "":
        text = str(raw_bucket).strip()
        known = {row["bucket"] for row in buckets} if bucketed else {0}
        if not text.isdigit() or int(text) not in known:
            raise invalid("Choose one of this drill's buckets.", "bucket")
        bucket = int(text)
    elif not bucketed:
        bucket = 0
    else:
        bucket = catalog.bucket_of(metric, sets[-1]) if sets else None

    sides = ["left", "right"] if exercise.per_side else [""]
    series = {side: {} for side in sides}   # side → {local_date: that day's best point}
    pb = None
    for row in sets:
        if bucketed and catalog.bucket_of(metric, row) != bucket:
            continue
        value = catalog.pb_value(metric, row)
        if value is None:
            continue
        side = row["side"] or ""
        local_date = row["session_exercise__session__local_date"]
        if pb is None or _better(metric, value, pb["value"]):
            pb = {"value": value, "achieved_on": local_date, "side": side}
        if side not in series:
            continue
        if window["start"] is not None and local_date < window["start"]:
            continue
        # Strictly better only: the sets come oldest session first, so a tie
        # keeps the earlier session's point.
        point = series[side].get(local_date)
        if point is None or _better(metric, value, point["value"]):
            series[side][local_date] = {
                "date": local_date, "value": value,
                "session_id": row["session_exercise__session_id"],
            }

    return {
        "metric": _metric_payload(metric, bucket or 0),
        "metrics": [_metric_payload(row) for row in metrics],
        "buckets": buckets,
        "bucket": bucket,
        "per_side": exercise.per_side,
        "series": [
            {
                "side": side,
                # One point a day, oldest first.
                "points": [
                    {
                        "date": point["date"].isoformat(),
                        "value": catalog.number(point["value"]),
                        "session_id": str(point["session_id"]),
                    }
                    for point in sorted(points.values(), key=lambda p: p["date"])
                ],
            }
            for side, points in series.items()
        ],
        "pb": None if pb is None else {
            "value": catalog.number(pb["value"]),
            "achieved_on": pb["achieved_on"].isoformat(),
            "side": pb["side"],
        },
        "range": {
            "days_requested": window["days_requested"],
            "days_shown": window["days_shown"],
            "limited": window["limited"],
        },
    }


# ---------------------------------------------------------------------------
# the weekly overview
# ---------------------------------------------------------------------------

def weekly_overview(user, params) -> dict:
    """
    GET /training/progress: ISO weeks (Monday first) in the player's zone,
    oldest first, the current (partial) week last. Two grouped queries: the
    sessions by local date (count, Σ duration, Σ ``stats.sets``) and the
    played Match diary entries by date (the streak's ``day_counts`` source).
    """
    from apps.matches.models import MatchEntry

    requested = _choice(params, "weeks", WEEKS_CHOICES, WEEKS_DEFAULT)
    limit = history_days(user)
    shown, limited = requested, False
    if limit is not None:
        cap = max(1, math.ceil(max(int(limit), 1) / 7))
        if requested > cap:
            shown, limited = cap, True

    today = StreakService.today_for(user)
    this_monday = today - datetime.timedelta(days=today.weekday())
    first_monday = this_monday - datetime.timedelta(weeks=shown - 1)
    last_day = this_monday + datetime.timedelta(days=6)

    weeks = {
        first_monday + datetime.timedelta(weeks=index): {
            "sessions": 0, "seconds": 0, "sets": 0, "matches": 0,
        }
        for index in range(shown)
    }

    def monday(day):
        return day - datetime.timedelta(days=day.weekday())

    sessions = (
        TrainingSession.objects
        .filter(user=user, is_deleted=False, local_date__gte=first_monday, local_date__lte=last_day)
        .order_by()
        .values("local_date")
        .annotate(
            n=Count("id"),
            seconds=Sum("duration_seconds"),
            sets=Sum(Coalesce(Cast(KeyTextTransform("sets", "stats"), IntegerField()), 0)),
        )
    )
    for row in sessions:
        week = weeks.get(monday(row["local_date"]))
        if week is None:
            continue
        week["sessions"] += row["n"]
        week["seconds"] += row["seconds"] or 0
        week["sets"] += row["sets"] or 0

    matches = (
        MatchEntry.objects
        .filter(
            user=user, status=MatchEntry.Status.PLAYED, is_deleted=False,
            date__gte=first_monday, date__lte=last_day,
        )
        .order_by()
        .values("date")
        .annotate(n=Count("id"))
    )
    for row in matches:
        week = weeks.get(monday(row["date"]))
        if week is not None:
            week["matches"] += row["n"]

    results = [
        {
            "start": start.isoformat(),
            "sessions": values["sessions"],
            "minutes": int(values["seconds"] / 60 + 0.5),
            "sets": values["sets"],
            "matches": values["matches"],
        }
        for start, values in weeks.items()
    ]
    return {
        "weeks": results,
        "totals": {
            "sessions": sum(row["sessions"] for row in results),
            "minutes": sum(row["minutes"] for row in results),
            "active_weeks": sum(1 for row in results if row["sessions"] or row["matches"]),
        },
        "range": {"weeks_requested": requested, "weeks_shown": shown, "limited": limited},
    }
