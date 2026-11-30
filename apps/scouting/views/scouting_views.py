"""
/scouting/ over HTTP. Thin: read the request, call the service or selector,
shape the answer.

Who: a coach or scout acting as themselves. An org actor gets 403
``switch_to_personal``; a player or org_user 403 ``not_a_scout``. Every
refusal is ``{code, message}`` in ``data`` with field errors in
``errors[field]``; a plan refusal is billing's own 403 (``plan_required`` /
``plan_limit``), mapped ABOVE everything else.

Writes (POST / PATCH) draw from ``scouting_writes``, 120/hour per user.
"""

from rest_framework.exceptions import NotFound, PermissionDenied, Throttled

from apps.billing.errors import PlanError, plan_error_response
from apps.scouting.errors import ScoutingError, player_not_found
from apps.scouting.selectors.visibility import find_visible_player
from apps.scouting.selectors.watchlist_selectors import (
    compare,
    entries_page,
    list_with_count,
    lists_with_counts,
    on_lists,
    overview,
    owner_list,
    report,
)
from apps.scouting.serializers import entry_payload, list_payload
from apps.scouting.services.access import require_pro, require_scout
from apps.scouting.services.watchlist_service import (
    WatchlistListService,
    WatchlistService,
)
from apps.scouting.throttles import ScoutingWriteThrottle
from core.views.base_views import BaseAPIView
from utils.errors import error_body
from utils.response import response_data

THROTTLED_MESSAGE = "Too many attempts. Please try again later."


def _error(code, message, status_code, field=None, **extra):
    return response_data(
        success=False,
        message=message,
        data={"code": code, **error_body(message, field or "non_field_errors"), **extra},
        status_code=status_code,
    )


def _body(request) -> dict:
    """The JSON body as a dict; anything else reads as empty and the service says why."""
    return request.data if isinstance(request.data, dict) else {}


class ScoutingBaseView(BaseAPIView):
    """
    A permission refusal is mapped only when its detail is a plain sentence:
    the terms and guardian gates carry structured details of their own, and
    those must reach the client as they always have.
    """

    throttle_classes = [ScoutingWriteThrottle]

    def handle_exception(self, exc):
        if isinstance(exc, PlanError):
            return plan_error_response(exc)

        if isinstance(exc, ScoutingError):
            return _error(exc.code, exc.message, exc.status_code, exc.field)

        if isinstance(exc, PermissionDenied) and isinstance(exc.detail, str):
            return _error("forbidden", str(exc.detail), 403)

        if isinstance(exc, NotFound):
            return _error("not_found", str(exc.detail), 404)

        if isinstance(exc, Throttled):
            return _error(
                "throttled", THROTTLED_MESSAGE, 429, retry_after=int(exc.wait or 0)
            )

        return super().handle_exception(exc)


class OverviewAPIView(ScoutingBaseView):
    """GET /scouting/overview → {lists, total_players, limit, pro, stages, tags}"""

    def get(self, request):
        owner = require_scout(request.actor)
        return response_data(success=True, data=overview(owner))


class ListCreateAPIView(ScoutingBaseView):
    """POST /scouting/lists {name} → 201 the list. Pro."""

    def post(self, request):
        watchlist = WatchlistListService.create(request.actor, _body(request))
        return response_data(
            success=True, message="List created",
            data=list_payload(watchlist, 0), status_code=201,
        )


class ListReorderAPIView(ScoutingBaseView):
    """POST /scouting/lists/reorder {ids} → {lists}. Pro."""

    def post(self, request):
        rows = WatchlistListService.reorder(request.actor, _body(request))
        return response_data(
            success=True, message="Lists reordered",
            data={"lists": lists_with_counts(request.actor.user, rows)},
        )


class ListDetailAPIView(ScoutingBaseView):
    """PATCH /scouting/lists/<uuid> {name} → the list. Pro."""

    def patch(self, request, list_id):
        watchlist = WatchlistListService.rename(request.actor, list_id, _body(request))
        return response_data(
            success=True, message="List renamed",
            data=list_with_count(request.actor.user, watchlist),
        )


class ListDeleteAPIView(ScoutingBaseView):
    """POST /scouting/lists/<uuid>/delete → {id, deleted_entries}. Pro."""

    def post(self, request, list_id):
        deleted = WatchlistListService.delete(request.actor, list_id)
        return response_data(
            success=True, message="List deleted",
            data={"id": str(list_id), "deleted_entries": deleted},
        )


class ListEntriesAPIView(ScoutingBaseView):
    """
    GET /scouting/lists/<uuid>/entries
        ?stage=&tag=&min_rating=&q=&sort=added|rating|name&cursor=
    → {results, next_cursor}. Never gated: Free reads with every filter.
    """

    def get(self, request, list_id):
        owner = require_scout(request.actor)
        watchlist = owner_list(owner, list_id)
        return response_data(
            success=True,
            data=entries_page(owner, watchlist, request.query_params),
        )


class ListReportAPIView(ScoutingBaseView):
    """
    GET /scouting/lists/<uuid>/report?sort= → {list, generated_at,
    owner_name, entries}. Pro. Every visible entry, at most 200.
    """

    def get(self, request, list_id):
        owner = require_scout(request.actor)
        require_pro(owner)
        watchlist = owner_list(owner, list_id)
        return response_data(
            success=True, data=report(owner, watchlist, request.query_params)
        )


class EntryCreateAPIView(ScoutingBaseView):
    """
    POST /scouting/entries {username, list_id?} → 201 the entry, or 200 the
    existing one when the player is already on that list.
    """

    def post(self, request):
        entry, created = WatchlistService.add(request.actor, _body(request))
        return response_data(
            success=True,
            message="Added to watchlist" if created else "Already on this list",
            data=entry_payload(entry),
            status_code=201 if created else 200,
        )


class EntryDetailAPIView(ScoutingBaseView):
    """PATCH /scouting/entries/<uuid> {note?, rating?, tags?, stage?} → the entry. Pro."""

    def patch(self, request, entry_id):
        entry = WatchlistService.edit(request.actor, entry_id, _body(request))
        return response_data(success=True, message="Saved", data=entry_payload(entry))


class EntryMoveAPIView(ScoutingBaseView):
    """POST /scouting/entries/<uuid>/move {list_id} → the entry. Pro."""

    def post(self, request, entry_id):
        entry = WatchlistService.move(request.actor, entry_id, _body(request))
        return response_data(success=True, message="Moved", data=entry_payload(entry))


class EntryRemoveAPIView(ScoutingBaseView):
    """POST /scouting/entries/<uuid>/remove → {id, removed}. Any plan."""

    def post(self, request, entry_id):
        WatchlistService.remove(request.actor, entry_id)
        return response_data(
            success=True, message="Removed",
            data={"id": str(entry_id), "removed": True},
        )


class PlayerListsAPIView(ScoutingBaseView):
    """
    GET /scouting/players/<username> → {on_lists: [{list_id, list_name,
    entry_id}]} for the Watch button. 404 for a player who isn't visible.
    """

    def get(self, request, username):
        owner = require_scout(request.actor)
        player = find_visible_player(owner, username)
        if player is None:
            raise player_not_found()
        return response_data(success=True, data={"on_lists": on_lists(owner, player)})


class CompareAPIView(ScoutingBaseView):
    """GET /scouting/compare?entry_ids=a,b[,c] → {results}. Pro."""

    def get(self, request):
        owner = require_scout(request.actor)
        require_pro(owner)
        return response_data(
            success=True,
            data=compare(owner, request.actor, request.query_params.get("entry_ids")),
        )
