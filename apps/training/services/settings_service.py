"""
A player's training settings: one row, created lazily on the first GET.

PATCH takes any subset of the payload's keys (plus ``onboarded: true``),
each validated against the catalogs; an unknown key or value is ``invalid``
on that field. Changing the reminders or the timezone recomputes
``next_reminder_at``; changing the timezone also recomputes the streak,
because "this week" moved.
"""

import datetime
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.streaks.services.streak_service import StreakService
from apps.training import catalog
from apps.training.errors import invalid
from apps.training.models import (
    TrainingEquipment,
    TrainingGoal,
    TrainingSettings,
    timezone_loads,
)
from apps.training.services.access import require_player
from apps.training.services.cleaning import (
    body_of,
    clean_bool,
    clean_int,
    clean_keys,
)

BOOLEANS = (
    "sound", "vibration", "voice_countdown", "reminders_enabled",
    "streak_nudge", "show_on_profile",
)
KEYS = {
    "goals", "spaces", "equipment", "weekly_goal", "session_minutes",
    "season_phase", "units_weight", "units_distance", "rest_default_seconds",
    "reminder_days", "reminder_time", "timezone", "onboarded", *BOOLEANS,
}
REMINDER_KEYS = {"reminders_enabled", "reminder_days", "reminder_time", "timezone"}


def next_reminder_at(settings, now):
    """
    The next local day + time in ``reminder_days`` STRICTLY after ``now``, as
    UTC; None when reminders are off or no day is chosen.
    """
    days = set(settings.reminder_days or [])
    if not settings.reminders_enabled or not days or not settings.reminder_time:
        return None
    tz = ZoneInfo(settings.timezone)
    local_now = now.astimezone(tz)
    for offset in range(8):
        day = local_now.date() + datetime.timedelta(days=offset)
        if day.weekday() not in days:
            continue
        candidate = datetime.datetime.combine(day, settings.reminder_time, tzinfo=tz)
        if candidate > local_now:
            return candidate.astimezone(datetime.timezone.utc)
    return None


def get_or_create_settings(user):
    """The row, created on first use. A racing first read loses quietly."""
    existing = TrainingSettings.objects.filter(user=user).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            return TrainingSettings.objects.create(user=user)
    except IntegrityError:
        return TrainingSettings.objects.get(user=user)


def _reminder_time(value):
    if not isinstance(value, str):
        raise invalid("Send a time as HH:MM.", "reminder_time")
    try:
        return datetime.datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError:
        raise invalid("Send a time as HH:MM.", "reminder_time")


def _reminder_days(value):
    if not isinstance(value, list) or any(
        isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6
        for day in value
    ):
        raise invalid("Choose days 0–6 (Monday = 0).", "reminder_days")
    if len(set(value)) != len(value):
        raise invalid("A day is listed twice.", "reminder_days")
    return sorted(value)


def _choice(value, field, allowed, label):
    if value not in allowed:
        raise invalid(f"Choose a valid {label}.", field)
    return value


class SettingsService:

    @staticmethod
    def read(actor) -> TrainingSettings:
        return get_or_create_settings(require_player(actor))

    @staticmethod
    def update(actor, payload) -> TrainingSettings:
        user = require_player(actor)
        body = body_of(payload)
        if not body:
            raise invalid("Nothing to update.")
        for key in body:
            if key not in KEYS:
                raise invalid("This setting doesn't exist.", key)

        get_or_create_settings(user)
        with transaction.atomic():
            settings = TrainingSettings.objects.select_for_update().get(user=user)
            old_timezone = settings.timezone
            goals = equipment = None

            if "goals" in body:
                active = set(TrainingGoal.objects.filter(is_active=True).values_list("key", flat=True))
                keys = clean_keys(body["goals"], "goals", active, "Goal")
                goals = list(TrainingGoal.objects.filter(key__in=keys))
            if "equipment" in body:
                active = set(TrainingEquipment.objects.filter(is_active=True).values_list("key", flat=True))
                keys = clean_keys(body["equipment"], "equipment", active, "Equipment")
                equipment = list(TrainingEquipment.objects.filter(key__in=keys))
            if "spaces" in body:
                settings.spaces = clean_keys(body["spaces"], "spaces", catalog.SPACE_KEYS, "Space")
            if "weekly_goal" in body:
                settings.weekly_goal = clean_int(body["weekly_goal"], "weekly_goal", 1, 7, "The weekly goal")
            if "session_minutes" in body:
                settings.session_minutes = _choice(
                    body["session_minutes"], "session_minutes",
                    catalog.SESSION_MINUTES, "session length",
                )
            if "season_phase" in body:
                settings.season_phase = _choice(
                    body["season_phase"], "season_phase",
                    {"", *catalog.SEASON_PHASE_KEYS}, "season phase",
                )
            if "units_weight" in body:
                settings.units_weight = _choice(
                    body["units_weight"], "units_weight",
                    set(TrainingSettings.WeightUnit.values), "weight unit",
                )
            if "units_distance" in body:
                settings.units_distance = _choice(
                    body["units_distance"], "units_distance",
                    set(TrainingSettings.DistanceUnit.values), "distance unit",
                )
            if "rest_default_seconds" in body:
                settings.rest_default_seconds = clean_int(
                    body["rest_default_seconds"], "rest_default_seconds", 0, 600, "Rest"
                )
            for key in BOOLEANS:
                if key in body:
                    setattr(settings, key, clean_bool(body[key], key))
            if "reminder_days" in body:
                settings.reminder_days = _reminder_days(body["reminder_days"])
            if "reminder_time" in body:
                settings.reminder_time = _reminder_time(body["reminder_time"])
            if "timezone" in body:
                value = body["timezone"]
                if not isinstance(value, str) or not value or len(value) > 64 or not timezone_loads(value):
                    raise invalid("Choose a valid timezone.", "timezone")
                settings.timezone = value
            if "onboarded" in body:
                if body["onboarded"] is not True:
                    raise invalid("Send onboarded: true.", "onboarded")
                if settings.onboarded_at is None:
                    settings.onboarded_at = timezone.now()

            if REMINDER_KEYS & set(body):
                settings.next_reminder_at = next_reminder_at(settings, timezone.now())

            settings.save()
            if goals is not None:
                settings.goals.set(goals)
            if equipment is not None:
                settings.equipment.set(equipment)

            if settings.timezone != old_timezone:
                StreakService.recompute(user)
        return settings
