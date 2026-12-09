"""
ActivityStreak is derived: read-only here, with one action that recomputes it
from the sources (the same call every write makes).
"""

from django.contrib import admin, messages

from apps.streaks.models import ActivityStreak
from apps.streaks.services.streak_service import StreakService


@admin.register(ActivityStreak)
class ActivityStreakAdmin(admin.ModelAdmin):
    list_display = (
        "user", "current_weeks", "longest_weeks", "total_active_weeks",
        "last_active_week", "updated_at",
    )
    search_fields = ("user__username",)
    readonly_fields = (
        "user", "current_weeks", "longest_weeks", "total_active_weeks",
        "last_active_week", "updated_at",
    )
    actions = ("recompute_streak",)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Recompute streak")
    def recompute_streak(self, request, queryset):
        count = 0
        for streak in queryset.select_related("user"):
            StreakService.recompute(streak.user)
            count += 1
        self.message_user(
            request, f"Recomputed {count} streak(s).", messages.SUCCESS
        )
