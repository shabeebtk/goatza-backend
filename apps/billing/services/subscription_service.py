"""
Payments: checkout, confirm, cancel, switch and resume, and bringing our rows
in step with the provider (``apply_state``, ``record_payment``).

OUR ROW IS THE TRUTH FOR ACCESS; THE PROVIDER IS THE TRUTH FOR MONEY. Nothing
a browser or a webhook says is believed until it is verified: a checkout by
its signature over OUR stored provider id, a webhook by its signature over the
raw body, and the state itself by FETCHING the subscription from the provider
rather than trusting the order events arrived in (``apply_state``).

THE RULES THIS FILE HOLDS:

  * One access-giving subscription per account AND KIND (``Plan.kind``): a
    membership (Free / Pro) and a credits one (monthly boost credits) may be
    live side by side, and each follows these rules on its own. A second
    checkout of a kind is refused (409); a switch (membership only) or a
    resume is a NEW subscription that starts when the current period ends
    (Razorpay can't change a UPI / eMandate one in place).
  * A terminal state (cancelled, completed, expired) never goes back. halted →
    active is allowed: Razorpay does it when the customer pays.
  * Pro stays on while a renewal is retried (pending), goes when the retries
    run out (halted), and a cancel is at the end of the paid period.
  * For a club only ``billing.manage`` starts, changes or cancels; any member
    reads.
  * Each email goes out once, on the transition that earns it, after commit.

THE ACCOUNT ROW IS LOCKED (User or Organization, ``FOR NO KEY UPDATE``) around
every write that could make a second subscription, so two taps of "Go Pro"
queue and the second finds the first one's row. The provider's HTTP call runs
under that lock: it is what makes the second tap reuse the first checkout
instead of opening another, and ``no_key`` keeps the lock from blocking
anything that only references the account (a post, a message).

Every refusal is a ``BillingError`` (apps/billing/errors.py lists the codes).
Signals do the cache clear and the badge sync when a Subscription is saved.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import CREDITS, MEMBERSHIP
from apps.billing.entitlements import (
    ORGANIZATION,
    PERSON,
    Reader,
    account_for_actor,
)
from apps.billing.errors import BillingError
from apps.billing.models import (
    ACCESS_STATUSES,
    BillingSettings,
    Payment,
    Plan,
    PlanPrice,
    ReceiptCounter,
    Subscription,
    SubscriptionStatus,
)
from apps.billing.payments.base import ProviderError
from apps.billing.payments.registry import provider_for, provider_for_new
from apps.billing.selectors.catalog_selectors import get_account_rows
from apps.organization.models import Organization, OrganizationMember
from apps.organization.permissions import (
    DENIED_MESSAGES,
    OrgPermission,
    has_org_permission,
)

logger = logging.getLogger(__name__)

S = SubscriptionStatus

TERMINAL_STATUSES = frozenset({S.CANCELLED, S.COMPLETED, S.EXPIRED})
CANCELLABLE_STATUSES = (S.AUTHENTICATED, S.ACTIVE, S.PENDING)
SWITCHABLE_STATUSES = (S.AUTHENTICATED, S.ACTIVE)

# A checkout that was opened and not finished is reused for this long, so
# double taps and a second visit don't pile up rows (and provider objects).
REUSE_WINDOW = timedelta(hours=24)

CURRENCY = "INR"
INTERVALS = ("month", "year")
INTERVAL_WORDS = {"month": "Monthly", "year": "Yearly"}

# Plan.kind. Membership is what entitlements read; credits is autopay boost
# credits and never gives a plan, a feature or the badge.
KINDS = (MEMBERSHIP, CREDITS)

# ---------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------

CLOSED_MESSAGE = "Plans can't be bought just yet."
UNAVAILABLE_MESSAGE = (
    "Payments are paused for a moment. Please try again later."
)
INVALID_PLAN_MESSAGE = "That plan can't be bought."
INVALID_INTERVAL_MESSAGE = "Choose monthly or yearly."
NOTHING_TO_CANCEL_MESSAGE = "There's no paid plan to cancel."
NOTHING_TO_SWITCH_MESSAGE = (
    "There's nothing to switch. Your plan can be switched while it's active "
    "and not cancelled."
)
NOTHING_TO_RESUME_MESSAGE = "There's nothing to resume."
INVALID_SIGNATURE_MESSAGE = (
    "We couldn't confirm this payment. If money left your account, it comes "
    "back automatically."
)
NOT_FOUND_MESSAGE = "This checkout wasn't found."
CREDITS_CLOSED_MESSAGE = "Credits aren't available yet."
INVALID_KIND_MESSAGE = "Choose membership or credits."


def _wrong_audience_message(plan):
    if plan.audience == ORGANIZATION:
        return (
            f"{plan.name} is for clubs. Switch to your club's account to "
            f"buy it."
        )
    return (
        f"{plan.name} is for people. Switch to your personal account to buy it."
    )


def _closed():
    return BillingError("subscriptions_closed", CLOSED_MESSAGE, 403)


def _unavailable(message=UNAVAILABLE_MESSAGE):
    return BillingError("payments_unavailable", message, 503)


def _forbidden():
    return BillingError(
        "forbidden", DENIED_MESSAGES[OrgPermission.BILLING_MANAGE.value], 403
    )


# ---------------------------------------------------------------------
# Accounts, locks, permissions
# ---------------------------------------------------------------------

def account_fields(account) -> dict:
    if account.kind == PERSON:
        return {"user_id": account.id}
    return {"organization_id": account.id}


def can_manage(actor) -> bool:
    """A person manages their own plan; a club's needs ``billing.manage``."""
    if not actor.is_org:
        return True
    return has_org_permission(
        actor.organization_member, OrgPermission.BILLING_MANAGE
    )


