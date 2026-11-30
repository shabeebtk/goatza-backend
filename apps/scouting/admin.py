"""
Scouting in the Django admin: READ-ONLY lists of both models.

Notes are private to their owner: no list shows a note, and the change page
leaves it out too — staff browsing watchlists must not be reading what a
coach wrote about a player. Rating, stage and tags stay (support needs to see
that a row exists and roughly what state it is in).
"""

from django.contrib import admin

from apps.scouting.models import Watchlist, WatchlistEntry


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Watchlist)
class WatchlistAdmin(ReadOnlyAdmin):
    list_display = ("name", "owner", "is_default", "order", "created_at")
    list_filter = ("is_default",)
    search_fields = ("owner__username", "name")
    list_select_related = ("owner",)
    ordering = ("-created_at",)


@admin.register(WatchlistEntry)
class WatchlistEntryAdmin(ReadOnlyAdmin):
    list_display = ("player", "owner", "watchlist", "stage", "rating", "added_at")
    list_filter = ("stage",)
    search_fields = ("owner__username", "player__username")
    list_select_related = ("owner", "player", "watchlist")
    ordering = ("-added_at",)
    # Never the note, here or on the change page.
    exclude = ("note",)
