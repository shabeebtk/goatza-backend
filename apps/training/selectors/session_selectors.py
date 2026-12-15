"""
Reads for sessions: the list (with the history window), one session, the
calendar, the bests, the profile line and the share card.

THE HISTORY WINDOW (``person.training_history_days``): with N days, only
sessions with ``local_date`` ≥ today − (N − 1) are listed or opened; older
ones are counted (``hidden_count``), kept, never deleted, and come back with
Pro. The calendar and the bests are NOT clamped: they are the shape of the
player's year, not their logs.
"""

import datetime

from django.db.models import Min

from apps.accounts.models import User
from apps.moderation.services.block_services import BlockService
from apps.streaks import sources
from apps.streaks.models import ActivityStreak
from apps.streaks.services.streak_service import DEFAULT_WEEKLY_GOAL, StreakService
from apps.training import catalog
from apps.training.errors import (
    SESSION_NOT_FOUND_MESSAGE,
    SUMMARY_NOT_FOUND_MESSAGE,
    TrainingError,
    invalid,
    not_found,
)
from apps.training.models import PersonalBest, TrainingSession, TrainingSettings
from apps.training.selectors.common import (
    active_media_prefetch,
    history_limit,
    page,
    session_exercises_prefetch,
    window_start,
)
from apps.training.serializers import (
    exercise_thumb,
    pb_payload,
    session_detail,
    session_item,
)
from apps.training.services.access import card_designs_allowed, history_days

CARD_PBS_MAX = 2

LIST_FIELDS = (
    ("local_date", True, "date"),
    ("started_at", True, "datetime"),
    ("id", True, "uuid"),
)


def sessions_page(user, cursor) -> dict:
    """GET /training/sessions?cursor= → {results, next_cursor, history_limit}"""
    rows = (
        TrainingSession.objects
        .filter(user=user, is_deleted=False)
        .prefetch_related(session_exercises_prefetch())
        .order_by("-local_date", "-started_at", "-id")
    )
    start = window_start(user)
    hidden = 0
    if start is not None:
        hidden = rows.filter(local_date__lt=start).count()
        rows = rows.filter(local_date__gte=start)

    page_rows, next_cursor = page(
        rows, LIST_FIELDS, cursor,
        lambda row: (row.local_date.isoformat(), row.started_at.isoformat(), row.id),
    )
    return {
        "results": [session_item(row) for row in page_rows],
        "next_cursor": next_cursor,
        "history_limit": history_limit(history_days(user), hidden),
    }


def own_session(user, session_id):
    """Their own, not deleted (any date); else not_found."""
    session = (
        TrainingSession.objects
        .filter(id=session_id, user=user, is_deleted=False)
        .prefetch_related(session_exercises_prefetch(with_sets=True))
        .first()
    )
    if session is None:
        raise not_found(SESSION_NOT_FOUND_MESSAGE)
    return session


def outside_window(user, session) -> bool:
    start = window_start(user)
    return start is not None and session.local_date < start


def session_detail_payload(user, session) -> dict:
    """The detail, or ``{locked: true, id, name, local_date}`` outside the window."""
    if outside_window(user, session):
        return {
            "locked": True,
            "id": str(session.id),
            "name": session.name,
            "local_date": session.local_date.isoformat(),
        }
    return session_detail(session, user=user)


# ---------------------------------------------------------------------------
# calendar and bests
# ---------------------------------------------------------------------------

def calendar(user, raw_month) -> dict:
    """GET /training/calendar?month=YYYY-MM → {month, days} (only active days)."""
    try:
        year, month = (int(part) for part in str(raw_month or "").split("-"))
        first = datetime.date(year, month, 1)
    except (TypeError, ValueError):
        raise invalid("Send a month as YYYY-MM.", "month")
    following = datetime.date(year + (month == 12), month % 12 + 1, 1)
    last = following - datetime.timedelta(days=1)

    days = sources.day_counts(user, first, last)
    return {
        "month": f"{year:04d}-{month:02d}",
        "days": [
            {"date": day.isoformat(), "training": counts["training"], "matches": counts["matches"]}
            for day, counts in sorted(days.items())
        ],
    }


def bests(user) -> dict:
    """GET /training/bests: every best, by exercise, most recent achievement first."""
    rows = (
        PersonalBest.objects
        .filter(user=user)
        .select_related("exercise__category", "session_set__session_exercise")
        .prefetch_related(active_media_prefetch("exercise__"))
        .order_by("-achieved_on", "metric", "bucket", "side")
    )
    grouped = {}
    for row in rows:
        entry = grouped.get(row.exercise_id)
        if entry is None:
            exercise = row.exercise
            entry = grouped[row.exercise_id] = {
                "latest": row.achieved_on,
                "exercise": {
                    "id": str(exercise.id),
                    "name": exercise.name,
                    "measure": exercise.measure,
                    "category_key": exercise.category.key,
                    "thumb_url": exercise_thumb(exercise),
                },
                "pbs": [],
            }
        payload = pb_payload(
            row.exercise.measure, row.metric, row.bucket, row.side, row.value,
            achieved_on=row.achieved_on,
            session_id=row.session_set.session_exercise.session_id,
            with_meta=True,
        )
        if payload is not None:
            entry["pbs"].append(payload)
        entry["latest"] = max(entry["latest"], row.achieved_on)

    ordered = sorted(grouped.values(), key=lambda item: item["latest"], reverse=True)
    return {
        "exercises": [{"exercise": item["exercise"], "pbs": item["pbs"]} for item in ordered]
    }


