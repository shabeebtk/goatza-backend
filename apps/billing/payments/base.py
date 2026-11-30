"""
What every payment provider looks like to the rest of billing.

WHY AN INTERFACE. Razorpay is the one provider today, and India is the one
market. Stripe (or another) can be added later for another region by writing
one more class like ``razorpay.py`` and naming it in ``registry.py``. Nothing
outside ``apps/billing/payments`` ever imports a provider class or speaks a
provider's HTTP: services ask the registry for a provider and talk to this
interface, and features keep asking ``entitlements``, which never hears about
providers at all.

WHAT CROSSES THE LINE is the plain dataclasses below. A provider turns its own
JSON into them, with every datetime timezone-aware UTC (None when absent) and
every amount in the currency's minor unit (paise). ``raw`` keeps the provider's
own dict for whatever the dataclass does not name; nothing should need it for a
decision.

TWO WAYS TO PAY. A SUBSCRIPTION (Pro, and autopay credits) renews on its own;
an ORDER (Phase 4A, a credit pack) is one payment for one amount. Both are
verified the same way: a signature over OUR stored provider id, never one the
browser sends back.

A provider instance is ONE provider account: ``name`` ("razorpay") and
``account`` (its label, "primary"). A subscription stores both and is only ever
handled by an instance built from what it stored (``registry.provider_for``).

FAILURES are ``ProviderError``. Its ``message`` is safe to show a person; the
detail a developer needs goes to the log, never a secret or a full body.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from django.db import IntegrityError, transaction

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# What a provider hands back
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderSubscription:
    """A subscription as the provider sees it right now."""

    id: str
    status: str
    plan_id: str
    current_start: datetime | None
    current_end: datetime | None
    charge_at: datetime | None
    start_at: datetime | None
    ended_at: datetime | None
    paid_count: int
    remaining_count: int | None
    short_url: str
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProviderPayment:
    """
    One charge. ``method_detail`` is short, human and ALREADY MASKED, e.g.
    "UPI · ra•••@okhdfcbank", "Visa •••• 4242", "HDFC Bank netbanking": it is
    what a receipt prints, so nothing more of the instrument is kept.
    """

    id: str
    subscription_id: str | None
    amount: int
    currency: str
    status: str
    method: str
    method_detail: str
    created_at: datetime | None
    # The order it paid (a credit pack), None when it paid a subscription.
    order_id: str | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProviderOrder:
    """
    One one-time payment request (a credit pack). ``status`` is the provider's
    own word: created, attempted, paid. ``receipt`` is OUR purchase id.
    """

    id: str
    amount: int
    currency: str
    status: str
    receipt: str
    created_at: datetime | None
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProviderEvent:
    """One webhook delivery, parsed. ``event_id`` is what de-duplicates it."""

    event_id: str
    type: str
    subscription: ProviderSubscription | None
    payment: ProviderPayment | None
    created_at: datetime | None
    order: ProviderOrder | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)


class ProviderError(Exception):
    """
    A provider call that did not work.

    ``code`` is ours or the provider's (``not_configured``, ``timeout``,
    ``unavailable``, ``bad_response``, ``BAD_REQUEST_ERROR``…), ``message`` is a
    sentence that is safe to show, and ``status`` is the provider's HTTP status
    (None when there was no response at all).
    """

    def __init__(self, code, message, status=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def __repr__(self):
        return (
            f"ProviderError(code={self.code!r}, status={self.status!r}, "
            f"message={self.message!r})"
        )


NOT_CONFIGURED_MESSAGE = (
    "Payments aren't available right now. Please try again later."
)


# ---------------------------------------------------------------------
# The interface
# ---------------------------------------------------------------------

class PaymentProvider(ABC):
    """
    One provider account. Subclasses set ``name`` and implement the abstract
    methods; ``ensure_plan`` is shared, because recording which provider plan
    belongs to which price is ours and not the provider's.
    """

    name = ""

    def __init__(self, account):
        self.account = account

    def __repr__(self):
        return f"<{type(self).__name__} {self.name}:{self.account}>"

    # ---- configuration ----

    @abstractmethod
    def is_configured(self) -> bool:
        """Whether this account has the keys it needs. Never raises."""

    # ---- plans ----

    def ensure_plan(self, price) -> str:
        """
        The provider's plan id for a ``PlanPrice``, created at the provider
        ONCE per (price row, provider, account, amount) and recorded in
        ``ProviderPlan``.

        A price whose amount was edited misses here and gets a new provider
        plan; subscriptions made on the old one keep it (they store their own
        ``provider_plan_id``). A currency or interval edited in place is
        refused rather than reused: the stored plan would charge the old one.
        The admin's way to change those is a new price row.

        TWO CHECKOUTS AT ONCE may both create a provider plan. The unique
        constraint keeps one row; the loser uses the winner's id, and its own
        provider plan is left unused (a provider plan costs nothing and cannot
        be deleted anyway). No lock is held across the HTTP call.
        """
        from apps.billing.models import ProviderPlan

        where = {
            "price": price,
            "provider": self.name,
            "account": self.account,
            "amount": price.amount,
        }
        existing = ProviderPlan.objects.filter(**where).first()
        if existing is None:
            plan_id = self.create_plan(price)
            try:
                with transaction.atomic():
                    existing = ProviderPlan.objects.create(
                        **where,
                        currency=price.currency,
                        interval=price.interval,
                        provider_plan_id=plan_id,
                    )
            except IntegrityError:
                existing = ProviderPlan.objects.filter(**where).first()
                if existing is None:
                    raise
                logger.info(
                    "[BILLING] provider plan raced, using the first | "
                    "provider=%s account=%s price=%s unused=%s",
                    self.name, self.account, price.pk, plan_id,
                )

        if (existing.currency, existing.interval) != (
            price.currency, price.interval
        ):
            logger.error(
                "[BILLING] price edited in place, refusing its old provider "
                "plan | price=%s stored=%s/%s now=%s/%s",
                price.pk, existing.currency, existing.interval,
                price.currency, price.interval,
            )
            raise ProviderError(
                "price_changed",
                "This price can't be bought right now. Please try again "
                "later.",
            )
        return existing.provider_plan_id

    @abstractmethod
    def create_plan(self, price) -> str:
        """Create the provider's plan for a ``PlanPrice``; its id. Called by
        ``ensure_plan`` only, which records it."""

    # ---- subscriptions ----

    @abstractmethod
    def create_subscription(self, *, provider_plan_id, interval, start_at=None,
                            notes) -> ProviderSubscription:
        """
        A new subscription on ``provider_plan_id``. ``interval`` is ours
        ("month" / "year"). ``start_at`` (aware datetime) delays the first
        charge, for a switch or a resume that begins when the current period
        ends; None starts on authorisation.
        """

    @abstractmethod
    def fetch_subscription(self, id) -> ProviderSubscription:
        """The provider's current view of one subscription."""

    @abstractmethod
    def cancel_subscription(self, id, *, at_period_end=True) -> ProviderSubscription:
        """Cancel, by default at the end of the paid period."""

    # ---- payments ----

    @abstractmethod
    def fetch_payment(self, id) -> ProviderPayment:
        """One payment."""

    @abstractmethod
    def capture_payment(self, id, *, amount, currency) -> ProviderPayment:
        """Capture an ``authorized`` payment for ``amount`` (the order's,
        from our row); the captured payment."""

    # ---- orders (one-time payments: credit packs) ----

    @abstractmethod
    def create_order(self, *, amount, currency, receipt, notes) -> ProviderOrder:
        """
        A new order for ``amount`` (minor units). ``receipt`` is OUR purchase
        id, which the provider repeats back; ``notes`` are plain strings.
        Payments on it are captured automatically.
        """

    @abstractmethod
    def fetch_order(self, id) -> ProviderOrder:
        """The provider's current view of one order."""

    @abstractmethod
    def fetch_order_payments(self, id) -> list:
        """Every payment made against one order (``ProviderPayment``s),
        failed ones included: how a paid order's payment is found."""

    # ---- signatures ----

    @abstractmethod
    def verify_checkout(self, *, provider_subscription_id, payment_id,
                        signature) -> bool:
        """
        Whether the provider's checkout really authorised this subscription.

        ``provider_subscription_id`` MUST come from our own stored row, never
        from what the browser sends back: a signature over an id the client
        chose proves nothing about ours.
        """

    @abstractmethod
    def verify_order_payment(self, *, order_id, payment_id, signature) -> bool:
        """
        Whether the provider's checkout really paid this order.

        ``order_id`` MUST come from our own stored purchase, never from what
        the browser sends back, for the same reason as ``verify_checkout``.
        """

    @abstractmethod
    def verify_webhook(self, raw_body: bytes, headers) -> bool:
        """Whether a webhook was signed by this account, over the raw bytes
        exactly as received."""

    @abstractmethod
    def parse_webhook(self, raw_body: bytes, headers) -> ProviderEvent:
        """A verified webhook as a ``ProviderEvent``."""

    # ---- the browser ----

    @abstractmethod
    def checkout_options(self, subscription, *, user, account_name,
                         description) -> dict:
        """
        What the client hands to the provider's own checkout for our
        ``Subscription`` row: public values only, never a secret.
        """

    @abstractmethod
    def order_checkout_options(self, order, *, user, account_name,
                               description) -> dict:
        """
        The same for an order (a ``ProviderOrder``, or one rebuilt from our
        stored purchase): public values only. ``order.receipt`` is our
        purchase id and goes into the checkout's notes.
        """
