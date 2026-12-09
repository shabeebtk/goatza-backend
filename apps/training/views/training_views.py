"""
/training/ over HTTP. Thin: read the request, call the service or selector,
shape the answer.

Who: a PLAYER acting as themselves. An org actor gets 403
``switch_to_personal``; a coach, scout or org_user 403 ``players_only``.
Every refusal is ``{code, message}`` in ``data`` with field errors in
``errors[field]``; a plan refusal is billing's own 403 (``plan_required`` /
``plan_limit``), mapped ABOVE everything else.

Writes (POST / PATCH) draw from ``training_writes``, 240/hour per user.
"""

from rest_framework.exceptions import NotFound, PermissionDenied, Throttled

from apps.billing.errors import PlanError, plan_error_response
from apps.training.errors import TrainingError, invalid
from apps.training.selectors.catalog_selectors import catalog_payload, home_payload
from apps.training.selectors.library_selectors import (
    exercise_detail_payload,
    exercise_history,
    exercises_page,
    prefill,
    visible_exercise,
)
from apps.training.selectors import session_selectors
from apps.training.selectors.program_selectors import (
    followed_program_payload,
    program_detail_payload,
    programs_list,
)
from apps.training.selectors.progress_selectors import exercise_progress, weekly_overview
from apps.training.selectors.routine_selectors import (
    readable_routine,
    routine_detail_payload,
    routines_list,
)
from apps.streaks.services.streak_service import StreakService
from apps.training.serializers import session_detail, settings_payload
from apps.training.services.access import require_player
from apps.training.services.exercise_service import ExerciseService
from apps.training.services.program_service import ProgramService
from apps.training.services.routine_service import RoutineService
from apps.training.services.session_service import SessionService
from apps.training.services.settings_service import SettingsService
from apps.training.throttles import TrainingWriteThrottle
from core.views.base_views import BaseAPIView
from utils.errors import error_body
from utils.response import response_data

THROTTLED_MESSAGE = "Too many attempts. Please try again later."


def error_response(code, message, status_code, field=None, **extra):
    return response_data(
        success=False,
        message=message,
        data={"code": code, **error_body(message, field or "non_field_errors"), **extra},
        status_code=status_code,
    )


def _body(request) -> dict:
    """The JSON body as a dict; anything else reads as empty and the service says why."""
    return request.data if isinstance(request.data, dict) else {}


class TrainingBaseView(BaseAPIView):
    """
    A permission refusal is mapped only when its detail is a plain sentence:
    the terms and guardian gates carry structured details of their own, and
    those must reach the client as they always have.
    """

    throttle_classes = [TrainingWriteThrottle]

    def handle_exception(self, exc):
        if isinstance(exc, PlanError):
            return plan_error_response(exc)

        if isinstance(exc, TrainingError):
            return error_response(exc.code, exc.message, exc.status_code, exc.field, **exc.extra)

        if isinstance(exc, PermissionDenied) and isinstance(exc.detail, str):
            return error_response("forbidden", str(exc.detail), 403)

        if isinstance(exc, NotFound):
            return error_response("not_found", str(exc.detail), 404)

        if isinstance(exc, Throttled):
            return error_response(
                "throttled", THROTTLED_MESSAGE, 429, retry_after=int(exc.wait or 0)
            )

        return super().handle_exception(exc)


# ---------------------------------------------------------------------------
# catalog, home, settings
# ---------------------------------------------------------------------------

class CatalogAPIView(TrainingBaseView):
    """GET /training/catalog → everything the client needs to render forms and labels."""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=catalog_payload(user))


class HomeAPIView(TrainingBaseView):
    """GET /training/home → {onboarded, streak, recent, mine, suggested, program, programs_suggested, challenge}"""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=home_payload(user))


class SettingsAPIView(TrainingBaseView):
    """GET /training/settings (created lazily) · PATCH any subset of it."""

    def get(self, request):
        settings = SettingsService.read(request.actor)
        return response_data(success=True, data=settings_payload(settings))

    def patch(self, request):
        settings = SettingsService.update(request.actor, _body(request))
        return response_data(success=True, message="Saved", data=settings_payload(settings))


