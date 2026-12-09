"""
Badges: admin data over a registry of counters (``apps/badges/counters.py``).

  * A BADGE is a counter key from code, an optional param, and 1–3 TIERS
    (bronze < silver < gold) with strictly rising thresholds.
  * A player EARNS a tier when the counter's value for them reaches its
    threshold. A tier once earned is kept for good: ``UserBadge`` rows are
    never lowered or deleted (``BadgeService`` is their only writer).
  * ``BadgeSettings`` holds the player's profile switch, created lazily: no
    row reads as shown.
  * A CHALLENGE is Goatza's goal with dates: a windowable counter, a target
    and a window of the player's local dates. Players join (``ChallengeEntry``);
    everyone who reaches the target inside the window completes it and earns
    its badge (made from the challenge by ``ChallengeService.sync_badge``).
    Nobody is ranked. A completed entry is kept for good.

Every model's ``save()`` runs ``full_clean()`` (``CleanOnSave``), so a shell
edit is held to the admin form's rules. ``clean()`` raises plain sentences
(the training/billing reasoning: several fields are read-only in the admin,
and Django answers 500 to an error on a field the form does not have).
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.badges import counters
from apps.sports.models import Sport
from shared.models import BaseUUIDModel

BRONZE = "bronze"
SILVER = "silver"
GOLD = "gold"
TIERS = (BRONZE, SILVER, GOLD)
TIER_RANK = {tier: rank for rank, tier in enumerate(TIERS)}
TIER_CHOICES = [(BRONZE, "Bronze"), (SILVER, "Silver"), (GOLD, "Gold")]

THRESHOLD_MAX = 10_000_000

NAME_MAX = 40             # a badge made in the admin
CHALLENGE_NAME_MAX = 60   # a challenge, and the badge made from it
CHALLENGE_TARGET_MAX = 1_000_000
CHALLENGE_MAX_DAYS = 92
CHALLENGE_BADGE_PREFIX = "challenge_"


class CleanOnSave(models.Model):
    """``save()`` runs ``full_clean()``; ``CLEAN_UNIQUE = False`` leaves a race to the database."""

    CLEAN_UNIQUE = True

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean(
            validate_unique=self.CLEAN_UNIQUE,
            validate_constraints=self.CLEAN_UNIQUE,
        )
        super().save(*args, **kwargs)


class Badge(CleanOnSave, BaseUUIDModel):
    """
    One badge. ``area`` is its counter's (never stored). ``sports`` empty =
    every sport, the training "covers" rule (``apps/training/sports.py``).

    A new or changed badge is earned by existing players at their next
    evaluation (a session, a match, the nightly catch-up, or the admin's
    "Evaluate everyone now").
    """

    key = models.SlugField(
        max_length=70, unique=True,
        help_text="Stable id the app uses. Can't be changed once saved.",
    )
    # 40 for a badge made in the admin (clean()); 60 for a challenge's badge,
    # which carries the challenge's name.
    name = models.CharField(max_length=CHALLENGE_NAME_MAX)
    description = models.CharField(
        max_length=140, help_text="What it counts, e.g. “Sessions logged”."
    )
    icon = models.CharField(max_length=60, help_text="An Iconify name, e.g. mdi:trophy")
    unit = models.CharField(max_length=30, help_text="Plural, e.g. “sessions”.")
    unit_singular = models.CharField(max_length=30, help_text="Singular, e.g. “session”.")
    counter = models.CharField(max_length=40, help_text="What is counted (from code).")
    param = models.CharField(
        max_length=60, blank=True,
        help_text="Only for a counter that needs one (a training category key).",
    )
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="badges",
        help_text="Empty = every sport.",
    )
    order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "badges"
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    @property
    def area(self) -> str:
        counter = counters.COUNTERS.get(self.counter)
        return counter.area if counter is not None else ""

    @property
    def is_challenge_badge(self) -> bool:
        """Made from a challenge (``ChallengeService.sync_badge``), never by hand."""
        return self.counter == counters.CHALLENGE_COMPLETED

    def clean(self):
        name = (self.name or "").strip()
        limit = CHALLENGE_NAME_MAX if self.is_challenge_badge else NAME_MAX
        if len(name) < 2 or len(name) > limit:
            raise ValidationError(f"The name must be 2–{limit} characters.")

        if not self._state.adding and self.pk:
            stored = Badge.objects.filter(pk=self.pk).values_list("key", flat=True).first()
            if stored is not None and stored != self.key:
                raise ValidationError("A badge's key can't be changed.")

        counter = counters.COUNTERS.get(self.counter)
        if counter is None:
            raise ValidationError("Choose a counter from the list.")
        param = (self.param or "").strip()
        if counter.needs_param and not param:
            raise ValidationError(f"The counter “{self.counter}” needs a param.")
        if not counter.needs_param and param:
            raise ValidationError(f"The counter “{self.counter}” takes no param.")
        if param and counter.check_param is not None:
            problem = counter.check_param(param)
            if problem:
                raise ValidationError(problem)


class BadgeTier(CleanOnSave, BaseUUIDModel):
    """
    One tier of a badge. Thresholds strictly rise bronze < silver < gold over
    the tiers present: checked here against the stored siblings, and by the
    admin inline's formset over the whole new set (which turns the sibling
    check off on its rows: a set raised in one save would trip it row by row).
    A badge needs at least one tier (the admin formset, the seed).
    """

    badge = models.ForeignKey(Badge, on_delete=models.CASCADE, related_name="tiers")
    tier = models.CharField(max_length=10, choices=TIER_CHOICES)
    threshold = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(THRESHOLD_MAX)]
    )

    class Meta:
        db_table = "badge_tiers"
        constraints = [
            models.UniqueConstraint(fields=["badge", "tier"], name="badge_tier_unique"),
        ]

    def __str__(self):
        return f"{self.badge_id} · {self.tier} {self.threshold}"

    @property
    def rank(self) -> int:
        return TIER_RANK.get(self.tier, -1)

    def clean(self):
        if self.tier not in TIER_RANK or not self.badge_id or self.threshold is None:
            return
        if getattr(self, "_skip_sibling_check", False):
            return
        siblings = BadgeTier.objects.filter(badge_id=self.badge_id).exclude(pk=self.pk)
        problem = rising_problem(
            [(row.tier, row.threshold) for row in siblings if row.tier != self.tier]
            + [(self.tier, self.threshold)]
        )
        if problem:
            raise ValidationError(problem)


def rising_problem(pairs):
    """
    ``[(tier, threshold)]`` → None, or the sentence: a tier listed twice, or a
    threshold that doesn't strictly rise bronze < silver < gold.
    """
    seen = set()
    for tier, _ in pairs:
        if tier in seen:
            return f"{tier.capitalize()} is listed twice."
        seen.add(tier)
    ordered = sorted(pairs, key=lambda pair: TIER_RANK.get(pair[0], 99))
    for (low_tier, low), (high_tier, high) in zip(ordered, ordered[1:]):
        if high <= low:
            return (
                f"Thresholds must rise: {high_tier.capitalize()} ({high}) must be "
                f"more than {low_tier.capitalize()} ({low})."
            )
    return None


class UserBadge(CleanOnSave, BaseUUIDModel):
    """
    What a player has earned of one badge. Written ONLY by ``BadgeService``,
    under the player's lock (so the unique check is the database's).

    ``tier`` is the highest earned; ``tiers_earned`` ``{tier: ISO datetime}``
    when each was reached; ``earned_at`` the first tier, ``upgraded_at`` the
    latest. ``seen_at`` null = not celebrated yet (set back to null on every
    new tier). NEVER lowered, never deleted (but by the account purge).
    """

    CLEAN_UNIQUE = False

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="badges"
    )
    badge = models.ForeignKey(Badge, on_delete=models.CASCADE, related_name="earned")
    tier = models.CharField(max_length=10, choices=TIER_CHOICES)
    tiers_earned = models.JSONField(default=dict, blank=True)
    earned_at = models.DateTimeField()
    upgraded_at = models.DateTimeField()
    seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "user_badges"
        constraints = [
            models.UniqueConstraint(fields=["user", "badge"], name="user_badge_unique"),
        ]
        indexes = [
            models.Index(fields=["user", "seen_at"], name="user_badge_seen_idx"),
        ]

    def __str__(self):
        return f"{self.user_id} · {self.badge_id} · {self.tier}"

    def clean(self):
        if not isinstance(self.tiers_earned, dict) or any(
            key not in TIER_RANK for key in self.tiers_earned
        ):
            raise ValidationError("tiers_earned maps a tier to when it was reached.")


class BadgeSettings(CleanOnSave, BaseUUIDModel):
    """The player's badge switches, created lazily: no row reads as shown."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="badge_settings"
    )
    show_on_profile = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "badge_settings"
        verbose_name_plural = "badge settings"

    def __str__(self):
        return f"Badge settings - {self.user_id}"


