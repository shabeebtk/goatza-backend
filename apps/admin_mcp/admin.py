"""
Django admin for the connector.

- OAuth clients, codes and tokens: read-only, never a hash on screen. Tokens
  have a "Revoke" action (the pair stops working at once).
- Runs (the audit log): read-only, no add, edit or delete.
- Block rules: editable. The list starts empty.
- Inbox items: read-only (staff manage them at /admin/inbox; the media
  helpers use them); deleting one here deletes the row only, so use the page.
- Saved reports: editable; the SQL must pass run_query's rules (the model's
  clean() checks it).
"""

from django.contrib import admin, messages
from django.utils import timezone

from apps.admin_mcp.models import (
    BlockRule,
    InboxItem,
    OAuthAuthCode,
    OAuthClient,
    OAuthToken,
    Run,
    SavedReport,
)


class _ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OAuthClient)
class OAuthClientAdmin(_ReadOnly):
    list_display = ("client_name", "client_id", "created_at", "last_used_at")
    search_fields = ("client_name", "client_id")
    fields = ("client_name", "client_id", "redirect_uris", "created_at", "last_used_at")
    readonly_fields = fields


@admin.register(OAuthAuthCode)
class OAuthAuthCodeAdmin(_ReadOnly):
    list_display = ("user", "client", "created_at", "expires_at", "used_at")
    list_select_related = ("user", "client")
    fields = ("user", "client", "redirect_uri", "scope", "resource", "created_at", "expires_at", "used_at")
    readonly_fields = fields


@admin.register(OAuthToken)
class OAuthTokenAdmin(admin.ModelAdmin):
    list_display = (
        "user", "client", "created_at", "last_used_at",
        "access_expires_at", "refresh_expires_at", "revoked_at",
    )
    list_filter = (("revoked_at", admin.EmptyFieldListFilter),)
    list_select_related = ("user", "client")
    search_fields = ("user__username", "user__email", "client__client_name")
    fields = (
        "user", "client", "scope", "created_at", "last_used_at",
        "access_expires_at", "refresh_expires_at", "revoked_at",
    )
    readonly_fields = fields
    actions = ("revoke",)

    def has_add_permission(self, request):
        return False

    @admin.action(description="Revoke (signs the connector out)", permissions=["change"])
    def revoke(self, request, queryset):
        count = queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
        self.message_user(request, f"Revoked {count} token(s).", messages.SUCCESS)


@admin.register(BlockRule)
class BlockRuleAdmin(admin.ModelAdmin):
    list_display = ("target", "mode", "note", "created_at")
    list_filter = ("mode",)
    search_fields = ("target", "note")
    fields = ("target", "mode", "note")


@admin.register(Run)
class RunAdmin(_ReadOnly):
    list_display = ("created_at", "tool", "mode", "status", "user", "client_name", "env_label", "duration_ms")
    list_filter = ("tool", "status", "mode", ("user", admin.RelatedOnlyFieldListFilter))
    list_select_related = ("user",)
    search_fields = ("args", "code")
    date_hierarchy = "created_at"
    fields = (
        "created_at", "tool", "mode", "status", "user", "client_name", "env_label",
        "duration_ms", "args", "code", "effects", "output",
    )
    readonly_fields = fields

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InboxItem)
class InboxItemAdmin(_ReadOnly):
    list_display = ("short_id", "kind", "original_name", "note", "uploaded_by", "created_at", "used_at", "used_for_type")
    list_filter = ("kind", "used_for_type")
    search_fields = ("original_name", "note", "key", "used_for_label")
    readonly_fields = (
        "kind", "key", "url", "thumbnail_key", "thumbnail_url", "content_type", "size_bytes",
        "width", "height", "duration", "original_name", "note", "uploaded_by", "created_at",
        "used_at", "used_for_type", "used_for_id", "used_for_label",
    )
    fields = readonly_fields


@admin.register(SavedReport)
class SavedReportAdmin(admin.ModelAdmin):
    list_display = ("name", "title", "created_by", "updated_at")
    search_fields = ("name", "title", "description", "sql")
    fields = ("name", "title", "description", "sql", "created_by", "created_at", "updated_at")
    readonly_fields = ("created_by", "created_at", "updated_at")

    def save_model(self, request, obj, form, change):
        if not change and obj.created_by_id is None:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