# ---------------------------------------------------------------------------
# the library
# ---------------------------------------------------------------------------

class ExercisesAPIView(TrainingBaseView):
    """
    GET /training/exercises?sport_id=&category=&level=&space=&equipment=
        &measure=&q=&mine=1&fits=1&cursor= → {results, next_cursor}
    POST /training/exercises → 201 a custom exercise (the detail)
    """

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=exercises_page(user, request.query_params))

    def post(self, request):
        exercise = ExerciseService.create(request.actor, _body(request))
        user = request.actor.user
        return response_data(
            success=True, message="Exercise added",
            data=exercise_detail_payload(user, visible_exercise(user, exercise.id)),
            status_code=201,
        )


class ExerciseDetailAPIView(TrainingBaseView):
    """GET /training/exercises/<uuid> · PATCH (their own custom only)."""

    def get(self, request, exercise_id):
        user = require_player(request.actor)
        exercise = visible_exercise(user, exercise_id)
        return response_data(success=True, data=exercise_detail_payload(user, exercise))

    def patch(self, request, exercise_id):
        exercise = ExerciseService.update(request.actor, exercise_id, _body(request))
        user = request.actor.user
        return response_data(
            success=True, message="Saved",
            data=exercise_detail_payload(user, visible_exercise(user, exercise.id)),
        )


class ExerciseDeleteAPIView(TrainingBaseView):
    """POST /training/exercises/<uuid>/delete → {deleted: true} (soft)."""

    def post(self, request, exercise_id):
        ExerciseService.delete(request.actor, exercise_id)
        return response_data(success=True, message="Exercise deleted", data={"deleted": True})


class ExerciseProgressAPIView(TrainingBaseView):
    """
    GET /training/exercises/<uuid>/progress?metric=&bucket=&days=30|90|180|365|0
    → {metric, metrics, buckets, bucket, per_side, series, pb, range}
    """

    def get(self, request, exercise_id):
        user = require_player(request.actor)
        return response_data(
            success=True, data=exercise_progress(user, exercise_id, request.query_params)
        )


class ExerciseHistoryAPIView(TrainingBaseView):
    """GET /training/exercises/<uuid>/history?cursor= → {results, next_cursor, history_limit}"""

    def get(self, request, exercise_id):
        user = require_player(request.actor)
        return response_data(
            success=True,
            data=exercise_history(user, exercise_id, request.query_params.get("cursor")),
        )


class PrefillAPIView(TrainingBaseView):
    """GET /training/prefill?exercise_ids=<comma uuids, ≤ 30> → {items}"""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(
            success=True, data=prefill(user, request.query_params.get("exercise_ids"))
        )


# ---------------------------------------------------------------------------
# routines
# ---------------------------------------------------------------------------

class RoutinesAPIView(TrainingBaseView):
    """
    GET /training/routines?scope=mine|official&sport_id= → {results}
    POST /training/routines → 201 the detail
    """

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=routines_list(user, request.query_params))

    def post(self, request):
        routine = RoutineService.create(request.actor, _body(request))
        user = request.actor.user
        return response_data(
            success=True, message="Routine saved",
            data=routine_detail_payload(user, readable_routine(user, routine.id)),
            status_code=201,
        )


class RoutineDetailAPIView(TrainingBaseView):
    """GET /training/routines/<uuid> · PATCH (their own)."""

    def get(self, request, routine_id):
        user = require_player(request.actor)
        return response_data(
            success=True,
            data=routine_detail_payload(user, readable_routine(user, routine_id)),
        )

    def patch(self, request, routine_id):
        routine = RoutineService.update(request.actor, routine_id, _body(request))
        user = request.actor.user
        return response_data(
            success=True, message="Saved",
            data=routine_detail_payload(user, readable_routine(user, routine.id)),
        )


