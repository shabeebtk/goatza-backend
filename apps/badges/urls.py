from django.urls import path

from apps.badges.views import (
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
]