def _require_manage(actor):
    if not can_manage(actor):
        raise _forbidden()


def _settings_row():
    return BillingSettings.objects.filter(pk=BillingSettings.SOLO_PK).first()


def _require_open():
    settings_row = _settings_row()
    if not (settings_row and settings_row.subscriptions_open):
        raise _closed()


def credits_closed():
    return BillingError("credits_closed", CREDITS_CLOSED_MESSAGE, 403)


def require_credits_open():
    """Packs and credits plans are sold only while ``credits_open`` is on."""
    settings_row = _settings_row()
    if not (settings_row and settings_row.credits_open):
        raise credits_closed()


def clean_kind(value, *, default=MEMBERSHIP):
    """
    A request's optional ``kind``: missing or blank → ``default``;
    "membership" or "credits" → itself; anything else → 400 ``invalid``.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, str) and value.strip().lower() in KINDS:
        return value.strip().lower()
    raise BillingError("invalid", INVALID_KIND_MESSAGE)


def paying_user(actor):
    """Who is going through checkout: the person, or the member acting."""
    if actor.is_org:
        return actor.organization_member.user
    return actor.user


def _lock(account, actor):
    """
    The account's own row, then — for a club — the acting member again: the
    Actor was loaded when the request began, and an owner demoted since must
    not finish a checkout.
    """
    model = User if account.kind == PERSON else Organization
    model.objects.select_for_update(no_key=True).filter(pk=account.id).first()

    if actor.is_org:
        member = OrganizationMember.objects.filter(
            pk=actor.organization_member.pk
        ).first()
        if not has_org_permission(member, OrgPermission.BILLING_MANAGE):
            raise _forbidden()


def account_name(account) -> str:
    """What checkout and receipts call the buyer."""
    obj = account.obj
    if account.kind == ORGANIZATION:
        obj = obj or Organization.objects.filter(pk=account.id).first()
        return obj.name if obj else ""
    obj = obj or User.objects.filter(pk=account.id).first()
    if obj is None:
        return ""
    profile = getattr(obj, "profile", None)
    return (getattr(profile, "name", "") or obj.username or "").strip()


# ---------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------

def current_subscription(account, now=None, kind=MEMBERSHIP):
    """
    The newest subscription of this ``kind`` (``Plan.kind``) that gives its
    plan now (``access_q``). Membership by default: that is the one that
    decides the account's plan.
    """
    return (
        Subscription.objects
        .filter(
            Subscription.access_q(now),
            plan__kind=kind,
            **account_fields(account),
        )
        .select_related("plan", "price")
        .order_by("-created_at", "-id")
        .first()
    )


def scheduled_subscription(account, now=None, kind=MEMBERSHIP):
    """One of this ``kind`` that is authorised and starts later: a switch or
    a resume."""
    now = now or timezone.now()
    return (
        Subscription.objects
        .filter(
            status__in=ACCESS_STATUSES,
            starts_at__gt=now,
            plan__kind=kind,
            **account_fields(account),
        )
        .select_related("plan")
        .order_by("-created_at", "-id")
        .first()
    )


def _is_flagged(row) -> bool:
    """Cancelled, or set to end when the paid period does."""
    return row.cancel_at_period_end or row.status == S.CANCELLED


def _has_successor(row) -> bool:
    """Another subscription is set to carry on after this one."""
    return Subscription.objects.filter(
        replaces=row, status__in=ACCESS_STATUSES
    ).exists()


def _active_price(plan, interval):
    if interval not in INTERVALS:
        raise BillingError("invalid_interval", INVALID_INTERVAL_MESSAGE)
    price = PlanPrice.objects.filter(
        plan=plan, interval=interval, currency=CURRENCY, is_active=True
    ).first()
    if price is None:
        word = "monthly" if interval == "month" else "yearly"
        raise BillingError(
            "invalid_interval", f"{plan.name} isn't sold {word} right now."
        )
    return price


def _reusable(account, price, *, replaces, starts_at, now):
    """A checkout for exactly this, opened in the last 24 hours and not
    finished: the same row and the same provider checkout again."""
    return (
        Subscription.objects
        .filter(
            status=S.CREATED,
            price=price,
            amount=price.amount,
            replaces=replaces,
            starts_at=starts_at,
            created_at__gte=now - REUSE_WINDOW,
            provider_subscription_id__isnull=False,
            **account_fields(account),
        )
        .order_by("-created_at", "-id")
        .first()
    )


def format_day(value, with_year=True) -> str:
    """'25 Nov 2027' (or '12 Jan') in IST."""
    from utils.transactional_emails import format_day as email_day

    return email_day(value, with_year=with_year)


# ---------------------------------------------------------------------
# Making a subscription at the provider
# ---------------------------------------------------------------------

def _configured(provider):
    if not provider.is_configured():
        raise _unavailable()
    return provider


def _create(provider, account, price, *, user, starts_at=None, replaces=None):
    """
    ``ensure_plan`` → ``create_subscription`` → our row. Our id goes into the
    provider's notes, so it is chosen before the call (UUIDv7 at construction)
    and the row is saved once the provider has answered.
    """
    provider_plan_id = provider.ensure_plan(price)
    row = Subscription(
        **account_fields(account),
        plan=price.plan,
        price=price,
        interval=price.interval,
        amount=price.amount,
        currency=price.currency,
        provider=provider.name,
        account=provider.account,
        provider_plan_id=provider_plan_id,
        status=S.CREATED,
        starts_at=starts_at,
        replaces=replaces,
        started_by=user,
    )
    remote = provider.create_subscription(
        provider_plan_id=provider_plan_id,
        interval=price.interval,
        start_at=starts_at,
        notes={
            "goatza_subscription_id": str(row.pk),
            "account_type": account.kind,
            "account_id": str(account.id),
        },
    )
    row.provider_subscription_id = remote.id
    if remote.status in S.values and remote.status not in TERMINAL_STATUSES:
        row.status = remote.status
    row.last_synced_at = timezone.now()
    row.save()
    logger.info(
        "[BILLING] subscription created | id=%s provider=%s:%s plan=%s "
        "interval=%s starts_at=%s replaces=%s",
        row.pk, row.provider, row.account, price.plan.key, price.interval,
        starts_at, replaces.pk if replaces else None,
    )
    return row


def _checkout(account, actor, price, *, starts_at=None, replaces=None,
              description=None):
    """
    Reuse an unfinished checkout for exactly this, or make a new one, and the
    options the browser hands to the provider's checkout. Runs under the
    account lock.
    """
    now = timezone.now()
    user = paying_user(actor)
    row = _reusable(
        account, price, replaces=replaces, starts_at=starts_at, now=now
    )
    try:
        if row is not None:
            provider = _configured(provider_for(row))
        else:
            provider = _configured(provider_for_new(account, CURRENCY))
            row = _create(
                provider, account, price,
                user=user, starts_at=starts_at, replaces=replaces,
            )
        options = provider.checkout_options(
            row,
            user=user,
            account_name=account_name(account),
            description=description or _description(price.plan, price.interval),
        )
    except ProviderError as exc:
        if exc.code == "not_configured":
            raise _unavailable()
        raise _unavailable(exc.message)
    return {"subscription_id": str(row.pk), "checkout": options}


def _description(plan, interval) -> str:
    return f"{plan.name} · {INTERVAL_WORDS.get(interval, interval)}"


# ---------------------------------------------------------------------
# Checkout and confirm
# ---------------------------------------------------------------------

def start_checkout(actor, plan_key, interval, kind=None):
    """
    ``{subscription_id, checkout}`` for a new subscription.

    The PLAN's kind decides which subscriptions the refusals look at: a
    membership checkout never minds a live credits subscription, nor the
    other way round. ``kind``, when the request named one, must match it. A
    credits plan also needs ``credits_open`` and is sold monthly only.
    """
    _require_open()
    _require_manage(actor)
    account = account_for_actor(actor)

    plan = Plan.objects.filter(key=str(plan_key or "").strip()).first()
    if (
        plan is None
        or not plan.is_public
        or plan.is_default
        or (kind is not None and plan.kind != kind)
    ):
        raise BillingError("invalid_plan", INVALID_PLAN_MESSAGE)
    if plan.audience != account.kind:
        raise BillingError("wrong_audience", _wrong_audience_message(plan))
    if plan.kind == CREDITS:
        require_credits_open()
        if interval != "month":
            raise BillingError(
                "invalid_interval", f"{plan.name} is sold monthly."
            )
    price = _active_price(plan, interval)

    with transaction.atomic():
        _lock(account, actor)
        current = current_subscription(account, kind=plan.kind)
        if current is not None:
            if current.plan_id == plan.id and current.interval == price.interval:
                raise BillingError(
                    "already_subscribed",
                    f"You're already on {plan.name}.",
                    409,
                )
            if _is_flagged(current):
                raise BillingError(
                    "use_resume",
                    f"{current.plan.name} is cancelled but still on. Resume "
                    f"it from Billing.",
                    409,
                )
            if plan.kind == CREDITS:
                # Credits plans have no switch (switch is membership only),
                # so another credits plan waits for this one to end.
                raise BillingError(
                    "already_subscribed",
                    f"You already get monthly credits with "
                    f"{current.plan.name}. Cancel it from Billing first; you "
                    f"can choose another once it ends.",
                    409,
                )
            raise BillingError(
                "use_switch",
                f"You're already on {current.plan.name}. Switch between "
                f"monthly and yearly from Billing.",
                409,
            )
        return _checkout(account, actor, price)


def _own_subscription(account, subscription_id):
    from utils.validations import is_valid_uuid

    if not subscription_id or not is_valid_uuid(str(subscription_id)):
        raise BillingError("not_found", NOT_FOUND_MESSAGE, 404)
    row = (
        Subscription.objects
        .filter(pk=subscription_id, **account_fields(account))
        .select_related("plan", "replaces")
        .first()
    )
    if row is None:
        raise BillingError("not_found", NOT_FOUND_MESSAGE, 404)
    return row


def confirm_checkout(actor, subscription_id, payment_id, signature):
    """
    The browser says checkout finished. Believed only by the signature, which
    is checked against OUR stored provider id — never the id checkout sent
    back. Then the state is FETCHED and applied. A repeat only re-syncs.
    """
    _require_manage(actor)
    account = account_for_actor(actor)
    row = _own_subscription(account, subscription_id)

    provider = provider_for(row)
    verified = bool(row.provider_subscription_id) and provider.verify_checkout(
        provider_subscription_id=row.provider_subscription_id,
        payment_id=payment_id,
        signature=signature,
    )
    if not verified:
        logger.warning(
            "[BILLING] checkout signature refused | subscription=%s "
            "provider=%s:%s",
            row.pk, row.provider, row.account,
        )
        raise BillingError("invalid_signature", INVALID_SIGNATURE_MESSAGE)

    try:
        remote = provider.fetch_subscription(row.provider_subscription_id)
    except ProviderError as exc:
        # The signature proved the checkout happened. The webhook or the
        # reconcile job brings the state; the client's result screen polls.
        logger.warning(
            "[BILLING] confirm could not fetch | subscription=%s code=%s",
            row.pk, exc.code,
        )
    else:
        row = apply_state(row, remote, source="confirm")

    finish_switch(row)
    return billing_summary(account, actor, kind=row.plan.kind)


def finish_switch(row):
    """
    A switch's new subscription is authorised: cancel the one it replaces at
    the end of its period, so the two never both charge. A resume's old one is
    already cancelled, so this does nothing for it. Safe to call again: a
    failure is logged and the reconcile job tries again.

    Membership only: a credits subscription has no switch, and the one a
    credits resume replaces is already cancelled.
    """
    if not row.replaces_id or row.status not in SWITCHABLE_STATUSES:
        return
    if row.plan.kind != MEMBERSHIP:
        return
    old = Subscription.objects.filter(pk=row.replaces_id).first()
    if (
        old is None
        or _is_flagged(old)
        or old.status not in CANCELLABLE_STATUSES
        or not old.provider_subscription_id
    ):
        return
    try:
        remote = provider_for(old).cancel_subscription(
            old.provider_subscription_id, at_period_end=True
        )
    except ProviderError as exc:
        logger.error(
            "[BILLING] switch could not cancel the old subscription | "
            "old=%s new=%s code=%s",
            old.pk, row.pk, exc.code,
        )
        return
    apply_state(old, remote, source="switch", mark_cancel=True)


# ---------------------------------------------------------------------
# Applying the provider's state
# ---------------------------------------------------------------------

def _ended_at(row, remote, status, now):
    if status == S.CANCELLED:
        # When it stops giving the plan: the end of the paid period.
        return row.current_period_end or remote.ended_at or now
    if status in (S.HALTED, S.COMPLETED, S.EXPIRED):
        return remote.ended_at or row.ended_at or now
    return None


def _account_closed(row) -> bool:
    """A person's subscription whose owner deleted their account (deactivated
    and waiting for the purge, or already purged). Never true for a club's."""
    user = row.user if row.user_id else None
    return (
        user is not None
        and user.deletion_requested_at is not None
        and not user.is_active
    )


