"""
/badges/ over HTTP. Thin: read the request, call the service or selector,
shape the answer.

Who: a PLAYER acting as themselves (training's ``require_player``: an org
actor gets 403 ``switch_to_personal``, a coach, scout or org_user 403
``players_only``). The profile read (``user/<username>``) is for any
signed-in actor. Every refusal is ``{code, message}`` in ``data`` with field
errors in ``errors[field]``.

Writes (POST / PATCH) draw from ``badges_writes``, 120/hour per user: the
challenge join and leave included.
"""

from rest_framework.exceptions import NotFound, PermissionDenied, Throttled

from apps.badges.errors import BadgesError
from apps.badges.selectors.badge_selectors import me_payload, profile_payload
from apps.badges.selectors.challenge_selectors import (
    challenge_answer,
    challenge_payload,
    challenges_payload,
)
from apps.badges.services.badge_service import BadgeService
from apps.badges.services.challenge_service import ChallengeService
from apps.badges.throttles import BadgeWriteThrottle
from apps.training.errors import TrainingError
from apps.training.services.access import require_player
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


class BadgesBaseView(BaseAPIView):
    """
    The training mapping (``TrainingBaseView.handle_exception``). A
    permission refusal is mapped only when its detail is a plain sentence:
    the terms and guardian gates carry structured details of their own.
    """

    throttle_classes = [BadgeWriteThrottle]

    def handle_exception(self, exc):
        if isinstance(exc, (BadgesError, TrainingError)):
            return error_response(exc.code, exc.message, exc.status_code, exc.field)

        if isinstance(exc, PermissionDenied) and isinstance(exc.detail, str):
            return error_response("forbidden", str(exc.detail), 403)

        if isinstance(exc, NotFound):
            return error_response("not_found", str(exc.detail), 404)

        if isinstance(exc, Throttled):
            return error_response(
                "throttled", THROTTLED_MESSAGE, 429, retry_after=int(exc.wait or 0)
            )

        return super().handle_exception(exc)


class MyBadgesAPIView(BadgesBaseView):
    """GET /badges/me → {show_on_profile, earned, total, areas, badges}. Never writes."""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=me_payload(user))


class SeenAPIView(BadgesBaseView):
    """POST /badges/seen {keys?} → {seen: n}"""

    def post(self, request):
        user = require_player(request.actor)
        seen = BadgeService.mark_seen(user, _body(request))
        return response_data(success=True, message="Seen", data={"seen": seen})


class SettingsAPIView(BadgesBaseView):
    """GET /badges/settings → {show_on_profile} · PATCH {show_on_profile} → the same."""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(
            success=True, data={"show_on_profile": BadgeService.show_on_profile(user)}
        )

    def patch(self, request):
        user = require_player(request.actor)
        value = BadgeService.update_settings(user, _body(request))
        return response_data(success=True, message="Saved", data={"show_on_profile": value})


class UserBadgesAPIView(BadgesBaseView):
    """
    GET /badges/user/<username> — any signed-in actor. Earned badges only.
    One 404 for every refusal.
    """

    def get(self, request, username):
        return response_data(success=True, data=profile_payload(request.actor, username))


# ---------------------------------------------------------------------------
# challenges
# ---------------------------------------------------------------------------

class ChallengesAPIView(BadgesBaseView):
    """GET /badges/challenges → {active, upcoming, past} (ChallengeViews)."""

    def get(self, request):
        user = require_player(request.actor)
        return response_data(success=True, data=challenges_payload(user))


class ChallengeDetailAPIView(BadgesBaseView):
    """GET /badges/challenges/<slug> → ChallengeView (or the one not_found)."""

    def get(self, request, slug):
        user = require_player(request.actor)
        return response_data(success=True, data=challenge_payload(user, slug))


class ChallengeJoinAPIView(BadgesBaseView):
    """
    POST /badges/challenges/<slug>/join → {challenge, new_badges}. Joining
    twice is the same entry; a player already past the target completes it
    at once, and its badge is in ``new_badges``.
    """

    def post(self, request, slug):
        user = require_player(request.actor)
        challenge, new_badges = ChallengeService.join(user, slug)
        return response_data(
            success=True, message="Joined",
            data={"challenge": challenge_answer(user, challenge), "new_badges": new_badges},
        )


class ChallengeLeaveAPIView(BadgesBaseView):
    """POST /badges/challenges/<slug>/leave → {challenge}. A completed one can't be left."""

    def post(self, request, slug):
        user = require_player(request.actor)
        challenge = ChallengeService.leave(user, slug)
        return response_data(
            success=True, message="Left",
            data={"challenge": challenge_answer(user, challenge)},
        )
