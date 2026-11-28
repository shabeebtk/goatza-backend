from rest_framework import status

from apps.recruitments.services.trial_alert_settings_service import (
    TrialAlertSettingsError,
    alert_settings,
    update_alert_settings,
)
from core.decorators.actor_required import player_required
from core.views.base_views import BaseAPIView
from utils.errors import error_body
from utils.response import response_data


class TrialAlertSettingsAPIView(BaseAPIView):
    """
    GET / PATCH /recruitments/alerts/settings — a player acting as
    themselves (an org actor or a non-player is 403).

        {enabled, radius_km, radius_choices: [10, 25, 50, 100],
         delivery: "instant" | "daily", digest_time_label: "6:30 pm"}

    PATCH takes ``enabled`` and/or ``radius_km``. A radius outside the
    choices is 400 ``data.code = invalid_radius``; a non-boolean
    ``enabled`` is 400 ``invalid``.
    """

    @player_required
    def get(self, request):
        return response_data(
            success=True, data=alert_settings(request.actor.user)
        )

    @player_required
    def patch(self, request):
        try:
            data = update_alert_settings(request.actor.user, request.data)
        except TrialAlertSettingsError as exc:
            return response_data(
                success=False,
                message=exc.message,
                data={"code": exc.code, **error_body(exc.message, exc.field)},
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return response_data(success=True, data=data)