def apply_state(subscription, remote, *, source, mark_cancel=False,
                notify=True):
    """
    Bring our row in step with ``remote`` (a ``ProviderSubscription`` just
    FETCHED), under the row's lock. Returns the saved row.

    * The status, periods, next charge, ended / cancelled times;
      ``last_synced_at`` stamped.
    * A terminal state never moves; halted → active does.
    * ``mark_cancel``: the cancel at period end we just asked the provider for.
    * Emails, once each, on the transition and after commit: → pending
      (payment failed, Pro stays), → halted (Pro ended), → cancelled while it
      still gives access (cancelled, Pro until the period end — not for a
      switch's old subscription, whose successor carries on).
    * ``notify=False`` sends none of those emails. Account closure
      (``services/account_closure.py``) passes it: a deleted account gets no
      "cancelled" and no "Pro ended", and a club whose payer was deleted gets
      its own wording of "cancelled" from the caller. A parameter rather than
      a check on the recipient, so the caller decides in one visible place
      (``billing_recipients`` already drops a deactivated person's address;
      this keeps the email from being queued at all).
    * A deleted person's cancelled subscription ends NOW (``_account_closed``):
      see the comment where it happens.
    """
    now = timezone.now()
    with transaction.atomic():
        row = (
            Subscription.objects
            .select_for_update(of=("self",))
            .select_related("plan", "user")
            .get(pk=subscription.pk)
        )
        before_status = row.status
        before_flagged = _is_flagged(row)
        before_access = row.gives_access(now)
        status = remote.status

        # A status we don't know, or a terminal one asked to move: nothing but
        # the sync stamp (and our own cancel flag) changes.
        refused = False
        if status not in S.values:
            logger.error(
                "[BILLING] unknown provider status refused | subscription=%s "
                "status=%s source=%s",
                row.pk, status, source,
            )
            refused = True
        elif before_status in TERMINAL_STATUSES and status != before_status:
            logger.warning(
                "[BILLING] terminal state kept | subscription=%s kept=%s "
                "provider_says=%s source=%s",
                row.pk, before_status, status, source,
            )
            refused = True

        if not refused:
            row.status = status
            if remote.current_start is not None:
                row.current_period_start = remote.current_start
            if remote.current_end is not None:
                row.current_period_end = remote.current_end
            row.next_charge_at = (
                remote.charge_at if status in ACCESS_STATUSES else None
            )
            ended = _ended_at(row, remote, status, now)
            if ended is not None:
                row.ended_at = ended
            if status == S.CANCELLED and row.cancelled_at is None:
                row.cancelled_at = now

        if mark_cancel and not row.cancel_at_period_end:
            row.cancel_at_period_end = True
            row.cancelled_at = row.cancelled_at or now
        if row.cancel_at_period_end:
            row.next_charge_at = None

        # A DELETED PERSON'S PRO ENDS NOW, with no refund. ``gives_access``
        # honours a cancelled row's paid time until ``current_period_end``,
        # and the provider keeps reporting the cycle's end after an immediate
        # cancel, so the period is closed here. Here and not only in
        # account_closure: a later ``subscription.cancelled`` webhook or an
        # admin sync applies the provider's period end again, and would hand
        # a deleted account its Pro back. The receipts keep their own period.
        if (
            row.status == S.CANCELLED
            and row.current_period_end is not None
            and row.current_period_end > now
            and _account_closed(row)
        ):
            logger.info(
                "[BILLING] deleted account: Pro ends now | subscription=%s "
                "period_end_was=%s source=%s",
                row.pk, row.current_period_end, source,
            )
            row.current_period_end = now
            row.ended_at = now
            row.next_charge_at = None

        row.last_synced_at = now
        row.save()

        emails = []
        if before_status != S.PENDING and row.status == S.PENDING:
            emails.append("payment_failed")
        if before_status != S.HALTED and row.status == S.HALTED:
            emails.append("pro_ended")
        if (
            not before_flagged
            and _is_flagged(row)
            and row.gives_access(now)
            and not _has_successor(row)
        ):
            emails.append("cancelled")

        if not notify:
            emails = [f"{name}:skipped" for name in emails]

        if before_status != row.status or emails:
            logger.info(
                "[BILLING] subscription state | id=%s %s → %s source=%s "
                "emails=%s",
                row.pk, before_status, row.status, source, emails or "-",
            )
        if emails and notify:
            _send_after_commit(row.pk, emails)

        # A MEMBERSHIP that starts giving access may bring Pro's monthly
        # credits: grant them now rather than at the next hourly run, so a
        # new Pro member sees them at once. The task holds every rule (credits
        # open, eligible, due) and is a no-op otherwise. Never for a credits
        # subscription: its credits come with each payment (record_payment).
        if (
            not before_access
            and row.gives_access(now)
            and row.plan.kind == MEMBERSHIP
        ):
            _grant_monthly_credits_after_commit(row)
    return row


