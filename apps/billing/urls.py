from django.urls import include, path

from apps.billing.views.billing_views import (
    CheckoutAPIView,
    CheckoutConfirmAPIView,
    EntitlementsAPIView,
    PaymentDetailAPIView,
    PaymentsAPIView,
    ProviderWebhookAPIView,
    SubscriptionAPIView,
    SubscriptionCancelAPIView,
    SubscriptionResumeAPIView,
    SubscriptionSwitchAPIView,
)

# base endpoint - billing/
#
# NO TRAILING SLASHES, for the same reason as careers/urls.py and squads.
# The public half is /public/billing/plans (core/public_urls.py).
urlpatterns = [
    path('entitlements', EntitlementsAPIView.as_view(), name='billing-entitlements'),

    path('checkout', CheckoutAPIView.as_view(), name='billing-checkout'),
    path('checkout/confirm', CheckoutConfirmAPIView.as_view(), name='billing-checkout-confirm'),

    path('subscription', SubscriptionAPIView.as_view(), name='billing-subscription'),
    path('subscription/cancel', SubscriptionCancelAPIView.as_view(), name='billing-subscription-cancel'),
    path('subscription/switch', SubscriptionSwitchAPIView.as_view(), name='billing-subscription-switch'),
    path('subscription/resume', SubscriptionResumeAPIView.as_view(), name='billing-subscription-resume'),

    # The credits wallet (apps/credits): /billing/credits, /history,
    # /checkout, /checkout/confirm.
    path('', include('apps.credits.urls')),

    path('payments', PaymentsAPIView.as_view(), name='billing-payments'),
    path('payments/<uuid:payment_id>', PaymentDetailAPIView.as_view(), name='billing-payment-detail'),

    # The provider's server calling ours; one URL per provider account label.
    path(
        'webhooks/razorpay/<str:account>',
        ProviderWebhookAPIView.as_view(),
        name='billing-webhook-razorpay',
    ),
]
