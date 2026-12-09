from django.urls import path

from apps.badges.views import (
    ChallengeDetailAPIView,
    ChallengeJoinAPIView,
    ChallengeLeaveAPIView,
    ChallengesAPIView,
    MyBadgesAPIView,
    SeenAPIView,
    SettingsAPIView,
    UserBadgesAPIView,
)

# base endpoint - badges/
#
# NO TRAILING SLASHES (see careers/urls.py).
urlpatterns = [
    path('me', MyBadgesAPIView.as_view(), name='badges-me'),
    path('seen', SeenAPIView.as_view(), name='badges-seen'),
    path('settings', SettingsAPIView.as_view(), name='badges-settings'),
    path('user/<str:username>', UserBadgesAPIView.as_view(), name='badges-user'),
    path('challenges', ChallengesAPIView.as_view(), name='badges-challenges'),
    path('challenges/<str:slug>', ChallengeDetailAPIView.as_view(), name='badges-challenge'),
    path(
        'challenges/<str:slug>/join', ChallengeJoinAPIView.as_view(),
        name='badges-challenge-join',
    ),
    path(
        'challenges/<str:slug>/leave', ChallengeLeaveAPIView.as_view(),
        name='badges-challenge-leave',
    ),
]
