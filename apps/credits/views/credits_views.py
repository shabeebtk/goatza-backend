"""
The wallet's endpoints, under /billing/credits. Thin: the selectors and
``services/purchase_service.py`` do the work.

The account is the actor's, like Billing: the person, or the club for any
member of it. ANY member reads a club's wallet; only ``billing.manage``
buys. Every refusal is billing's envelope with ``data.code``
(``BillingErrorsMixin``). Autopay credits use billing's own checkout,
confirm, cancel and resume with a credits plan (``Plan.kind``).
"""

from apps.billing.entitlements import account_for_actor
from apps.billing.throttles import CheckoutThrottle
from apps.billing.views.billing_views import BillingBaseView, _text
from apps.credits.models import CreditLot
from apps.credits.selectors.wallet_selectors import (
    history_page,
    lot_payload,
    wallet,
)
from apps.credits.services import purchase_service
from utils.response import response_data


class CreditsAPIView(BillingBaseView):
    """GET /billing/credits — the wallet."""

    def get(self, request):
        account = account_for_actor(request.actor)
        return response_data(success=True, data=wallet(account, request.actor))


class CreditHistoryAPIView(BillingBaseView):
    """GET /billing/credits/history?cursor= → {results, next_cursor}"""

    def get(self, request):
        account = account_for_actor(request.actor)
        return response_data(
            success=True,
            data=history_page(account, request.query_params.get("cursor", "")),
        )


class PackCheckoutAPIView(BillingBaseView):
    """POST /billing/credits/checkout {pack_key} → 201 {purchase_id, checkout}"""

    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        result = purchase_service.start_pack_checkout(
            request.actor, _text(request.data, "pack_key")
        )
        return response_data(success=True, data=result, status_code=201)


class PackCheckoutConfirmAPIView(BillingBaseView):
    """
    POST /billing/credits/checkout/confirm {purchase_id, payment_id,
    signature} → 200 the wallet + {lot}. ``lot`` is null while the purchase
    is not paid yet (the webhook or the hourly job completes it).
    """

    def post(self, request):
        purchase = purchase_service.confirm_pack_checkout(
            request.actor,
            _text(request.data, "purchase_id"),
            _text(request.data, "payment_id"),
            _text(request.data, "signature"),
        )
        account = account_for_actor(request.actor)
        lot = CreditLot.objects.filter(purchase=purchase).first()
        return response_data(
            success=True,
            data={
                **wallet(account, request.actor),
                "purchase": {"id": str(purchase.pk), "status": purchase.status},
                "lot": lot_payload(lot) if lot is not None else None,
            },
        )
