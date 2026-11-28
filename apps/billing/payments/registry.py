"""
Which provider handles what. The ONE place a provider class is chosen.

* ``provider_for_new(account, currency)`` — for a subscription that does not
  exist yet. Today it is always Razorpay on ``settings.RAZORPAY_ACCOUNT``.
  When a second provider arrives for another region, picking it by the
  buyer's country or currency happens here and nowhere else.
* ``provider_for(subscription)`` — for one that exists: the provider and the
  account STORED on the row, whatever ``RAZORPAY_ACCOUNT`` says now. That is
  what lets old subscriptions keep renewing on an old account after new ones
  have moved to a new one.

TESTS NEVER TOUCH THE NETWORK: ``with provider_override(fake):`` makes both
functions return ``fake`` for as long as the block runs.
"""

from contextlib import contextmanager

from django.conf import settings

from apps.billing.payments.base import ProviderError
from apps.billing.payments.razorpay import RazorpayProvider

PROVIDERS = {
    RazorpayProvider.name: RazorpayProvider,
}

_override = None


@contextmanager
def provider_override(fake):
    """Every provider lookup returns ``fake`` inside the block. Nests."""
    global _override
    previous, _override = _override, fake
    try:
        yield fake
    finally:
        _override = previous


def get_provider(name, account):
    """The provider ``name`` for the account labelled ``account``."""
    if _override is not None:
        return _override
    cls = PROVIDERS.get(name)
    if cls is None:
        raise ProviderError(
            "unknown_provider",
            "Payments aren't available right now. Please try again later.",
        )
    return cls(account)


def provider_for_new(account=None, currency="INR"):
    """
    The provider a NEW subscription is made with, for the buying ``account``
    (an ``entitlements.Account``) paying in ``currency``. Both are unused
    today: every new subscription is Razorpay on ``RAZORPAY_ACCOUNT``.
    """
    return get_provider(RazorpayProvider.name, settings.RAZORPAY_ACCOUNT)


def provider_for(subscription):
    """The provider and account this subscription was made on."""
    return get_provider(subscription.provider, subscription.account)
