"""
The one ACTIVE STREAK a player has, counted in weeks.

Training sessions and played Match diary entries feed it alike (see
``apps/streaks/sources.py``). It replaced the diary's own match-only count:
the diary now mirrors these numbers (``StreakService.recompute``).
"""

from django.conf import settings
from django.db import models

from shared.models import BaseUUIDModel


class ActivityStreak(BaseUUIDModel):
    """
    One row per user, created lazily the first time anything recomputes it.

    THE RULE. A week is an ISO week (Monday to Sunday) in the player's own
    timezone. A week counts as ACTIVE when it holds at least one played match
    (by the match date) or one training session (by its local date); a week
    counts once however much happened in it. The current streak is the run of
    consecutive active weeks that reaches this week, or last week: on a
    Tuesday, a player who has not trained or played yet this week has broken
    nothing (the grace week). The longest streak is the best run anywhere in
    the history and is recomputed, never accumulated, so a delete can bring
    it down.

    EVERY VALUE HERE IS DERIVED. ``StreakService.recompute`` is the only
    writer; no endpoint writes a field. A stored ``current_weeks`` goes stale
    when nobody writes for a fortnight, so every read goes through
    ``StreakService.effective_current``.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="activity_streak",
    )
    current_weeks = models.PositiveIntegerField(default=0)
    longest_weeks = models.PositiveIntegerField(default=0)
    total_active_weeks = models.PositiveIntegerField(default=0)
    # The MONDAY of the latest ISO week with activity; null = none yet.
    last_active_week = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "activity_streaks"

    def __str__(self):
        return f"Activity streak - {self.user_id}: {self.current_weeks}w"