# ---------------------------------------------------------------------------
# the profile line
# ---------------------------------------------------------------------------

def _summary_owner(actor, username):
    """
    ``(owner, is_owner, shown)`` for GET /training/summary/<username>, or
    raises the one not_found. THE RULE, in one place: ``summary`` answers with
    it and ``summary_visible`` (the profile payload's
    ``training_summary_visible``) asks it, so the flag can never promise a
    summary the endpoint then 404s.
    """
    viewer = actor.user if actor is not None and actor.is_user else None
    owner = (
        User.objects
        .filter(
            username=username, is_active=True, deletion_requested_at__isnull=True,
            role=User.Role.PLAYER,
        ).first()
        if username else None
    )
    if owner is None:
        raise not_found(SUMMARY_NOT_FOUND_MESSAGE)

    is_owner = viewer is not None and viewer.id == owner.id and actor.is_user
    settings = TrainingSettings.objects.filter(user=owner).first()
    shown = bool(settings and settings.show_on_profile)
    if not is_owner:
        if not shown or BlockService.is_blocked_between(actor, target_user=owner):
            raise not_found(SUMMARY_NOT_FOUND_MESSAGE)
    return owner, is_owner, shown


def summary_visible(actor, username) -> bool:
    """Would GET /training/summary/<username> answer 200 for this actor?"""
    try:
        _summary_owner(actor, username)
    except TrainingError:
        return False
    return True


def summary(actor, username) -> dict:
    """
    GET /training/summary/<username>. ONE not_found for every refusal, never
    saying which (the ``get_showcase_user`` reasoning): no such username,
    inactive or deletion requested, not a player, a block either way with the
    viewer, or ``show_on_profile`` off (or no settings row) for anyone but the
    owner. The owner always reads their own: a preview needs no toggle.
    """
    owner, is_owner, shown = _summary_owner(actor, username)

    today = StreakService.today_for(owner)
    this_monday = today - datetime.timedelta(days=today.weekday())
    window_from = this_monday - datetime.timedelta(days=28)

    live = TrainingSession.objects.filter(user=owner, is_deleted=False)
    sessions_4w = live.filter(local_date__gte=window_from, local_date__lt=this_monday).count()
    totals = live.aggregate(first=Min("local_date"))
    streak = ActivityStreak.objects.filter(user=owner).first()

    return {
        "username": owner.username,
        "is_owner": is_owner,
        "shown": shown if is_owner else True,
        "per_week": round(sessions_4w / 4, 1),
        "sessions_4w": sessions_4w,
        "total_sessions": live.count(),
        "current_streak_weeks": StreakService.effective_current(streak, today),
        "longest_streak_weeks": streak.longest_weeks if streak else 0,
        "since": totals["first"].isoformat() if totals["first"] else None,
    }


# ---------------------------------------------------------------------------
# the share card
# ---------------------------------------------------------------------------

def card(user, session_id) -> dict:
    """
    GET /training/sessions/<id>/card (owner only; anyone else, deleted or
    outside the window → not_found). Nothing here is cached.
    """
    session = own_session(user, session_id)
    if outside_window(user, session):
        raise not_found(SESSION_NOT_FOUND_MESSAGE)

    new_pbs = []
    for row in session.ordered_exercises:
        for set_row in row.sets.all():
            for metric_key in set_row.pb_metrics or []:
                metric = catalog.find_metric(row.measure, metric_key)
                if metric is None or len(new_pbs) >= CARD_PBS_MAX:
                    continue
                bucket = catalog.bucket_of(metric, set_row)
                new_pbs.append({
                    "exercise_name": row.name,
                    "metric": metric_key,
                    "label": catalog.metric_label(metric, bucket),
                    "field": metric["field"],
                    "value": catalog.number(catalog.pb_value(metric, set_row)),
                })

    settings = TrainingSettings.objects.filter(user=user).first()
    today = StreakService.today_for(user)
    week_start = session.local_date - datetime.timedelta(days=session.local_date.weekday())
    week_sessions = TrainingSession.objects.filter(
        user=user, is_deleted=False,
        local_date__gte=week_start, local_date__lte=week_start + datetime.timedelta(days=6),
    ).count()
    profile = getattr(user, "profile", None)

    return {
        "id": str(session.id),
        "name": session.name,
        "local_date": session.local_date.isoformat(),
        "duration_seconds": session.duration_seconds,
        "stats": session.stats or {},
        "exercises_count": len(session.ordered_exercises),
        "sets": sum(len(row.sets.all()) for row in session.ordered_exercises),
        "new_pbs": new_pbs,
        "streak_weeks": StreakService.effective_current(
            ActivityStreak.objects.filter(user=user).first(), today
        ),
        "week": {
            "sessions": week_sessions,
            "goal": settings.weekly_goal if settings else DEFAULT_WEEKLY_GOAL,
        },
        "user": {
            "name": profile.name if profile else (user.username or ""),
            "username": user.username,
            "photo_url": (profile.profile_photo or None) if profile else None,
        },
        "units": {
            "weight": settings.units_weight if settings else TrainingSettings.WeightUnit.KG,
            "distance": settings.units_distance if settings else TrainingSettings.DistanceUnit.METRIC,
        },
        "designs": {
            "allowed": card_designs_allowed(user),
            "all": list(catalog.CARD_DESIGN_KEYS),
        },
    }
