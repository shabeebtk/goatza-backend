"""
ProgramService: the ONLY writer of program enrollments and day completions.

    POST /training/programs/<id>/start {switch?}  → start (or switch to) one
    POST /training/programs/<id>/skip-day         → skip the current day
    POST /training/programs/<id>/leave            → stop following it
    POST /training/sessions {program_day_id}      → a day done (the session hook)

SELF-PACED. A program is weeks of ordered days; the player is on ONE day (the
enrollment's ``current_day``) and moves on by finishing it with a session
that names it, or by skipping it. ``days_per_week`` is a suggested pace and
nothing is scheduled, so nothing is ever missed or overdue.

ONE ACTIVE PROGRAM per player: the partial unique index, and every write here
under the player's lock (``lock_user``), like routines. Starting another one
answers ``program_active`` (409) with ``active_program``; ``switch=True``
leaves that one first. The same program again returns it (idempotent). A
completed or left program can be started again: a NEW enrollment from its
first day.

THE ORDER of days is (week.number, day.order). Moving on goes FORWARD only:
to the first day after the current one with no completion; none left = the
program is completed (``completed_at`` now, ``current_day`` null).

A DAY COUNTS only when it is the player's current day of their ACTIVE
program: ``complete_day_from_session`` ignores anything else (an earlier
day's repeat, a stale phone, someone else's id) and the session saves either
way. Logging is never gated, and neither is finishing a day of a Pro program
after a downgrade: only STARTING a Pro program needs the Pro library.

NEVER UNDONE. Deleting a session never takes its day back (the badges'
reasoning: progress isn't taken away, and the data is self-reported anyway).
Sessions are soft deleted, so the completion keeps its row and its link and
the reads show no session for a deleted one; a hard delete (an account purge)
sets the link null (SET_NULL). Session PATCH and delete never touch programs.

THE SUMMARY every answer uses (``summary``)::

    {program_id, name, status, done_days (done + skipped), total_days,
     progress (0..1), current_day {id, week, order, title} | null,
     day_done {week, order, title, kind} | null   (what THIS action completed),
     completed (bool: this action finished the program)}
"""

from django.db import transaction
from django.utils import timezone

from apps.training import catalog
from apps.training.errors import PROGRAM_NOT_FOUND_MESSAGE, not_found, program_active
from apps.training.models import (
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    TrainingProgram,
)
from apps.training.services.access import lock_user, require_pro_library
from utils.validations import is_valid_uuid

ACTIVE = ProgramEnrollment.Status.ACTIVE
COMPLETED = ProgramEnrollment.Status.COMPLETED
LEFT = ProgramEnrollment.Status.LEFT
DONE = ProgramDayCompletion.Kind.DONE
SKIPPED = ProgramDayCompletion.Kind.SKIPPED


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def program_days(program_id) -> list:
    """Every day of the program in program order, with its week and routine."""
    return list(
        ProgramDay.objects.filter(week__program_id=program_id)
        .select_related("week", "routine")
        .order_by("week__number", "order")
    )


def day_ref(day) -> dict:
    """``{id, week, order, title}``: how a day is named everywhere ("Week 2 · Day 1")."""
    return {
        "id": str(day.id),
        "week": day.week.number,
        "order": day.order,
        "title": day.display_title,
    }


def summary(enrollment, *, day_done=None, completed=False, total_days=None, done_days=None) -> dict:
    """
    The one shape every program answer carries. ``total_days`` / ``done_days``
    can be passed by a read that counted them in bulk; otherwise they are
    counted here (two queries). A completed program reads as 1.
    """
    if total_days is None:
        total_days = ProgramDay.objects.filter(week__program_id=enrollment.program_id).count()
    if done_days is None:
        done_days = ProgramDayCompletion.objects.filter(enrollment=enrollment).count()
    if enrollment.status == COMPLETED:
        progress = 1.0
    elif total_days:
        progress = round(min(1.0, done_days / total_days), 4)
    else:
        progress = 0.0
    current = enrollment.current_day if enrollment.current_day_id else None
    return {
        "program_id": str(enrollment.program_id),
        "name": enrollment.program.name,
        "status": enrollment.status,
        "done_days": done_days,
        "total_days": total_days,
        "progress": progress,
        "current_day": day_ref(current) if current is not None else None,
        "day_done": day_done,
        "completed": completed,
    }


def _published_program(program) -> TrainingProgram:
    program_id = program.id if isinstance(program, TrainingProgram) else program
    if not program_id or not is_valid_uuid(str(program_id)):
        raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
    found = TrainingProgram.objects.filter(id=program_id, is_published=True).first()
    if found is None:
        raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
    return found


