"""
/profile-views/ — who viewed your profile, and private browsing.

Every endpoint is the PERSON's own, so an organization actor gets 403
``switch_to_personal``, except ``record``: any signed-in actor (a person, or
a club looking at a player) records that they opened a profile.

``locked`` is ``not is_enabled(person.profile_viewers)``. Locked never 403s:
the numbers still come back (Free sees how many and what kind), ``results``
is empty and the client shows its own teaser.
"""

from rest_framework.exceptions import PermissionDenied, Throttled
from rest_framework.throttling import ScopedRateThrottle

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.profileviews.errors import (
    INVALID_PRIVATE_BROWSING_MESSAGE,
    ProfileViewError,
    switch_to_personal,
)
from apps.profileviews.selectors.profile_view_selectors import (
    counts,
    parse_days,
    summary,
    viewers,
)
from apps.profileviews.services.record_service import record_view
from apps.profileviews.services.settings_service import (
    get_settings,
    set_private_browsing,
)
from core.views.base_views import BaseAPIView
from utils.errors import error_body
from utils.response import response_data

THROTTLED_MESSAGE = "Too many attempts. Please try again later."


def _error(code, message, status_code, field=None):
    return response_data(
        success=False,
        message=message,
        data={"code": code, **error_body(message, field or "non_field_errors")},
        status_code=status_code,
    )


class ProfileViewBaseView(BaseAPIView):
    """Refusals in the standard envelope with ``data.code``. A permission
    refusal is mapped only when its detail is a plain sentence: the terms and
    guardian gates carry structured details of their own."""

    def handle_exception(self, exc):
        if isinstance(exc, ProfileViewError):
            return _error(exc.code, exc.message, exc.status_code, exc.field)

        if isinstance(exc, PermissionDenied) and isinstance(exc.detail, str):
            return _error("forbidden", str(exc.detail), 403)

        if isinstance(exc, Throttled):
            return response_data(
                success=False,
                message=THROTTLED_MESSAGE,
                data={
                    "code": "throttled",
                    **error_body(THROTTLED_MESSAGE),
                    "retry_after": int(exc.wait or 0),
                },
                status_code=429,
            )

        return super().handle_exception(exc)


def _person(actor):
    """The person acting as themselves, or 403 ``switch_to_personal``."""
    if actor is None or not actor.is_user or actor.user is None:
        raise switch_to_personal()
    return actor.user


def _locked(user) -> bool:
    return not entitlements.is_enabled(
        entitlements.account_for_user(user), FeatureKey.PERSON_PROFILE_VIEWERS
    )


class RecordProfileViewAPIView(ProfileViewBaseView):
    """
    POST /profile-views/record {username} → 200 {recorded}

    Any signed-in actor, persons and organizations. Always 200: it never says
    why a view was not recorded. 300/hour per user (``profile_view_record``).
    """

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "profile_view_record"

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        recorded = record_view(request.actor, data.get("username"))
        return response_data(success=True, data={"recorded": recorded})


class ProfileViewSummaryAPIView(ProfileViewBaseView):
    """GET /profile-views/summary → {last_7_days, last_90_days,
    clubs_90_days, locked}, for the entry on the person's own profile."""

    def get(self, request):
        user = _person(request.actor)
        return response_data(
            success=True, data={**counts(user), "locked": _locked(user)}
        )


class ProfileViewListAPIView(ProfileViewBaseView):
    """
    GET /profile-views/?days=7|30|90&cursor=

    The first page (no cursor): {days, total, unique_viewers, by_kind,
    top_places, trend, locked, results, next_cursor}. Later pages:
    {results, next_cursor}. Locked: results [] and next_cursor null.
    """

    def get(self, request):
        user = _person(request.actor)
        days = parse_days(request.query_params.get("days"))
        cursor = (request.query_params.get("cursor") or "").strip()
        locked = _locked(user)

        page = (
            {"results": [], "next_cursor": None}
            if locked
            else viewers(user, days, cursor=cursor)
        )
        if cursor:
            return response_data(success=True, data=page)

        return response_data(
            success=True,
            data={"days": days, **summary(user, days), "locked": locked, **page},
        )


class ProfileViewSettingsAPIView(ProfileViewBaseView):
    """GET / PATCH /profile-views/settings {private_browsing}.

    The "Browse privately" option was removed on 16 Dec 2026: new views are
    always named (record_service), GET answers false, and PATCH is kept only
    so an old client build doesn't see an error. Nothing reads what it stores.
    """

    def get(self, request):
        user = _person(request.actor)
        return response_data(success=True, data=get_settings(user))

    def patch(self, request):
        # Unused since 16 Dec 2026 (the option was removed; see the class
        # docstring). It still validates and stores, and changes nothing.
        user = _person(request.actor)
        data = request.data if hasattr(request.data, "get") else {}
        value = data.get("private_browsing")
        if not isinstance(value, bool):
            raise ProfileViewError(
                "invalid",
                INVALID_PRIVATE_BROWSING_MESSAGE,
                field="private_browsing",
            )
        return response_data(
            success=True, data=set_private_browsing(user, value)
        )
