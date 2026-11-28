from django.urls import path

from apps.scouting.views.scouting_views import (
    CompareAPIView,
    EntryCreateAPIView,
    EntryDetailAPIView,
    EntryMoveAPIView,
    EntryRemoveAPIView,
    ListCreateAPIView,
    ListDeleteAPIView,
    ListDetailAPIView,
    ListEntriesAPIView,
    ListReorderAPIView,
    ListReportAPIView,
    OverviewAPIView,
    PlayerListsAPIView,
)

# base endpoint - scouting/
#
# NO TRAILING SLASHES (see careers/urls.py). Fixed words first; the id routes
# take a <uuid:…>, so 'reorder' can never be read as a list id.
#
# A coach or scout acting as themselves (X-Actor: user). Writes draw from
# 'scouting_writes', 120/hour per user.
urlpatterns = [
    path('overview', OverviewAPIView.as_view(), name='scouting-overview'),

    path('lists', ListCreateAPIView.as_view(), name='scouting-list-create'),
    path('lists/reorder', ListReorderAPIView.as_view(), name='scouting-list-reorder'),
    path('lists/<uuid:list_id>', ListDetailAPIView.as_view(), name='scouting-list-detail'),
    path('lists/<uuid:list_id>/delete', ListDeleteAPIView.as_view(), name='scouting-list-delete'),
    path('lists/<uuid:list_id>/entries', ListEntriesAPIView.as_view(), name='scouting-list-entries'),
    path('lists/<uuid:list_id>/report', ListReportAPIView.as_view(), name='scouting-list-report'),

    path('entries', EntryCreateAPIView.as_view(), name='scouting-entry-create'),
    path('entries/<uuid:entry_id>', EntryDetailAPIView.as_view(), name='scouting-entry-detail'),
    path('entries/<uuid:entry_id>/move', EntryMoveAPIView.as_view(), name='scouting-entry-move'),
    path('entries/<uuid:entry_id>/remove', EntryRemoveAPIView.as_view(), name='scouting-entry-remove'),

    # The Watch button on a player's profile.
    path('players/<str:username>', PlayerListsAPIView.as_view(), name='scouting-player-lists'),

    path('compare', CompareAPIView.as_view(), name='scouting-compare'),
]