def _active_of(user, *, program_id=None):
    """The player's active enrollment (of that program, when given), locked."""
    queryset = (
        ProgramEnrollment.objects.select_for_update(of=("self",))
        .select_related("program", "current_day__week", "current_day__routine")
        .filter(user=user, status=ACTIVE)
    )
    if program_id is not None:
        queryset = queryset.filter(program_id=program_id)
    return queryset.first()


def _program_id(program):
    program_id = program.id if isinstance(program, TrainingProgram) else program
    if not program_id or not is_valid_uuid(str(program_id)):
        raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
    return program_id


# ---------------------------------------------------------------------------
# moving on
# ---------------------------------------------------------------------------

def _complete_current(enrollment, *, kind, session=None) -> dict:
    """
    Under the enrollment's lock: mark its current day ``kind``, then move to
    the next day in program order with no completion, or complete the program.
    """
    day = enrollment.current_day
    now = timezone.now()
    ProgramDayCompletion.objects.create(
        enrollment=enrollment, day=day, kind=kind, session=session, completed_at=now,
    )

    done_ids = set(
        ProgramDayCompletion.objects.filter(enrollment=enrollment).values_list("day_id", flat=True)
    )
    days = program_days(enrollment.program_id)
    position = (day.week.number, day.order)
    following = next(
        (
            candidate for candidate in days
            if (candidate.week.number, candidate.order) > position
            and candidate.id not in done_ids
        ),
        None,
    )

    if following is not None:
        enrollment.current_day = following
    else:
        enrollment.status = COMPLETED
        enrollment.completed_at = now
        enrollment.current_day = None
    enrollment.save()

    return summary(
        enrollment,
        day_done={
            "week": day.week.number,
            "order": day.order,
            "title": day.display_title,
            "kind": kind,
        },
        completed=following is None,
        total_days=len(days),
        done_days=len(done_ids),
    )


class ProgramService:

    @staticmethod
    def start(user, program, *, switch=False):
        """
        ``(enrollment, created)``. ``program`` is a TrainingProgram or its id.

        Refusals: ``not_found`` (unpublished, or no days), ``plan_required``
        (a Pro program without the Pro library: the upgrade sheet), and
        ``program_active`` 409 while another program is active and
        ``switch`` is not set.
        """
        with transaction.atomic():
            user = lock_user(user)
            program = _published_program(program)

            active = _active_of(user)
            if active is not None and active.program_id == program.id:
                return active, False

            if program.access == catalog.PRO:
                require_pro_library(user)

            if active is not None:
                if not switch:
                    raise program_active(active.program)
                active.status = LEFT
                active.left_at = timezone.now()
                active.current_day = None
                active.save()

            days = program_days(program.id)
            if not days:
                raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
            enrollment = ProgramEnrollment.objects.create(
                user=user, program=program, status=ACTIVE, current_day=days[0],
            )
        return enrollment, True

    @staticmethod
    def complete_day_from_session(user, session, program_day_id):
        """
        Called by ``SessionService.create`` INSIDE its transaction, after the
        session is written. The summary when the day counted, else None (and
        the session saves either way): it counts only when ``program_day_id``
        is the current day of the player's ACTIVE program.
        """
        if not program_day_id or not is_valid_uuid(str(program_day_id)):
            return None
        enrollment = _active_of(user)
        if enrollment is None or str(enrollment.current_day_id) != str(program_day_id):
            return None
        return _complete_current(enrollment, kind=DONE, session=session)

    @staticmethod
    def skip_day(user, program) -> dict:
        """
        Mark the current day of that ACTIVE program skipped and move on,
        exactly like a done day (skipping the last one completes it). Not
        active → ``not_found``. The summary; the view evaluates the badge
        when ``completed``.
        """
        program_id = _program_id(program)
        with transaction.atomic():
            user = lock_user(user)
            enrollment = _active_of(user, program_id=program_id)
            if enrollment is None:
                raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
            return _complete_current(enrollment, kind=SKIPPED)

    @staticmethod
    def leave(user, program) -> ProgramEnrollment:
        """That ACTIVE program → left (its completions stay). Not active → ``not_found``."""
        program_id = _program_id(program)
        with transaction.atomic():
            user = lock_user(user)
            enrollment = _active_of(user, program_id=program_id)
            if enrollment is None:
                raise not_found(PROGRAM_NOT_FOUND_MESSAGE)
            enrollment.status = LEFT
            enrollment.left_at = timezone.now()
            enrollment.current_day = None
            enrollment.save()
        return enrollment
