"""Throttle for opening a checkout."""

from apps.messaging.throttles import ActorScopedThrottle


class CheckoutThrottle(ActorScopedThrottle):
    """
    10/hour (``billing_checkout`` in DEFAULT_THROTTLE_RATES) on POST
    /billing/checkout, /subscription/switch and /subscription/resume — the
    three requests that can make a subscription at the provider.

    Per ACTOR, like ShareThrottle: a club's owner buying for the club does not
    spend their personal budget. The honest shape is one or two a year; an
    unfinished checkout is reused for 24 hours anyway, so retries cost nothing
    at the provider.
    """

    scope = "billing_checkout"