def _grant_monthly_credits_after_commit(row):
    from apps.credits.tasks import grant_for_account
    from utils.background_jobs import enqueue

    kind, account_id = row.account_key
    enqueue(grant_for_account, args=(kind, str(account_id)))


def _send_after_commit(subscription_id, emails):
    def send():
        from utils import transactional_emails as mail

        row = (
            Subscription.objects
            .select_related("plan", "user", "organization")
            .filter(pk=subscription_id)
            .first()
        )
        if row is None:
            return
        senders = {
            "payment_failed": mail.send_billing_payment_failed_email,
            "pro_ended": mail.send_billing_pro_ended_email,
            "cancelled": mail.send_billing_cancelled_email,
        }
        for name in emails:
            senders[name](row)

    transaction.on_commit(send, robust=True)


# ---------------------------------------------------------------------
# Payments and receipts
# ---------------------------------------------------------------------

PAYMENT_STATUSES = {
    "captured": Payment.Status.CAPTURED,
    "failed": Payment.Status.FAILED,
    "refunded": Payment.Status.REFUNDED,
}


def _receipt_year(paid_at) -> int:
    from utils.transactional_emails import IST

    return paid_at.astimezone(IST).year


def record_payment(subscription, provider_payment):
    """
    Upsert one charge by ``provider_payment_id``. The FIRST time it is
    captured it gets its receipt number, the period it paid for, its
    description, and the receipt email (once). A failed one is kept with no
    receipt number. Returns the Payment, or None when it is not a charge we
    record:

    * not captured / failed / refunded yet (``authorized``, ``created``);
    * an amount other than the subscription's: the small authorisation
      charge a mandate takes for a subscription that starts later, which is
      refunded by the provider and is not a payment for the plan.
    """
    status = PAYMENT_STATUSES.get(provider_payment.status)
    if status is None or provider_payment.amount != subscription.amount:
        logger.info(
            "[BILLING] payment not recorded | payment=%s status=%s amount=%s "
            "subscription=%s",
            provider_payment.id, provider_payment.status,
            provider_payment.amount, subscription.pk,
        )
        return None

    now = timezone.now()
    with transaction.atomic():
        payment, created = (
            Payment.objects.select_for_update().get_or_create(
                provider_payment_id=provider_payment.id,
                defaults={
                    "user_id": subscription.user_id,
                    "organization_id": subscription.organization_id,
                    "subscription_id": subscription.pk,
                    "provider": subscription.provider,
                    "account": subscription.account,
                    "amount": provider_payment.amount,
                    "currency": provider_payment.currency or subscription.currency,
                    "status": status,
                    "method": provider_payment.method[:20],
                    "method_detail": provider_payment.method_detail[:80],
                },
            )
        )

        if not created:
            # A captured charge never goes back to failed; refunded is final.
            if payment.status == Payment.Status.FAILED or (
                payment.status == Payment.Status.CAPTURED
                and status == Payment.Status.REFUNDED
            ):
                payment.status = status
            if provider_payment.method_detail:
                payment.method = provider_payment.method[:20]
                payment.method_detail = provider_payment.method_detail[:80]

        first_capture = (
            payment.status == Payment.Status.CAPTURED
            and payment.receipt_number is None
        )
        if first_capture:
            fresh = (
                Subscription.objects.select_related("plan")
                .get(pk=subscription.pk)
            )
            payment.paid_at = provider_payment.created_at or now
            payment.receipt_number = ReceiptCounter.next_receipt_number(
                _receipt_year(payment.paid_at)
            )
            payment.period_start = fresh.current_period_start
            payment.period_end = fresh.current_period_end
            payment.description = _description(fresh.plan, fresh.interval)
        payment.save()

        if first_capture and fresh.plan.kind == CREDITS:
            _add_autopay_lot(fresh, payment)

        if first_capture:
            payment_id = payment.pk
            logger.info(
                "[BILLING] receipt | payment=%s receipt=%s subscription=%s",
                payment.provider_payment_id, payment.receipt_number,
                subscription.pk,
            )

            def send():
                from utils.transactional_emails import send_billing_receipt_email

                row = (
                    Payment.objects
                    .select_related("user", "organization", "subscription")
                    .filter(pk=payment_id)
                    .first()
                )
                if row is not None:
                    send_billing_receipt_email(row)

            transaction.on_commit(send, robust=True)
    return payment


