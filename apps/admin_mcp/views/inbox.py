"""
/admin-mcp/inbox — the media inbox's endpoints, for the frontend's
/admin/inbox page. JWT, the person acting as themselves.

Everyone who is not allowed (signed out, not staff, staff without
``admin_mcp.use_admin_mcp``, acting as an org, or the connector switched off)
gets the same plain 404: the inbox's existence is not advertised.
"""

from django.http import Http404
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated, PermissionDenied

from apps.admin_mcp import conf
from apps.admin_mcp.permissions import can_use_admin_mcp
from apps.admin_mcp.services import inbox_service
from apps.admin_mcp.services.inbox_service import InboxError
from core.views.base_views import BaseAPIView
from utils.response import response_data


class AdminInboxBaseView(BaseAPIView):
    """BaseAPIView (both gates kept), with every refusal turned into 404."""

    def initial(self, request, *args, **kwargs):
        if not conf.enabled():
            raise Http404()
        try:
            super().initial(request, *args, **kwargs)
        except (NotAuthenticated, AuthenticationFailed, PermissionDenied):
            raise Http404() from None
        actor = getattr(request, "actor", None)
        if not can_use_admin_mcp(request.user) or actor is None or not actor.is_user:
            raise Http404()


def _refusal(error: InboxError):
    return response_data(
        success=False,
        message=error.message,
        data={"code": "invalid", "errors": {error.field: [error.message]}},
        status_code=400,
    )


class InboxListCreateView(AdminInboxBaseView):
    def get(self, request):
        status = request.query_params.get("status") or "unused"
        try:
            items = inbox_service.list_items(status)
        except InboxError as e:
            return _refusal(e)
        return response_data(message="Inbox", data={"items": [inbox_service.item_view(i) for i in items]})

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        try:
            items, created = inbox_service.register(request.user, request.actor, body.get("items"))
        except InboxError as e:
            return _refusal(e)
        return response_data(
            message="Added to the inbox",
            data={"items": [inbox_service.item_view(i) for i in items]},
            status_code=201 if created else 200,
        )


class InboxItemView(AdminInboxBaseView):
    def _item(self, item_id):
        item = inbox_service.get_item(item_id)
        if item is None:
            raise Http404()
        return item

    def patch(self, request, item_id):
        item = self._item(item_id)
        body = request.data if isinstance(request.data, dict) else {}
        if "note" not in body:
            return _refusal(InboxError("note is required.", "note"))
        try:
            inbox_service.update_note(item, body.get("note"))
        except InboxError as e:
            return _refusal(e)
        return response_data(message="Saved", data={"item": inbox_service.item_view(item)})

    def delete(self, request, item_id):
        item = self._item(item_id)
        try:
            inbox_service.delete_item(item)
        except InboxError as e:
            return _refusal(e)
        return response_data(message="Deleted", data={"id": str(item_id)})
