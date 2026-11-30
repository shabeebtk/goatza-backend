from django.urls import path

from apps.profileviews.views.profile_view_views import (
    ProfileViewListAPIView,
    ProfileViewSettingsAPIView,
    ProfileViewSummaryAPIView,
    RecordProfileViewAPIView,
)

# base url - /profile-views/

urlpatterns = [
    path("", ProfileViewListAPIView.as_view()),
    path("record", RecordProfileViewAPIView.as_view()),
    path("summary", ProfileViewSummaryAPIView.as_view()),
    path("settings", ProfileViewSettingsAPIView.as_view()),
]
