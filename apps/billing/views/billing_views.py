"""
The billing endpoints. Thin: entitlements, the selectors and
``services/subscription_service.py`` do the work.

What an account HAS is decided by the admin and by our own Subscription rows,
never by a request body. Every refusal is the standard envelope with
``data.code`` (apps/billing/errors.py lists the codes).
"""

import logging

from rest_framework.exceptions import PermissionDenied, Throttled
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from apps.billing.entitlements import account_for_actor, summary
from apps.billing.errors import (
    BillingError,
    PlanError,
    billing_error_response,
    plan_error_response,
)
from apps.billing.payments.base import ProviderError
from apps.billing.payments.registry import get_provider
from apps.billing.selectors.catalog_selectors import public_plans
from apps.billing.selectors.payment_selectors import payments_page, receipt
from apps.billing.services import subscription_service as subscriptions
from apps.billing.services.webhook_service import handle_webhook
from apps.billing.throttles import CheckoutThrottle
from core.views.base_views import BaseAPIView, PublicAPIView
from utils.response import response_data

logger = logging.getLogger(__name__)

THROTTLED_MESSAGE = "Too many tries. Please wait a little and try again."


class EntitlementsAPIView(BaseAPIView):
    """
    GET /billing/entitlements

    The plan of the CURRENT actor: the person, or the organization they are
    acting as. Any member may read their org's (the actor resolution already
    proved they are one): hitting a limit is not a secret from the people who
    hit it. Changing the plan is ``billing.manage``.
    """

    def get(self, request):
        return response_data(
            success=True, data=summary(account_for_actor(request.actor))
        )


class PublicPlansAPIView(PublicAPIView):
    """
    GET /public/billing/plans

    The pricing page's data: public plans and the features shown on pricing.
    The same for everyone, so one cached answer. Both lists are empty while
    ``pricing_visible`` is off.
    """

    def get(self, request):
        return response_data(success=True, data=public_plans())


# ---------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------

class BillingErrorsMixin:
    """
    BillingError → its code; a plain-sentence PermissionDenied → ``forbidden``;
    Throttled → ``throttled``. The terms and guardian gates carry structured
    details of their own and pass through untouched.
    """

    def handle_exception(self, exc):
        if isinstance(exc, PlanError):
            return plan_error_response(exc)
        if isinstance(exc, BillingError):
            return billing_error_response(exc.code, exc.message, exc.status)
        if isinstance(exc, PermissionDenied) and isinstance(exc.detail, str):
            return billing_error_response("forbidden", str(exc.detail), 403)
        if isinstance(exc, Throttled):
            response = billing_error_response(
                "throttled", THROTTLED_MESSAGE, 429
            )
            response.data["data"]["retry_after"] = int(exc.wait or 0)
            return response
        return super().handle_exception(exc)


class BillingBaseView(BillingErrorsMixin, BaseAPIView):
    pass


def _text(data, key):
    value = data.get(key) if hasattr(data, "get") else None
    return value.strip() if isinstance(value, str) else ""


def _kind(data, default=subscriptions.MEMBERSHIP):
    """
    The optional ``kind`` (``Plan.kind``): "membership" or "credits", else 400
    ``invalid``. Missing → ``default``.
    """
    value = data.get("kind") if hasattr(data, "get") else None
    return subscriptions.clean_kind(value, default=default)


def _require_payments_reader(actor):
    """A person reads their own payments; a club's need billing.manage."""
    if not subscriptions.can_manage(actor):
        raise BillingError(
            "forbidden",
            "Only the organization's owners can see its payments.",
            403,
        )


class CheckoutAPIView(BillingBaseView):
    """
    POST /billing/checkout {plan_key, interval, kind?} → 201 {subscription_id,
    checkout}. The plan's own kind decides; a ``kind`` sent must match it.
    """

    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        result = subscriptions.start_checkout(
            request.actor,
            _text(request.data, "plan_key"),
            _text(request.data, "interval"),
            kind=_kind(request.data, default=None),
        )
        return response_data(success=True, data=result, status_code=201)


class CheckoutConfirmAPIView(BillingBaseView):
    """
    POST /billing/checkout/confirm {subscription_id, payment_id, signature,
    kind?}. The row is found by OUR id, whatever its kind; a ``kind`` sent is
    only checked for being one.
    """

    def post(self, request):
        _kind(request.data)
        result = subscriptions.confirm_checkout(
            request.actor,
            _text(request.data, "subscription_id"),
            _text(request.data, "payment_id"),
            _text(request.data, "signature"),
        )
        return response_data(success=True, data=result)


class SubscriptionAPIView(BillingBaseView):
    """GET /billing/subscription?kind= — any member of the org may read it."""

    def get(self, request):
        account = account_for_actor(request.actor)
        return response_data(
            success=True,
            data=subscriptions.billing_summary(
                account, request.actor, kind=_kind(request.query_params)
            ),
        )


class SubscriptionCancelAPIView(BillingBaseView):
    """POST /billing/subscription/cancel {kind?} → 200 billing summary"""

    def post(self, request):
        return response_data(
            success=True,
            data=subscriptions.cancel(request.actor, kind=_kind(request.data)),
        )


class SubscriptionSwitchAPIView(BillingBaseView):
    """
    POST /billing/subscription/switch {interval, kind?} → 201
    {subscription_id, checkout}. Membership only: credits → 409
    nothing_to_switch.
    """

    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        result = subscriptions.switch(
            request.actor,
            _text(request.data, "interval"),
            kind=_kind(request.data),
        )
        return response_data(success=True, data=result, status_code=201)


class SubscriptionResumeAPIView(BillingBaseView):
    """POST /billing/subscription/resume {kind?} → 201 {subscription_id, checkout}"""

    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        result = subscriptions.resume(request.actor, kind=_kind(request.data))
        return response_data(success=True, data=result, status_code=201)


class PaymentsAPIView(BillingBaseView):
    """GET /billing/payments?cursor= → {results, next_cursor}, 20 a page"""

    def get(self, request):
        _require_payments_reader(request.actor)
        account = account_for_actor(request.actor)
        return response_data(
            success=True,
            data=payments_page(account, request.query_params.get("cursor", "")),
        )


class PaymentDetailAPIView(BillingBaseView):
    """GET /billing/payments/<uuid> → the receipt"""

    def get(self, request, payment_id):
        _require_payments_reader(request.actor)
        account = account_for_actor(request.actor)
        return response_data(success=True, data=receipt(account, payment_id))


class ProviderWebhookAPIView(APIView):
    """
    POST /billing/webhooks/razorpay/<account>

    The provider's server calling ours: no user, so no authentication, no
    gates, no throttle and no CSRF (no session authentication runs). Trust
    comes from the signature over the RAW body, read before anything parses
    it. An account label we have no keys for is a 404.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []
    provider_name = "razorpay"

    def post(self, request, account):
        raw_body = request.body  # before request.data: the bytes as received
        account = (account or "").strip().lower()
        try:
            provider = get_provider(self.provider_name, account)
        except ProviderError:
            provider = None
        if (
            provider is None
            or provider.account != account
            or not provider.is_configured()
        ):
            return response_data(
                success=False, message="Not found.",
                data={"code": "not_found"}, status_code=404,
            )

        result = handle_webhook(provider, raw_body, request.headers)
        return response_data(
            success=result.status < 400, data=result.data,
            status_code=result.status,
        )
