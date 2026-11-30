"""Throttles for boosts. Per ACTOR (``ActorScopedThrottle``): a club's owner
boosting for the club does not spend their personal budget."""

from apps.messaging.throttles import ActorScopedThrottle


class BoostEstimateThrottle(ActorScopedThrottle):
    """60/min (``boost_estimate``): the sheet re-asks 400 ms after each change."""

    scope = "boost_estimate"


class BoostStartThrottle(ActorScopedThrottle):
    """30/hour (``boost_start``): each start spends credits; nobody honestly
    starts more than a few boosts an hour."""

    scope = "boost_start"


class BoostEventsThrottle(ActorScopedThrottle):
    """120/min (``boost_events``): impression and tap beacons, 20 a call."""

    scope = "boost_events"
