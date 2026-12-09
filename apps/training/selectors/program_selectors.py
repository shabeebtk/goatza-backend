"""
Reads for programs: the list, one program, and home's two keys.

    GET /training/programs?sport_id=   → {results [ProgramItem]}
    GET /training/programs/<id>        → ProgramItem + {description, weeks}

A ProgramItem::

    {id, slug, name, summary, level, access, locked, sport_ids, goals [keys],
     weeks_count, days_count, days_per_week, estimated_minutes, equipment,
     spaces, thumb_url, enrollment | null}

  * ``estimated_minutes``: the average of its days' routines (each by the
    routine helper, ``serializers.estimated_minutes``), rounded the same way
    (to the nearest 5, at least 5).
  * ``equipment``: the union over every day; ``spaces``: where EVERY day can
    be done (the intersection of the days' routine spaces).
  * ``thumb_url``: the first day's routine thumb.
  * ``enrollment``: the player's ACTIVE enrollment of it, else their most
    recent COMPLETED one (a left one is never shown): the program summary
    (``program_service.summary``, ``day_done`` null, ``completed`` false)
    plus ``id``, ``started_at``, ``completed_at``.
  * ``locked``: a Pro program without the Pro library. A locked program is
    fully readable; only starting it is refused.

The list is a constant number of queries: one prefetch tree for the programs
(weeks → days → routine → items → exercise, equipment, media), one for the
enrollments and one for their completion counts.
"""

from django.db.models import Count, Prefetch

from apps.training import catalog
from apps.training import sports as sport_rules
from apps.training.errors import PROGRAM_NOT_FOUND_MESSAGE, invalid, not_found
from apps.training.models import (
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    ProgramWeek,
    TrainingProgram,
    TrainingSettings,
)
from apps.training.selectors.common import routine_items_prefetch
from apps.training.serializers import (
    estimated_minutes,
    exercise_thumb,
    routine_equipment,
    routine_locked,
    routine_spaces,
)
from apps.training.services.access import has_pro_library, player_sports, primary_sport_id
from apps.training.services.program_service import summary
from utils.validations import is_valid_uuid

ACTIVE = ProgramEnrollment.Status.ACTIVE
COMPLETED = ProgramEnrollment.Status.COMPLETED
SUGGESTED_MAX = 4
PREVIEW_MAX = 4


# ---------------------------------------------------------------------------
# querysets
# ---------------------------------------------------------------------------

def program_tree():
    """Programs with everything a ProgramItem and the detail read (published or not)."""
    days = (
        ProgramDay.objects.order_by("order")
        .select_related("routine")
        .prefetch_related(routine_items_prefetch(prefix="routine__"))
    )
    weeks = (
        ProgramWeek.objects.order_by("number")
        .prefetch_related(Prefetch("days", queryset=days, to_attr="ordered_days"))
    )
    return TrainingProgram.objects.prefetch_related(
        "sports", "goals",
        Prefetch("weeks", queryset=weeks, to_attr="ordered_weeks"),
    )


def program_queryset():
    """Published programs, with the whole tree."""
    return program_tree().filter(is_published=True)


def _days(program) -> list:
    """Every day in program order, from the prefetch."""
    return [day for week in program.ordered_weeks for day in week.ordered_days]


def _items(routine) -> list:
    items = getattr(routine, "ordered_items", None)
    return list(routine.items.all()) if items is None else items


# ---------------------------------------------------------------------------
# enrollments: the one shown per program
# ---------------------------------------------------------------------------

def shown_enrollments(user, program_ids) -> dict:
    """
    ``{program_id: enrollment}``: the ACTIVE one, else the most recently
    completed. Each carries ``done_days`` (one grouped count for all).
    """
    rows = (
        ProgramEnrollment.objects
        .filter(user=user, program_id__in=list(program_ids), status__in=[ACTIVE, COMPLETED])
        .select_related("program", "current_day__week", "current_day__routine")
        .order_by("program_id", "-completed_at", "-started_at")
    )
    shown = {}
    for row in rows:
        current = shown.get(row.program_id)
        if current is None or (row.status == ACTIVE and current.status != ACTIVE):
            shown[row.program_id] = row
    counts = dict(
        ProgramDayCompletion.objects
        .filter(enrollment_id__in=[row.id for row in shown.values()])
        .order_by()
        .values("enrollment_id")
        .annotate(n=Count("id"))
        .values_list("enrollment_id", "n")
    )
    for row in shown.values():
        row.done_days = counts.get(row.id, 0)
    return shown