def _add_autopay_lot(subscription, payment):
    """
    One paid month of a credits plan: ``plan.monthly_credits`` credits,
    lasting 12 months. ONCE PER PAYMENT: ``CreditLot.payment`` is unique and
    ``add_lot`` hands back the lot a payment already has, so a redelivered
    webhook, a reconcile and a confirm that all see this capture add one lot
    between them. Given whether or not ``credits_open`` is on now: the money
    was taken. (The mandate's small authorisation charge never gets here:
    ``record_payment`` skips a payment whose amount isn't the plan's.)
    """
    from apps.credits.models import CreditLot
    from apps.credits.services import credit_service

    credits = subscription.plan.monthly_credits or 0
    if credits < 1:
        logger.error(
            "[BILLING] credits plan without monthly_credits, no lot | "
            "subscription=%s plan=%s",
            subscription.pk, subscription.plan.key,
        )
        return
    kind, account_id = subscription.account_key
    from apps.billing.entitlements import Account

    credit_service.add_lot(
        Account(kind=kind, id=account_id),
        source=CreditLot.Source.AUTOPAY,
        credits=credits,
        expires_at=credit_service.purchased_expiry(),
        reason=f"Autopay · {credits:,} credits",
        payment=payment,
        subscription=subscription,
    )


# ---------------------------------------------------------------------
# Cancel, switch, resume
# ---------------------------------------------------------------------

