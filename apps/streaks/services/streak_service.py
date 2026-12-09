"""
StreakService: the ONLY writer of ``ActivityStreak``, and the one place the
week arithmetic lives (it moved here from ``MatchService``, unchanged).

See ``apps/streaks/models.py`` for the rule. In short: weeks, not days; a week
counts once; the current run may start at last week (the grace week); the
longest run is recomputed from scratch, so a delete can bring it down.
"""

import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone

from apps.streaks import sources
from apps.streaks.models import ActivityStreak

# Bounds the backward walk in the streak calculation. Five years of weeks: far
# beyond any real streak, and a hard stop if a corrupt date range ever makes
# the set look continuous forever.
MAX_STREAK_WEEKS = 260

DEFAULT_WEEKLY_GOAL = 3


def _settings_values(user):
    """
    ``{"timezone", "weekly_goal"}`` from the player's TrainingSettings, or
    None when they have no row. One query; never creates the row.
    """
    from apps.training.models import TrainingSettings

    return (
        TrainingSettings.objects
        .filter(user=user)
        .values("timezone", "weekly_goal")
        .first()
    )


def _local_date(tz_name):
    if tz_name:
        try:
            return timezone.localdate(timezone=ZoneInfo(tz_name))
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.localdate()


class StreakService:

    MAX_STREAK_WEEKS = MAX_STREAK_WEEKS

    # ------------------------------------------------------------------
    # week arithmetic
    # ------------------------------------------------------------------

    @staticmethod
    def iso_week(day) -> tuple:
        """``date`` → the ``(iso_year, iso_week)`` pair the streak counts in."""
        calendar = day.isocalendar()
        return (calendar[0], calendar[1])

    @staticmethod
    def monday_of(week):
        """``(iso_year, iso_week)`` → that week's Monday, for date arithmetic."""
        return datetime.date.fromisocalendar(week[0], week[1], 1)

    @staticmethod
    def _previous(week):
        # Through the Monday, so (2025, 1) steps back to (2024, 52) — or 53.
        return StreakService.iso_week(
            StreakService.monday_of(week) - datetime.timedelta(days=7)
        )

    @staticmethod
    def current_streak(weeks, today) -> int:
        """
        How many weeks back the run reaches from ``today``.

        THE GRACE RULE: the run starts at this week if it is active, else at
        last week — on a Tuesday, a player who has not trained or played yet
        this week has not broken anything. If neither week is active, 0.
        """
        if not weeks:
            return 0

        cursor = StreakService.iso_week(today)
        if cursor not in weeks:
            cursor = StreakService._previous(cursor)
        if cursor not in weeks:
            return 0

        streak = 0
        while cursor in weeks and streak < MAX_STREAK_WEEKS:
            streak += 1
            cursor = StreakService._previous(cursor)
        return streak

    @staticmethod
    def longest_streak(weeks) -> int:
        """The longest run of consecutive active weeks anywhere in the history."""
        if not weeks:
            return 0

        mondays = sorted(StreakService.monday_of(week) for week in weeks)
        longest = run = 1
        for previous, current in zip(mondays, mondays[1:]):
            if current - previous == datetime.timedelta(days=7):
                run += 1
            else:
                run = 1
            longest = max(longest, run)
        return longest

    # ------------------------------------------------------------------
    # "today"
    # ------------------------------------------------------------------

    @staticmethod
    def today_for(user):
        """
        The player's local date.

        Their TrainingSettings.timezone when they have a row. Without one it is
        ``timezone.localdate()`` (the server's TIME_ZONE), which is exactly what
        the Match diary always used: a diary-only player sees the same "this
        week" as before, and the diary's tests, which compute today the same
        way, keep holding.
        """
        values = _settings_values(user)
        return _local_date(values["timezone"] if values else None)

    # ------------------------------------------------------------------
    # the writer
    # ------------------------------------------------------------------

    @staticmethod
    def recompute(user) -> ActivityStreak:
        """
        Recompute the streak from every source and store it. One query per
        source, one for the timezone, one get_or_create and one save, then
        the diary mirror.
        """
        weeks = set()
        for source in sources.SOURCES:
            weeks |= source(user)

        today = StreakService.today_for(user)
        current = StreakService.current_streak(weeks, today)
        longest = StreakService.longest_streak(weeks)
        last = StreakService.monday_of(max(weeks)) if weeks else None

        streak, _ = ActivityStreak.objects.get_or_create(user=user)
        streak.current_weeks = current
        streak.longest_weeks = longest
        streak.total_active_weeks = len(weeks)
        streak.last_active_week = last
        streak.save(update_fields=[
            "current_weeks", "longest_weeks", "total_active_weeks",
            "last_active_week", "updated_at",
        ])

        # THE DIARY MIRROR. The Match diary shows its own two numbers
        # (MatchDiarySettings), and they must always equal the shared streak,
        # or the diary and the training screen would disagree about the same
        # player. update() on an existing row only: the diary row is created
        # by the diary itself (lazily, on first open), never from here.
        from apps.matches.models import MatchDiarySettings

        MatchDiarySettings.objects.filter(user=user).update(
            current_streak_weeks=current,
            longest_streak_weeks=longest,
        )
        return streak

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------

    @staticmethod
    def effective_current(streak, today) -> int:
        """
        The current streak AS OF ``today``, without writing.

        A stored count goes stale when nobody writes: a player on a 5-week run
        who stops for a fortnight still has ``current_weeks = 5`` until the
        next recompute. So: 0 when there is no activity, or the latest active
        week is older than last week's Monday; else the stored count (the run
        still reaches this week or last week, the grace rule).
        """
        if streak is None or streak.last_active_week is None:
            return 0
        this_monday = today - datetime.timedelta(days=today.weekday())
        last_monday = this_monday - datetime.timedelta(days=7)
        if streak.last_active_week < last_monday:
            return 0
        return streak.current_weeks

    @staticmethod
    def at_risk(streak, today) -> bool:
        """A live streak and nothing yet this week."""
        if StreakService.effective_current(streak, today) < 1:
            return False
        this_monday = today - datetime.timedelta(days=today.weekday())
        return streak.last_active_week < this_monday

    @staticmethod
    def effective_values(user, fallback_current=0, fallback_longest=0,
                         today=None):
        """
        ``(current, longest)`` for a DISPLAY: the effective values of the
        player's ActivityStreak, or the fallbacks (the diary's stored row)
        when there is no streak row yet.
        """
        streak = ActivityStreak.objects.filter(user=user).first()
        if streak is None:
            return fallback_current, fallback_longest
        today = today or StreakService.today_for(user)
        return StreakService.effective_current(streak, today), streak.longest_weeks

    @staticmethod
    def week_summary(user, today=None, *, goal=None) -> dict:
        """
        This ISO week, day by day: ``{start, days [7 × {date, training,
        matches}], sessions, matches, goal}``.
        """
        if today is None or goal is None:
            values = _settings_values(user)
            if today is None:
                today = _local_date(values["timezone"] if values else None)
            if goal is None:
                goal = values["weekly_goal"] if values else DEFAULT_WEEKLY_GOAL

        start = today - datetime.timedelta(days=today.weekday())
        end = start + datetime.timedelta(days=6)
        counts = sources.day_counts(user, start, end)

        days = []
        for offset in range(7):
            day = start + datetime.timedelta(days=offset)
            row = counts.get(day, {"training": 0, "matches": 0})
            days.append({
                "date": day.isoformat(),
                "training": row["training"],
                "matches": row["matches"],
            })

        return {
            "start": start.isoformat(),
            "days": days,
            "sessions": sum(day["training"] for day in days),
            "matches": sum(day["matches"] for day in days),
            "goal": goal,
        }

    @staticmethod
    def payload(user, today=None) -> dict:
        """
        What /streaks/me and the training home answer. Read-only: never
        creates a row (no row reads as zeros).
        """
        values = _settings_values(user)
        if today is None:
            today = _local_date(values["timezone"] if values else None)
        goal = values["weekly_goal"] if values else DEFAULT_WEEKLY_GOAL

        streak = ActivityStreak.objects.filter(user=user).first()
        last = streak.last_active_week if streak else None

        return {
            "current_weeks": StreakService.effective_current(streak, today),
            "longest_weeks": streak.longest_weeks if streak else 0,
            "total_active_weeks": streak.total_active_weeks if streak else 0,
            "last_active_week": last.isoformat() if last else None,
            "at_risk": StreakService.at_risk(streak, today) if streak else False,
            "week": StreakService.week_summary(user, today, goal=goal),
        }
