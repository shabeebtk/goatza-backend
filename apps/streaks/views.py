"""
GET /streaks/me → the activity streak of the person acting as themselves
(``StreakService.payload``). Never writes.

Any person (the streak is about matches too, and anyone may keep a diary);
an org actor gets training's 403 ``switch_to_personal`` in the same
``{code, message}`` shape.
"""

from apps.streaks.services.streak_service import StreakService
from apps.training.errors import switch_to_personal
from apps.training.views.training_views import TrainingBaseView
from utils.response import response_data


class StreakMeAPIView(TrainingBaseView):

    def get(self, request):
        actor = request.actor
        if actor is None or not actor.is_user or actor.user is None:
            raise switch_to_personal()
        return response_data(success=True, data=StreakService.payload(actor.user))