def enrollment_payload(enrollment, total_days) -> dict:
    payload = summary(enrollment, total_days=total_days, done_days=enrollment.done_days)
    payload.update({
        "id": str(enrollment.id),
        "started_at": enrollment.started_at,
        "completed_at": enrollment.completed_at,
    })
    return payload


# ---------------------------------------------------------------------------
# payloads
# ---------------------------------------------------------------------------

def _average_minutes(days):
    if not days:
        return None
    average = sum(estimated_minutes(_items(day.routine)) for day in days) / len(days)
    return max(5, int(average / 5 + 0.5) * 5)


def _spaces(days) -> list:
    allowed = set(catalog.SPACE_KEYS)
    for day in days:
        allowed &= set(routine_spaces(_items(day.routine)))
    return [key for key, _ in catalog.SPACES if key in allowed]


def _equipment(days) -> list:
    keys = []
    for day in days:
        for key in routine_equipment(_items(day.routine)):
            if key not in keys:
                keys.append(key)
    return keys


def _thumb(days):
    if not days:
        return None
    items = _items(days[0].routine)
    return exercise_thumb(items[0].exercise) if items else None


def program_item(program, *, has_pro, enrollment=None) -> dict:
    days = _days(program)
    return {
        "id": str(program.id),
        "slug": program.slug,
        "name": program.name,
        "summary": program.summary,
        "level": program.level,
        "access": program.access,
        "locked": program.access == catalog.PRO and not has_pro,
        "sport_ids": sorted(str(sport.id) for sport in program.sports.all()),
        "goals": [goal.key for goal in program.goals.all()],
        "weeks_count": len(program.ordered_weeks),
        "days_count": len(days),
        "days_per_week": program.days_per_week,
        "estimated_minutes": _average_minutes(days),
        "equipment": _equipment(days),
        "spaces": _spaces(days),
        "thumb_url": _thumb(days),
        "enrollment": enrollment_payload(enrollment, len(days)) if enrollment else None,
    }


def _routine_ref(routine, *, has_pro) -> dict:
    items = _items(routine)
    return {
        "id": str(routine.id),
        "name": routine.name,
        "estimated_minutes": estimated_minutes(items),
        "exercises_count": len(items),
        "locked": routine_locked(routine, has_pro),
        # Unpublished since: the day shows the routine as removed.
        "available": routine.is_official and routine.is_published,
        "preview": [item.exercise.name for item in items[:PREVIEW_MAX]],
    }


def program_detail(user, program, *, has_pro=None, enrollment=None) -> dict:
    """
    ProgramItem + ``description`` and ``weeks``. Each day's ``state`` comes
    from the enrollment shown: done / skipped (its completion), current, or
    upcoming (every day without one). ``session_id`` is null for a skipped
    day and for a session deleted since (the day stays done).
    """
    if has_pro is None:
        has_pro = has_pro_library(user)
    if enrollment is None:
        enrollment = shown_enrollments(user, [program.id]).get(program.id)

    completions = {}
    if enrollment is not None:
        completions = {
            day_id: (kind, completed_at, None if deleted else session_id)
            for day_id, kind, completed_at, session_id, deleted in (
                ProgramDayCompletion.objects.filter(enrollment=enrollment)
                .values_list("day_id", "kind", "completed_at", "session_id", "session__is_deleted")
            )
        }
    current_id = enrollment.current_day_id if enrollment is not None else None

    payload = program_item(program, has_pro=has_pro, enrollment=enrollment)
    payload["description"] = program.description
    weeks = []
    for week in program.ordered_weeks:
        days = []
        for day in week.ordered_days:
            kind, completed_at, session_id = completions.get(day.id, (None, None, None))
            if kind is not None:
                state = kind
            elif day.id == current_id:
                state = "current"
            else:
                state = "upcoming"
            days.append({
                "id": str(day.id),
                "order": day.order,
                "title": day.display_title,
                "notes": day.notes,
                "routine": _routine_ref(day.routine, has_pro=has_pro),
                "state": state,
                "completed_at": completed_at,
                "session_id": str(session_id) if session_id else None,
            })
        weeks.append({
            "number": week.number,
            "title": week.title,
            "notes": week.notes,
            "days": days,
        })
    payload["weeks"] = weeks
    return payload


