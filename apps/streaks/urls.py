from django.urls import path

from apps.streaks.views import StreakMeAPIView

# base endpoint - streaks/
#
# NO TRAILING SLASHES (see careers/urls.py).
urlpatterns = [
    path('me', StreakMeAPIView.as_view()),
]