def cancel(actor, kind=MEMBERSHIP):
    """
    Cancel this ``kind``'s subscription at the end of the paid period. A
    switch or resume waiting to start is cancelled too (now: it hasn't
    started), so nothing charges again. A repeat changes nothing.
    """
    _require_manage(actor)
    account = account_for_actor(actor)

    with transaction.atomic():
        _lock(account, actor)
        now = timezone.now()
        current = current_subscription(account, now, kind=kind)
        if current is None or current.status not in CANCELLABLE_STATUSES:
            raise BillingError("nothing_to_cancel", NOTHING_TO_CANCEL_MESSAGE, 409)
        scheduled = scheduled_subscription(account, now, kind=kind)
        if current.cancel_at_period_end and scheduled is None:
            return billing_summary(account, actor, kind=kind)

        try:
            if scheduled is not None and scheduled.provider_subscription_id:
                remote = provider_for(scheduled).cancel_subscription(
                    scheduled.provider_subscription_id, at_period_end=False
                )
                apply_state(scheduled, remote, source="cancel")

            if not current.cancel_at_period_end:
                remote = provider_for(current).cancel_subscription(
                    current.provider_subscription_id, at_period_end=True
                )
                apply_state(current, remote, source="cancel", mark_cancel=True)
            else:
                # Already ending; what carried it on is now gone, so this is
                # the moment Pro is really set to end.
                _send_after_commit(current.pk, ["cancelled"])
        except ProviderError as exc:
            raise _unavailable(
                UNAVAILABLE_MESSAGE if exc.code == "not_configured"
                else exc.message
            )

    return billing_summary(account, actor, kind=kind)