# ---------------------------------------------------------------------------
# the reads
# ---------------------------------------------------------------------------

def _sport_id(user, params):
    raw = (params.get("sport_id") or "").strip()
    if raw and not is_valid_uuid(raw):
        raise invalid("Choose a valid sport.", "sport_id")
    return raw or primary_sport_id(player_sports(user))


def programs_list(user, params) -> dict:
    """Published programs covering the sport (default: the primary), by order."""
    sport_id = _sport_id(user, params)
    rows = program_queryset()
    if sport_id:
        rows = sport_rules.for_sports(rows, [sport_id])
    rows = list(rows.order_by("order", "name", "id"))
    has_pro = has_pro_library(user)
    shown = shown_enrollments(user, [row.id for row in rows])
    return {
        "results": [
            program_item(row, has_pro=has_pro, enrollment=shown.get(row.id)) for row in rows
        ],
    }


def published_program(program_id):
    """A published program with the whole prefetch, else not_found."""
    program = program_queryset().filter(id=program_id).first() if is_valid_uuid(
        str(program_id)
    ) else None
    if program is None:
        raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
    return program


def program_detail_payload(user, program_id) -> dict:
    return program_detail(user, published_program(program_id))


def followed_program_payload(user, program_id) -> dict:
    """
    The detail after a skip or a leave: the program may have been unpublished
    since it was started (a started program keeps working), so it is read
    whatever its flag. The service has already refused anything not theirs.
    """
    program = program_tree().filter(id=program_id).first()
    if program is None:
        raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
    return program_detail(user, program)


# ---------------------------------------------------------------------------
# home
# ---------------------------------------------------------------------------

def home_program(user):
    """
    The ACTIVE enrollment's summary + ``routine {id, name, estimated_minutes,
    exercises_count}`` of its current day, or None. The program may have been
    unpublished since: a started program keeps working.
    """
    enrollment = (
        ProgramEnrollment.objects.filter(user=user, status=ACTIVE)
        .select_related("program", "current_day__week", "current_day__routine")
        .first()
    )
    if enrollment is None:
        return None
    payload = summary(enrollment)
    routine = enrollment.current_day.routine if enrollment.current_day_id else None
    if routine is not None:
        items = list(routine.items.all())
        payload["routine"] = {
            "id": str(routine.id),
            "name": routine.name,
            "estimated_minutes": estimated_minutes(items),
            "exercises_count": len(items),
        }
    else:
        payload["routine"] = None
    return payload


def programs_suggested(user, settings, sport_ids, limit=SUGGESTED_MAX) -> list:
    """
    Published programs covering any of the player's sports: free first unless
    they have the Pro library, then how many of their goals it serves, then
    its order. Only asked when there is no active program.
    """
    has_pro = has_pro_library(user)
    rows = program_queryset()
    if sport_ids:
        rows = sport_rules.for_sports(rows, sport_ids)
    rows = list(rows)
    goal_ids = {goal.id for goal in settings.goals.all()} if settings else set()

    def rank(program):
        locked_rank = 0 if has_pro or program.access == catalog.FREE else 1
        overlap = len(goal_ids & {goal.id for goal in program.goals.all()})
        return (locked_rank, -overlap, program.order, program.name)

    rows = sorted(rows, key=rank)[:limit]
    shown = shown_enrollments(user, [row.id for row in rows])
    return [program_item(row, has_pro=has_pro, enrollment=shown.get(row.id)) for row in rows]


def home_programs(user, settings: TrainingSettings | None, sport_ids) -> dict:
    """``{program, programs_suggested}`` for GET /training/home."""
    program = home_program(user)
    suggestions = [] if program is not None else programs_suggested(user, settings, sport_ids)
    return {"program": program, "programs_suggested": suggestions}
