"""
Scouting: a coach's or scout's private watchlists of players.

PRIVATE TO ITS OWNER. A watchlist, and everything on an entry (rating, stage,
tags, note), is read by its owner and nobody else: the player is never told
and never sees it, and nothing here is read by any ranking, search or list
someone else sees.

Who: a PERSON acting as themselves whose role is coach or scout
(``services/access.py``). Free has one list ("My watchlist", created lazily on
the first read or write) and up to 25 players (``person.watchlist_players``);
Pro (``person.scout_tools``) adds more lists, notes / ratings / tags / stages,
moving, compare and the printable report. A downgrade deletes and hides
nothing.

THE ACCOUNT PURGE deletes a purged user's lists and entries (as owner) and
every entry where they are the player: the User row is anonymized, not
deleted, so CASCADE never fires for it.
"""

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone

from apps.accounts.models import User
from shared.models import BaseUUIDModel

LIST_NAME_MAX = 40
NOTE_MAX = 2000
TAGS_MAX = 5
TAG_MAX_LEN = 24
RATING_MIN = 1
RATING_MAX = 5


class Watchlist(BaseUUIDModel):
    """
    One named list. Exactly one per owner is the default ("My watchlist"),
    created lazily; it can be renamed but never deleted. Names are unique per
    owner, case-insensitively.
    """

    DEFAULT_NAME = "My watchlist"

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="watchlists",
        # The (owner, lower(name)) unique index leads with owner.
        db_index=False,
    )
    name = models.CharField(max_length=LIST_NAME_MAX)
    is_default = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "scouting_watchlists"
        ordering = ["order", "created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner"],
                condition=Q(is_default=True),
                name="scouting_one_default_watchlist",
            ),
            models.UniqueConstraint(
                "owner",
                Lower("name"),
                name="scouting_unique_watchlist_name",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.owner_id})"


class WatchlistEntry(BaseUUIDModel):
    """
    One player on one list. The same player may be on several of the owner's
    lists; each is its own entry, and each counts toward the limit.

    ``owner`` is denormalised from the list so the limit counts every entry of
    one owner, across every list, in one indexed COUNT under the owner's lock.
    """

    class Stage(models.TextChoices):
        WATCHING = "watching", "Watching"
        CONTACTED = "contacted", "Contacted"
        TRIAL = "trial", "Trial"
        SIGNED = "signed", "Signed"
        PASSED = "passed", "Passed"

    watchlist = models.ForeignKey(
        Watchlist,
        on_delete=models.CASCADE,
        related_name="entries",
        # The (watchlist, player) unique index leads with watchlist.
        db_index=False,
    )
    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="watchlist_entries",
        # Index(owner, -added_at) leads with owner.
        db_index=False,
    )
    player = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="watched_by",
        # Indexed once, by the named Index(player) below.
        db_index=False,
    )

    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    stage = models.CharField(
        max_length=12, choices=Stage.choices, default=Stage.WATCHING
    )
    tags = models.JSONField(default=list, blank=True)
    note = models.TextField(blank=True)

    # A default rather than auto_now_add, so a test can lay down a known order.
    added_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "scouting_watchlist_entries"
        ordering = ["-added_at", "-id"]
        verbose_name_plural = "watchlist entries"
        constraints = [
            models.UniqueConstraint(
                fields=["watchlist", "player"],
                name="scouting_unique_player_per_watchlist",
            ),
            models.CheckConstraint(
                condition=(
                    Q(rating__isnull=True)
                    | Q(rating__gte=RATING_MIN, rating__lte=RATING_MAX)
                ),
                name="scouting_entry_rating_1_to_5",
            ),
        ]
        indexes = [
            models.Index(
                fields=["owner", "-added_at"], name="scouting_entry_owner_added"
            ),
            models.Index(fields=["player"], name="scouting_entry_player"),
        ]

    def __str__(self):
        return f"Entry {self.id} ({self.watchlist_id}, {self.player_id})"