def switch(actor, interval, kind=MEMBERSHIP):
    """
    Monthly ↔ yearly: a NEW subscription at the other interval's price that
    starts when the current period ends. The current one is cancelled at
    period end only once the new one is authorised (``confirm_checkout``).

    Membership only: a credits plan is sold monthly, so there is nothing to
    switch to.
    """
    _require_manage(actor)
    if kind != MEMBERSHIP:
        raise BillingError("nothing_to_switch", NOTHING_TO_SWITCH_MESSAGE, 409)
    if interval not in INTERVALS:
        raise BillingError("invalid_interval", INVALID_INTERVAL_MESSAGE)
    account = account_for_actor(actor)

    with transaction.atomic():
        _lock(account, actor)
        now = timezone.now()
        current = current_subscription(account, now)
        if current is None or current.status not in SWITCHABLE_STATUSES:
            raise BillingError("nothing_to_switch", NOTHING_TO_SWITCH_MESSAGE, 409)
        if _is_flagged(current):
            raise BillingError(
                "use_resume",
                f"{current.plan.name} is cancelled. Resume it first.",
                409,
            )
        starts_at = current.current_period_end
        if (
            current.interval == interval
            or scheduled_subscription(account, now) is not None
            or starts_at is None
            or starts_at <= now
        ):
            raise BillingError("nothing_to_switch", NOTHING_TO_SWITCH_MESSAGE, 409)

        price = _active_price(current.plan, interval)
        return _checkout(
            account, actor, price,
            starts_at=starts_at,
            replaces=current,
            description=(
                f"{_description(price.plan, interval)}, from "
                f"{format_day(starts_at)}"
            ),
        )


