"""
The boost endpoints, under /boosts. Thin: ``services/`` and ``selectors/``
do the work.

The account is the actor's, like Billing: a person for themselves; for an
organization ANY member reads its boosts, and only ``billing.manage`` starts
and stops them (403 ``forbidden``, "Only an owner can boost for the club.").
Every refusal is billing's envelope with ``data.code``; ``not_enough_credits``
adds ``balance`` and ``needed``.
"""

from apps.billing.entitlements import account_for_actor
from apps.billing.errors import billing_error_response
from apps.billing.views.billing_views import BillingBaseView
from apps.boosts.selectors.boost_selectors import (
    boost_detail,
    boost_payload,
    boosts_for_payload,
    boosts_page,
)
from apps.boosts.models import Boost
from apps.boosts.services import boost_service, event_service, read_service
from apps.boosts.throttles import (
    BoostEstimateThrottle,
    BoostEventsThrottle,
    BoostStartThrottle,
)
from apps.credits.errors import InsufficientCredits
from utils.response import response_data


class BoostsBaseView(BillingBaseView):
    """Billing's error mapping, plus the balance and the shortfall on a
    ``not_enough_credits`` refusal (the sheet says how many more)."""

    def handle_exception(self, exc):
        if isinstance(exc, InsufficientCredits):
            response = billing_error_response(exc.code, exc.message, exc.status)
            response.data["data"]["balance"] = exc.balance
            response.data["data"]["needed"] = exc.needed
            return response
        return super().handle_exception(exc)


def _param(source, key):
    value = source.get(key) if hasattr(source, "get") else None
    return value.strip() if isinstance(value, str) else value


class BoostPricesAPIView(BoostsBaseView):
    """GET /boosts/prices"""

    def get(self, request):
        return response_data(success=True, data=read_service.prices_payload(request.actor))


class BoostEstimateAPIView(BoostsBaseView):
    """GET /boosts/estimate?target_type=&target_id=&radius_km=&same_sport=&who="""

    throttle_classes = [BoostEstimateThrottle]

    def get(self, request):
        params = request.query_params
        return response_data(success=True, data=read_service.estimate_payload(
            request.actor,
            target_type=_param(params, "target_type"),
            target_id=_param(params, "target_id"),
            radius_km=_param(params, "radius_km"),
            same_sport=_param(params, "same_sport"),
            who=_param(params, "who"),
        ))


class BoostsAPIView(BoostsBaseView):
    """
    GET /boosts?status=active|past&cursor= — the account's boosts.
    POST /boosts {target_type, target_id, days, radius_km, same_sport, who} →
    201 the boost.
    """

    def get_throttles(self):
        if self.request.method == "POST":
            return [BoostStartThrottle()]
        return super().get_throttles()

    def get(self, request):
        account = account_for_actor(request.actor)
        status = "past" if request.query_params.get("status") == "past" else "active"
        return response_data(success=True, data=boosts_page(
            account, status, request.query_params.get("cursor", "")
        ))

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        boost = boost_service.start(
            request.actor,
            target_type=_param(data, "target_type"),
            target_id=_param(data, "target_id"),
            days=_param(data, "days"),
            radius_km=_param(data, "radius_km"),
            same_sport=data.get("same_sport"),
            who=_param(data, "who"),
        )
        boost = boosts_for_payload(Boost.objects.filter(pk=boost.pk)).get()
        return response_data(success=True, data=boost_payload(boost), status_code=201)


class BoostDetailAPIView(BoostsBaseView):
    """GET /boosts/<uuid> — the boost and its results."""

    def get(self, request, boost_id):
        account = account_for_actor(request.actor)
        return response_data(success=True, data=boost_detail(account, boost_id))


class BoostCancelAPIView(BoostsBaseView):
    """POST /boosts/<uuid>/cancel — stop it; unused whole days come back."""

    def post(self, request, boost_id):
        boost = boost_service.cancel(request.actor, boost_id)
        account = account_for_actor(request.actor)
        return response_data(success=True, data=boost_detail(account, boost.pk))


class BoostEventsAPIView(BoostsBaseView):
    """
    POST /boosts/events {events: [{boost_id, surface, kind}]} → {accepted}.
    Any signed-in actor; at most 20 a call; 120/min per actor
    (``boost_events``). Unknown, ended and own boosts are dropped silently.
    """

    throttle_classes = [BoostEventsThrottle]

    def post(self, request):
        data = request.data if hasattr(request.data, "get") else {}
        accepted = event_service.record(request.actor, data.get("events"))
        return response_data(success=True, data={"accepted": accepted})


class BoostForTargetAPIView(BoostsBaseView):
    """GET /boosts/for/<target_type>/<uuid> — what an entry point shows."""

    def get(self, request, target_type, target_id):
        return response_data(success=True, data=read_service.for_target_payload(
            request.actor, target_type, target_id
        ))
