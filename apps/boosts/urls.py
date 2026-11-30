from django.urls import path

from apps.boosts.views.boost_views import (
    BoostCancelAPIView,
    BoostDetailAPIView,
    BoostEstimateAPIView,
    BoostEventsAPIView,
    BoostForTargetAPIView,
    BoostPricesAPIView,
    BoostsAPIView,
)

# base endpoint - boosts/ (and the bare /boosts, mapped in core/urls.py:
# without it `POST /boosts` would miss, and `GET /boosts?status=` would be a
# 301 that a CORS preflight can't follow).
urlpatterns = [
    path('', BoostsAPIView.as_view(), name='boosts'),
    path('prices', BoostPricesAPIView.as_view(), name='boosts-prices'),
    path('estimate', BoostEstimateAPIView.as_view(), name='boosts-estimate'),
    path('events', BoostEventsAPIView.as_view(), name='boosts-events'),
    path('<uuid:boost_id>', BoostDetailAPIView.as_view(), name='boosts-detail'),
    path('<uuid:boost_id>/cancel', BoostCancelAPIView.as_view(), name='boosts-cancel'),
    path(
        'for/<str:target_type>/<uuid:target_id>',
        BoostForTargetAPIView.as_view(),
        name='boosts-for-target',
    ),
]