class RoutineDeleteAPIView(TrainingBaseView):
    """POST /training/routines/<uuid>/delete → {deleted: true} (hard)."""

    def post(self, request, routine_id):
        RoutineService.delete(request.actor, routine_id)
        return response_data(success=True, message="Routine deleted", data={"deleted": True})


class RoutineCopyAPIView(TrainingBaseView):
    """POST /training/routines/<uuid>/copy → 201 the new routine's detail."""

    def post(self, request, routine_id):
        routine = RoutineService.copy(request.actor, routine_id)
        user = request.actor.user
        return response_data(
            success=True, message="Routine copied",
            data=routine_detail_payload(user, readable_routine(user, routine.id)),
            status_code=201,
        )


# ---------------------------------------------------------------------------
# sessions, calendar, bests, the profile line
# ---------------------------------------------------------------------------

def _session_answer(user, session_id):
    return session_detail(session_selectors.own_session(user, session_id), user=user)


def _new_badges(user, counters=None) -> list:
    """
    Badges this save earned. Called AFTER the service's transaction: the
    evaluation takes its own lock and never breaks the save (evaluate_safely).
    Imported here: training never imports badges at module level.
    """
    from apps.badges.services.badge_service import BadgeService

    return BadgeService.evaluate_safely(user, counters=counters)


def _after_session_save(user):
    """
    ``(new_badges, challenges)`` for a session save, AFTER the service's
    transaction. Challenges first (a completed one earns its badge in the
    same request), then the badges; the two ``new_badges`` lists merged once
    per key. ``challenges`` = their joined challenges live today, after this
    save (``completed_now`` only on the save that completed one). Neither
    ever breaks the save: both run through their ``*_safely``. Imported
    here: training never imports badges at module level.
    """
    from apps.badges.selectors.challenge_selectors import session_challenges_safely
    from apps.badges.services.challenge_service import ChallengeService, merge_new_badges

    results, challenge_badges = ChallengeService.evaluate_safely(user)
    new_badges = merge_new_badges(challenge_badges, _new_badges(user))
    return new_badges, session_challenges_safely(user, results)


class SessionsAPIView(TrainingBaseView):
    """
    GET  /training/sessions?cursor= → {results, next_cursor, history_limit}
    POST /training/sessions → 201 {session, new_pbs, streak, new_badges,
         program, challenges}; the same ``client_id`` again → 200 with the
         stored session, ``new_pbs: []``, ``new_badges: []``, ``program:
         null`` and ``challenges: []`` (the first answer had them, and the
         day is already recorded).

    ``program_day_id`` (optional) names the program day this session did:
    ``program`` is the program summary when it was the player's current day
    (a finished program earns its badge in the same ``new_badges``, since
    the evaluation runs after the save), else null.
    """

    def get(self, request):
        user = require_player(request.actor)
        return response_data(
            success=True,
            data=session_selectors.sessions_page(user, request.query_params.get("cursor")),
        )

    def post(self, request):
        session, new_pbs, created, program = SessionService.create(request.actor, _body(request))
        user = session.user
        new_badges, challenges = _after_session_save(user) if created else ([], [])
        return response_data(
            success=True,
            message="Saved" if created else "Already saved",
            data={
                "session": _session_answer(user, session.id),
                "new_pbs": new_pbs,
                "streak": StreakService.payload(user),
                "new_badges": new_badges,
                "program": program,
                "challenges": challenges,
            },
            status_code=201 if created else 200,
        )


class SessionDetailAPIView(TrainingBaseView):
    """
    GET /training/sessions/<id> (locked outside the window) · PATCH →
    {session, streak, new_badges, challenges} (an edit can complete a
    challenge too).
    """

    def get(self, request, session_id):
        user = require_player(request.actor)
        session = session_selectors.own_session(user, session_id)
        return response_data(
            success=True, data=session_selectors.session_detail_payload(user, session)
        )

    def patch(self, request, session_id):
        session = SessionService.update(request.actor, session_id, _body(request))
        user = session.user
        new_badges, challenges = _after_session_save(user)
        return response_data(
            success=True,
            message="Saved",
            data={
                "session": _session_answer(user, session.id),
                "streak": StreakService.payload(user),
                "new_badges": new_badges,
                "challenges": challenges,
            },
        )


