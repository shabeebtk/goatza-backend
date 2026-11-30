from django.urls import path

from apps.credits.views.credits_views import (
    CreditHistoryAPIView,
    CreditsAPIView,
    PackCheckoutAPIView,
    PackCheckoutConfirmAPIView,
)

# Included from apps/billing/urls.py, so these are /billing/credits,
# /billing/credits/history, … NO TRAILING SLASHES (careers/urls.py says why).
urlpatterns = [
    path('credits', CreditsAPIView.as_view(), name='credits-wallet'),
    path('credits/history', CreditHistoryAPIView.as_view(), name='credits-history'),
    path('credits/checkout', PackCheckoutAPIView.as_view(), name='credits-checkout'),
    path(
        'credits/checkout/confirm',
        PackCheckoutConfirmAPIView.as_view(),
        name='credits-checkout-confirm',
    ),
]
