"""/admin-mcp/*: the media inbox (JWT, the person as themselves) and the
export download (a signed link, no login). Mounted in core/urls.py."""

from django.urls import path

from apps.admin_mcp.views import export, inbox

urlpatterns = [
    path("inbox", inbox.InboxListCreateView.as_view()),
    path("inbox/<uuid:item_id>", inbox.InboxItemView.as_view()),
    path("export/<str:token>", export.export_csv),
]