class SessionDeleteAPIView(TrainingBaseView):
    """
    POST /training/sessions/<id>/delete → {deleted: true, streak}. A delete
    never earns (and badges are never taken away): no evaluation here.
    """

    def post(self, request, session_id):
        session = SessionService.delete(request.actor, session_id)
        return response_data(
            success=True,
            message="Deleted",
            data={"deleted": True, "streak": StreakService.payload(session.user)},
        )


class SessionCardAPIView(TrainingBaseView):
    """GET /training/sessions/<id>/card → the share card's numbers (owner only)."""

    def get(self, request, session_id):
        user = require_player(request.actor)
        return response_data(success=True, data=session_selectors.card(user, session_id))


class CalendarAPIView(TrainingBaseView):
    """GET /training/calendar?month=YYYY-MM → {month, days}"""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(
            success=True, data=session_selectors.calendar(user, request.query_params.get("month"))
        )


class BestsAPIView(TrainingBaseView):
    """GET /training/bests → {exercises: [{exercise, pbs}]}"""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=session_selectors.bests(user))


class TrainingSummaryAPIView(TrainingBaseView):
    """
    GET /training/summary/<username> — any signed-in actor (a club's scout
    reads a player's line too). One 404 for every refusal.
    """

    def get(self, request, username):
        return response_data(success=True, data=session_selectors.summary(request.actor, username))


class ProgressAPIView(TrainingBaseView):
    """GET /training/progress?weeks=4|12|26|52 → {weeks, totals, range}"""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=weekly_overview(user, request.query_params))


# ---------------------------------------------------------------------------
# programs
# ---------------------------------------------------------------------------

class ProgramsAPIView(TrainingBaseView):
    """GET /training/programs?sport_id= → {results [ProgramItem]} (no cursor)."""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=programs_list(user, request.query_params))


class ProgramDetailAPIView(TrainingBaseView):
    """GET /training/programs/<uuid> → ProgramItem + {description, weeks}."""

    def get(self, request, program_id):
        user = require_player(request.actor)
        return response_data(success=True, data=program_detail_payload(user, program_id))


class ProgramStartAPIView(TrainingBaseView):
    """
    POST /training/programs/<uuid>/start {switch?: bool} → 201 {program}
    (200 when it was already active). ``plan_required`` for a Pro program
    without the Pro library; ``program_active`` 409 with ``active_program``
    while another one is active and ``switch`` isn't true.
    """

    def post(self, request, program_id):
        user = require_player(request.actor)
        body = _body(request)
        switch = body.get("switch", False)
        if not isinstance(switch, bool):
            raise invalid("switch is true or false.", "switch")
        _, created = ProgramService.start(user, program_id, switch=switch)
        return response_data(
            success=True,
            message="Program started" if created else "Already following",
            data={"program": program_detail_payload(user, program_id)},
            status_code=201 if created else 200,
        )


class ProgramSkipDayAPIView(TrainingBaseView):
    """
    POST /training/programs/<uuid>/skip-day → {program, summary, new_badges}.
    A skip that finishes the program earns "Program finisher" here (the
    evaluation runs after the skip's transaction, and never breaks it).
    """

    def post(self, request, program_id):
        user = require_player(request.actor)
        summary = ProgramService.skip_day(user, program_id)
        new_badges = _new_badges(user, ["programs_completed"]) if summary["completed"] else []
        return response_data(
            success=True,
            message="Day skipped",
            data={
                "program": followed_program_payload(user, program_id),
                "summary": summary,
                "new_badges": new_badges,
            },
        )


class ProgramLeaveAPIView(TrainingBaseView):
    """POST /training/programs/<uuid>/leave → {program} (its completions stay)."""

    def post(self, request, program_id):
        user = require_player(request.actor)
        ProgramService.leave(user, program_id)
        return response_data(
            success=True, message="Program left",
            data={"program": followed_program_payload(user, program_id)},
        )
