"""/oauth/* for the admin connector. No trailing slashes. The discovery
documents under /.well-known/ are routed in core/urls.py (they must sit at the
site root)."""

from django.urls import path

from apps.admin_mcp.views import oauth

urlpatterns = [
    path("register", oauth.register),
    path("authorize", oauth.authorize),
    path("token", oauth.token),
    path("revoke", oauth.revoke),
]