def resume(actor, kind=MEMBERSHIP):
    """
    Undo a cancel of this ``kind``: a NEW subscription at the same price that
    starts when the current (cancelled) period ends.
    """
    _require_manage(actor)
    account = account_for_actor(actor)

    with transaction.atomic():
        _lock(account, actor)
        now = timezone.now()
        current = current_subscription(account, now, kind=kind)
        starts_at = current.current_period_end if current else None
        if (
            current is None
            or not _is_flagged(current)
            or scheduled_subscription(account, now, kind=kind) is not None
            or starts_at is None
            or starts_at <= now
        ):
            raise BillingError("nothing_to_resume", NOTHING_TO_RESUME_MESSAGE, 409)

        price = current.price
        if not price.is_active or price.currency != CURRENCY:
            price = _active_price(current.plan, current.interval)
        return _checkout(
            account, actor, price,
            starts_at=starts_at,
            replaces=current,
            description=(
                f"{_description(price.plan, price.interval)}, from "
                f"{format_day(starts_at)}"
            ),
        )


# ---------------------------------------------------------------------
# GET /billing/subscription
# ---------------------------------------------------------------------

def _money(price):
    if not price:
        return None
    return {"amount": price["amount"], "currency": price["currency"]}


def _latest_method_detail(account, subscription):
    captured = Payment.objects.filter(
        status=Payment.Status.CAPTURED, **account_fields(account)
    ).exclude(method_detail="")
    if subscription is not None:
        own = (
            captured.filter(subscription=subscription)
            .order_by("-paid_at", "-created_at").first()
        )
        if own is not None:
            return own.method_detail
    latest = captured.order_by("-paid_at", "-created_at").first()
    return latest.method_detail if latest else ""


def subscription_block(account, current):
    """The summary's ``subscription``: the current one, or None. Shared with
    the credits wallet (GET /billing/credits)."""
    if current is None:
        return None
    return {
        "id": str(current.pk),
        "plan_key": current.plan.key,
        "plan_name": current.plan.name,
        "interval": current.interval,
        "amount": current.amount,
        "currency": current.currency,
        "status": current.status,
        "in_grace": current.status == S.PENDING,
        "current_period_end": current.current_period_end,
        "next_charge_at": current.next_charge_at,
        "cancel_at_period_end": _is_flagged(current),
        "method_detail": _latest_method_detail(account, current),
    }


def scheduled_block(scheduled):
    """The summary's ``scheduled``: a switch or resume waiting, or None."""
    if scheduled is None:
        return None
    return {
        "id": str(scheduled.pk),
        "interval": scheduled.interval,
        "amount": scheduled.amount,
        "starts_at": scheduled.starts_at,
        "status": scheduled.status,
    }


def billing_summary(account, actor=None, kind=MEMBERSHIP) -> dict:
    """
    What the Billing page shows, read fresh from Postgres (it is shown right
    after a write, before any cache could have caught up).

    ``kind`` picks the subscription and scheduled blocks (``Plan.kind``).
    ``plan`` is always the account's plan (a membership). ``prices`` are the
    membership plan's for "membership", and the current credits plan's for
    "credits" (both null when there is none).
    """
    now = timezone.now()
    reader = Reader(
        account, rows=get_account_rows(account.kind, account.id, fresh=True)
    )
    plan = reader.plan_info()
    plan_snapshot, _ = reader.plan()
    current = current_subscription(account, now, kind=kind)
    scheduled = scheduled_subscription(account, now, kind=kind)
    if kind != MEMBERSHIP:
        plan_snapshot = (
            reader.catalog.plan_by_id(str(current.plan_id)) if current else None
        )

    return {
        "kind": kind,
        "plan": {"key": plan.key, "name": plan.name, "tier": plan.tier},
        "subscription": subscription_block(account, current),
        "scheduled": scheduled_block(scheduled),
        "can_manage": can_manage(actor) if actor is not None else False,
        "subscriptions_open": reader.catalog.subscriptions_open,
        "prices": {
            interval: _money(plan_snapshot.price(interval) if plan_snapshot else None)
            for interval in INTERVALS
        },
    }