class Challenge(CleanOnSave, BaseUUIDModel):
    """
    A Goatza goal with dates: ``counter`` ≥ ``target`` between ``starts_on``
    and ``ends_on``, the player's LOCAL dates (the session's ``local_date``),
    both ends inclusive. Players join; everyone who reaches the target inside
    the window completes it and earns ``badge``. Nobody is ranked anywhere.

    ``counter`` must be windowable (``counters.COUNTERS``); ``param`` follows
    the badge rules. ``sports`` empty = every sport (the training "covers"
    rule). ``badge`` is the reward, made and kept in step by
    ``ChallengeService.sync_badge`` (the admin's save, the seed): never by
    hand. ``slug`` can't change once saved (the badge's key is built from it).
    """

    slug = models.SlugField(
        max_length=60, unique=True,
        help_text="Stable id in links, e.g. january-kickoff. Can't be changed once saved.",
    )
    name = models.CharField(max_length=CHALLENGE_NAME_MAX)
    description = models.CharField(max_length=500, blank=True)
    icon = models.CharField(max_length=60, help_text="An Iconify name, e.g. mdi:rocket-launch-outline")
    counter = models.CharField(max_length=40, help_text="What is counted inside the dates (from code).")
    param = models.CharField(
        max_length=60, blank=True,
        help_text="Only for a counter that needs one (a training category key).",
    )
    target = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(CHALLENGE_TARGET_MAX)]
    )
    unit = models.CharField(max_length=30, help_text="Plural, e.g. “sessions”.")
    unit_singular = models.CharField(max_length=30, help_text="Singular, e.g. “session”.")
    starts_on = models.DateField(help_text="The first day, in the player's own time zone.")
    ends_on = models.DateField(help_text="The last day (included). At most 92 days in all.")
    sports = models.ManyToManyField(
        Sport, blank=True, related_name="challenges",
        help_text="Empty = every sport.",
    )
    is_published = models.BooleanField(default=False)
    order = models.IntegerField(default=0)
    badge = models.OneToOneField(
        Badge, null=True, blank=True, on_delete=models.PROTECT, related_name="challenge",
        help_text="The reward. Made for you when the challenge is saved.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "challenges"
        ordering = ["order", "starts_on"]

    def __str__(self):
        return self.name

    @property
    def badge_key(self) -> str:
        return f"{CHALLENGE_BADGE_PREFIX}{self.slug}"

    def clean(self):
        name = (self.name or "").strip()
        if len(name) < 2 or len(name) > CHALLENGE_NAME_MAX:
            raise ValidationError(f"The name must be 2–{CHALLENGE_NAME_MAX} characters.")

        if not self._state.adding and self.pk:
            stored = Challenge.objects.filter(pk=self.pk).values_list("slug", flat=True).first()
            if stored is not None and stored != self.slug:
                raise ValidationError("A challenge's slug can't be changed.")

        counter = counters.COUNTERS.get(self.counter)
        if counter is None:
            raise ValidationError("Choose a counter from the list.")
        if not counter.windowable:
            raise ValidationError(
                f"The counter “{self.counter}” can't be counted between dates. "
                "Choose one from the list."
            )
        param = (self.param or "").strip()
        if counter.needs_param and not param:
            raise ValidationError(f"The counter “{self.counter}” needs a param.")
        if not counter.needs_param and param:
            raise ValidationError(f"The counter “{self.counter}” takes no param.")
        if param and counter.check_param is not None:
            problem = counter.check_param(param)
            if problem:
                raise ValidationError(problem)

        if self.starts_on and self.ends_on:
            if self.ends_on < self.starts_on:
                raise ValidationError("The end date can't be before the start date.")
            if (self.ends_on - self.starts_on).days + 1 > CHALLENGE_MAX_DAYS:
                raise ValidationError(f"A challenge runs at most {CHALLENGE_MAX_DAYS} days.")


class ChallengeEntry(CleanOnSave, BaseUUIDModel):
    """
    A player in a challenge. Written ONLY by ``ChallengeService`` (join,
    leave, evaluate), under the player's lock (so the unique check is the
    database's). ``completed_at`` is set once, when the value first reaches
    the target, with ``value_at_completion``; it is never cleared (deleted
    sessions change nothing), and a completed entry can't be left.
    """

    CLEAN_UNIQUE = False

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="challenge_entries"
    )
    challenge = models.ForeignKey(Challenge, on_delete=models.CASCADE, related_name="entries")
    joined_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    value_at_completion = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        db_table = "challenge_entries"
        verbose_name_plural = "challenge entries"
        constraints = [
            models.UniqueConstraint(fields=["user", "challenge"], name="challenge_entry_unique"),
        ]
        indexes = [
            models.Index(fields=["user", "completed_at"], name="challenge_entry_done_idx"),
        ]

    def __str__(self):
        return f"{self.user_id} · {self.challenge_id}"
