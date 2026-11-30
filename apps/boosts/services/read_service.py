"""
The answers behind the boost sheet and its entry points: the prices, the
estimate, and "may this be boosted". Reads only; nothing here spends.

Every "no" here is a sentence in ``reason`` with ``eligible`` / ``can_boost``
false, never an error: the sheet and the entry points show it. Only a request
the client could not have meant (an unknown type, a radius off the list) is a
400 ``invalid``.
"""

from apps.billing.entitlements import account_for_actor
from apps.billing.errors import BillingError
from apps.boosts import errors
from apps.boosts.selectors.boost_selectors import boost_payload, boosts_for_payload
from apps.boosts.services import audience as audiences
from apps.boosts.services import boost_service, eligibility
from apps.boosts.models import Boost
from apps.billing.models import BillingSettings
from apps.credits.services import credit_service


def prices_payload(actor) -> dict:
    settings_row = BillingSettings.objects.filter(pk=BillingSettings.SOLO_PK).first()
    return {
        "boosts_open": bool(settings_row and settings_row.boosts_open),
        "credits_open": bool(settings_row and settings_row.credits_open),
        "balance": credit_service.balance(account_for_actor(actor)),
        "prices": boost_service.prices(),
        "radius_choices": list(audiences.RADIUS_CHOICES),
    }


def estimate_payload(actor, *, target_type, target_id, radius_km=None,
                     same_sport=None, who=None) -> dict:
    """
    ``{eligible, reason, people, price, balance, center_label, sport_name}``.
    ``people`` is rounded (``round_people``) and 0 whenever ``eligible`` is
    false.
    """
    boost_service.check_type(target_type)
    audiences.parse_options(
        target_type, radius_km=radius_km, same_sport=same_sport, who=who
    )
    answer = {
        "eligible": False,
        "reason": "",
        "people": 0,
        "price": boost_service.prices().get(target_type, {}),
        "balance": credit_service.balance(account_for_actor(actor)),
        "center_label": "",
        "sport_name": None,
    }
    if not boost_service.boosts_open():
        answer["reason"] = errors.BOOSTS_CLOSED_MESSAGE
        return answer
    if not boost_service.can_manage(actor):
        answer["reason"] = errors.FORBIDDEN_MESSAGE
        return answer

    try:
        target, audience = boost_service.prepare(
            actor, target_type=target_type, target_id=target_id,
            radius_km=radius_km, same_sport=same_sport, who=who,
        )
    except BillingError as exc:
        answer["reason"] = exc.message
        return answer

    answer["center_label"] = audience.center_label
    answer["sport_name"] = audience.sport_name
    if boost_service.active_boost_for(target_type, target) is not None:
        answer["reason"] = errors.ALREADY_BOOSTED_MESSAGE
        return answer

    people = audiences.estimate(
        target_type, target, audience,
        owner_key=eligibility.owner_of(target_type, target),
    )
    answer["eligible"] = True
    answer["people"] = audiences.round_people(people)
    return answer


def for_target_payload(actor, target_type, target_id) -> dict:
    """
    ``{boost, can_boost, reason}`` for an entry point: the target's active
    boost (only for the account that owns it), and whether this actor may
    start one now.
    """
    boost_service.check_type(target_type)
    target = eligibility.load_target(target_type, target_id)
    own = eligibility.actor_may_boost(actor, target_type, target)
    if not own.ok:
        return {"boost": None, "can_boost": False, "reason": own.reason}

    active = boost_service.active_boost_for(target_type, target)
    boost = None
    if active is not None:
        boost = boost_payload(boosts_for_payload(Boost.objects.filter(pk=active.pk)).get())

    if not boost_service.boosts_open():
        return {"boost": boost, "can_boost": False, "reason": errors.BOOSTS_CLOSED_MESSAGE}
    if not boost_service.can_manage(actor):
        return {"boost": boost, "can_boost": False, "reason": errors.FORBIDDEN_MESSAGE}
    if active is not None:
        return {"boost": boost, "can_boost": False, "reason": errors.ALREADY_BOOSTED_MESSAGE}
    verdict = eligibility.target_ok(target_type, target)
    return {"boost": None, "can_boost": verdict.ok, "reason": verdict.reason}
