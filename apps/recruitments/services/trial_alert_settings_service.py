# recruitments/services/trial_alert_settings_service.py
"""
A player's trial-alert settings: on/off and the radius, plus how they are
delivered (``instant`` with person.instant_trial_alerts, else ``daily``).

No TrialAlertSettings row means the defaults (on, DEFAULT_MAX_DISTANCE_KM);
a row is written the first time the player changes something.
"""

from django.conf import settings

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.recruitments.distances import (
    DEFAULT_MAX_DISTANCE_KM,
    TRIAL_ALERT_RADIUS_CHOICES,
)
from apps.recruitments.models import TrialAlertSettings

DELIVERY_INSTANT = "instant"
DELIVERY_DAILY = "daily"

INVALID_RADIUS_MESSAGE = "Choose 10, 25, 50 or 100 km."
INVALID_ENABLED_MESSAGE = "Alerts must be on or off."


class TrialAlertSettingsError(Exception):
    """A refused PATCH: a stable ``code`` the client switches on (contract:
    ``invalid_radius``, ``invalid``) and a sentence it can show."""

    def __init__(self, code, message, field):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


def digest_time_label(hour=None, minute=None):
    """
    "6:30 pm": when the daily digest goes, from the SAME two settings the
    beat entry is built from (settings.TRIAL_DIGEST_HOUR / _MINUTE, IST), so
    the label cannot drift from the schedule.
    """
    hour = settings.TRIAL_DIGEST_HOUR if hour is None else hour
    minute = settings.TRIAL_DIGEST_MINUTE if minute is None else minute
    suffix = "am" if hour < 12 else "pm"
    return f"{hour % 12 or 12}:{minute:02d} {suffix}"


def alert_settings(user):
    """The settings payload for ``user``: two cheap reads (their row, and
    the entitlement, cached)."""
    row = TrialAlertSettings.objects.filter(user=user).first()
    instant = entitlements.is_enabled(
        entitlements.account_for_user(user),
        FeatureKey.PERSON_INSTANT_TRIAL_ALERTS,
    )
    return {
        "enabled": row.enabled if row else True,
        "radius_km": row.radius_km if row else DEFAULT_MAX_DISTANCE_KM,
        "radius_choices": list(TRIAL_ALERT_RADIUS_CHOICES),
        "delivery": DELIVERY_INSTANT if instant else DELIVERY_DAILY,
        "digest_time_label": digest_time_label(),
    }


def update_alert_settings(user, data):
    """
    Apply a PATCH of ``enabled`` and/or ``radius_km`` and answer the new
    payload. Anything else in ``data`` is ignored; an empty PATCH changes
    nothing. Raises TrialAlertSettingsError before writing anything.
    """
    data = data if hasattr(data, "get") else {}
    changes = {}

    if "enabled" in data:
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            raise TrialAlertSettingsError(
                "invalid", INVALID_ENABLED_MESSAGE, "enabled"
            )
        changes["enabled"] = enabled

    if "radius_km" in data:
        radius = data.get("radius_km")
        # bool is an int in Python: True must not pass as 1 km.
        if (
            isinstance(radius, bool)
            or not isinstance(radius, int)
            or radius not in TRIAL_ALERT_RADIUS_CHOICES
        ):
            raise TrialAlertSettingsError(
                "invalid_radius", INVALID_RADIUS_MESSAGE, "radius_km"
            )
        changes["radius_km"] = radius

    if changes:
        TrialAlertSettings.objects.update_or_create(user=user, defaults=changes)
    return alert_settings(user)
