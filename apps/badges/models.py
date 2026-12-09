"""
Badges: admin data over a registry of counters (``apps/badges/counters.py``).

  * A BADGE is a counter key from code, an optional param, and 1–3 TIERS
    (bronze < silver < gold) with strictly rising thresholds.
  * A player EARNS a tier when the counter's value for them reaches its
    threshold. A tier once earned is kept for good: ``UserBadge`` rows are
    never lowered or deleted (``BadgeService`` is their only writer).
  * ``BadgeSettings`` holds the player's profile switch, created lazily: no
    row reads as shown.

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
        max_length=40, unique=True,
        help_text="Stable id the app uses. Can't be changed once saved.",
    )
    name = models.CharField(max_length=40)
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

    def clean(self):
        name = (self.name or "").strip()
        if len(name) < 2 or len(name) > 40:
            raise ValidationError("The name must be 2–40 characters.")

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
