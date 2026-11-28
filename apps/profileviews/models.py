"""
Who viewed a person's profile.

ONE ROW PER VIEWER PER PROFILE PER DAY (Asia/Kolkata calendar). The first
view of the day stands; later ones that day change nothing. A row is a
SNAPSHOT of who looked as they were at that moment: their kind, their place,
whether they were browsing privately, whether they were a minor. What a row
looks like to the profile's owner (named or anonymised, shown or dropped) is
decided when it is READ, by ``selectors/profile_view_selectors.py``, against
who the viewer is NOW.

Only signed-in views are recorded: the app calls POST /profile-views/record
when a signed-in actor opens a profile. Link previews, crawlers and the
logged-out public profile never reach it.

Rows are kept ``PROFILE_VIEWS_RETENTION_DAYS`` (90) and purged nightly
(``profileviews.purge_old_views``).
"""

from django.db import models
from django.db.models import Q

from apps.accounts.models import User
from apps.organization.models import Organization
from shared.models import BaseUUIDModel


class ViewerKind(models.TextChoices):
    """An organization's type, or a person's role (``org_user`` → other)."""

    CLUB = "club", "Club"
    TEAM = "team", "Team"
    ACADEMY = "academy", "Academy"
    PLAYER = "player", "Player"
    COACH = "coach", "Coach"
    SCOUT = "scout", "Scout"
    OTHER = "other", "Other"


# The three organization kinds, counted together as "clubs".
CLUB_KINDS = (ViewerKind.CLUB, ViewerKind.TEAM, ViewerKind.ACADEMY)


class ProfileView(BaseUUIDModel):
    profile = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="profile_views_received",
        help_text="The person whose profile was viewed.",
    )
    viewer_user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="profile_views_made",
        help_text=(
            "The person who looked, also when they were acting as an "
            "organization."
        ),
    )
    viewer_org = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="profile_views_made",
        help_text="The organization they were acting as. Empty for a person.",
    )
    viewer_key = models.CharField(
        max_length=48,
        help_text='"u:<user id>" for a person, "o:<org id>" for an organization.',
    )
    day = models.DateField(
        help_text="The calendar day of the view, in Asia/Kolkata.",
    )
    is_private = models.BooleanField(
        default=False,
        help_text="The viewer was browsing privately at that moment.",
    )
    viewer_kind = models.CharField(
        max_length=10,
        choices=ViewerKind.choices,
        help_text="Snapshot: the organization's type, or the person's role.",
    )
    place = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Snapshot: the viewer's state, else city, else country. An "
            "organization's primary location."
        ),
    )
    viewer_is_minor = models.BooleanField(
        default=False,
        help_text="Snapshot: the viewing person was under 18. Never for an org.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When the day's first view happened."
    )

    class Meta:
        db_table = "profile_views"
        ordering = ["-created_at"]
        constraints = [
            # The day rule. bulk_create(ignore_conflicts=True) leans on it:
            # the day's first view stands and later ones are dropped here.
            models.UniqueConstraint(
                fields=["profile", "viewer_key", "day"],
                name="profile_view_once_a_day",
            ),
            # The key says which kind of viewer the row is about.
            models.CheckConstraint(
                condition=(
                    Q(viewer_org__isnull=False, viewer_key__startswith="o:")
                    | Q(viewer_org__isnull=True, viewer_key__startswith="u:")
                ),
                name="profile_view_key_matches_viewer",
            ),
        ]
        indexes = [
            models.Index(
                fields=["profile", "-created_at"],
                name="profile_view_profile_recent",
            ),
            # The nightly purge selects on it.
            models.Index(fields=["created_at"], name="profile_view_created"),
        ]

    def __str__(self):
        return f"{self.viewer_key} → {self.profile_id} on {self.day}"


class ProfileViewSettings(BaseUUIDModel):
    """A person's own switch. No row = the defaults."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="profile_view_settings",
    )
    private_browsing = models.BooleanField(
        default=False,
        help_text=(
            "Profiles this person views as themselves are recorded without "
            "their name. Never applies to an organization they act as."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "profile_view_settings"
        verbose_name_plural = "Profile view settings"

    def __str__(self):
        return f"{self.user_id} private={self.private_browsing}"
