"""
Profile views in the admin: the rows are READ-ONLY (written by POST
/profile-views/record alone, purged after 90 days); a person's private
browsing switch can be edited.
"""

from django.contrib import admin

from .models import ProfileView, ProfileViewSettings


@admin.register(ProfileView)
class ProfileViewAdmin(admin.ModelAdmin):
    list_display = (
        "profile", "viewer_key", "day", "viewer_kind", "is_private",
        "created_at",
    )
    list_filter = ("viewer_kind", "is_private", "viewer_is_minor", "day")
    search_fields = ("viewer_key", "profile__username")
    raw_id_fields = ("profile", "viewer_user", "viewer_org")
    date_hierarchy = "day"
    ordering = ("-created_at",)
    list_select_related = ("profile",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ProfileViewSettings)
class ProfileViewSettingsAdmin(admin.ModelAdmin):
    list_display = ("user", "private_browsing", "updated_at")
    list_filter = ("private_browsing",)
    search_fields = ("user__username", "user__email")
    raw_id_fields = ("user",)
    readonly_fields = ("updated_at",)
