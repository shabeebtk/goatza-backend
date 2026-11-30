"""
The scheduled work behind credits. Each function is one job: a beat entry
(core/settings.py), a task (apps/credits/tasks.py) and a management command
for the Render Cron fallback all call it.

* ``expire`` — hourly at :35. Due lots → 0 (``credit_service.expire_due``),
  and purchases whose checkout was never finished.
* ``grant_monthly`` — hourly at :40. Pro's monthly credits.
* ``send_expiry_reminders`` — daily 10:15 IST.

All are SAFE TO RUN TWICE (each docstring says how), which is why their
tasks are ``acks_late=True``.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import ORGANIZATION, PERSON, FeatureKey
from apps.billing.entitlements import Account
from apps.billing.models import BillingSettings, FeatureOverride
from apps.billing.payments.base import ProviderError
from apps.credits.models import CreditGrantState, CreditLot, CreditPurchase
from apps.credits.services import credit_service, purchase_service
from apps.organization.models import Organization

logger = logging.getLogger(__name__)

P = CreditPurchase.Status

STALE_PURCHASE = timedelta(hours=24)
STALE_LIMIT = 200

MONTHLY_KEYS = {
    PERSON: FeatureKey.PERSON_MONTHLY_CREDITS,
    ORGANIZATION: FeatureKey.ORG_MONTHLY_CREDITS,
}
MONTHLY_REASON = "Pro · monthly credits"

REMINDER_WINDOW = timedelta(days=7)
REMINDER_MIN_CREDITS = 10
# Pro's monthly credits expire every month by design: never reminded.
REMINDED_SOURCES = (
    CreditLot.Source.PACK,
    CreditLot.Source.AUTOPAY,
    CreditLot.Source.GRANT,
)


def credits_open() -> bool:
    row = BillingSettings.objects.filter(pk=BillingSettings.SOLO_PK).first()
    return bool(row and row.credits_open)


# ---------------------------------------------------------------------
# Expiry (and stale purchases)
# ---------------------------------------------------------------------

def expire_stale_purchases(now=None, limit=STALE_LIMIT) -> dict:
    """
    ``created`` purchases older than 24 hours, oldest first, at most
    ``limit``: the order is fetched once; paid → ``complete_purchase`` with
    its captured payment; anything else → expired. A fetch that fails leaves
    the purchase for the next run.

    SAFE TO RUN TWICE: completing is idempotent, and the expiry is a
    conditional update from ``created``.
    """
    now = now or timezone.now()
    counts = {"completed": 0, "expired": 0, "provider_error": 0, "failed": 0}
    rows = list(
        CreditPurchase.objects
        .filter(status=P.CREATED, created_at__lt=now - STALE_PURCHASE)
        .order_by("created_at")[:limit]
    )
    for row in rows:
        try:
            outcome = _settle_stale(row)
        except ProviderError as exc:
            logger.warning(
                "[CREDITS] stale purchase could not fetch | purchase=%s "
                "code=%s",
                row.pk, exc.code,
            )
            outcome = "provider_error"
        except Exception:
            logger.exception(
                "[CREDITS] stale purchase failed | purchase=%s", row.pk
            )
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    if any(counts.values()):
        logger.info("[CREDITS] stale purchases | %s", counts)
    return counts


def _settle_stale(row):
    if row.provider_order_id:
        provider = purchase_service.provider_for_purchase(row)
        order = provider.fetch_order(row.provider_order_id)
        if order.status == "paid":
            payment = purchase_service.captured_payment_of_order(
                provider, row.provider_order_id
            )
            if payment is not None:
                done = purchase_service.complete_purchase(
                    row, payment, source="job:stale"
                )
                if done.status == P.PAID:
                    return "completed"
    changed = CreditPurchase.objects.filter(pk=row.pk, status=P.CREATED).update(
        status=P.EXPIRED, updated_at=timezone.now()
    )
    return "expired" if changed else "completed"


def expire(now=None) -> dict:
    """
    The hourly expiry job: every account's due lots
    (``credit_service.expire_due``), then stale purchases.

    SAFE TO RUN TWICE: an expired lot has nothing left to expire, and see
    ``expire_stale_purchases``.
    """
    now = now or timezone.now()
    return {
        "lots": credit_service.expire_due(now),
        "purchases": expire_stale_purchases(now),
    }


# ---------------------------------------------------------------------
# Pro's monthly credits
# ---------------------------------------------------------------------

def monthly_credits_for(account) -> int:
    """
    The Pro monthly credits this account gets, 0 for none:
    ``effective_limit`` of person.monthly_credits / org.monthly_credits.
    "No limit" is not a number of credits, so it is treated as none (and
    logged): the admin meant a number.
    """
    limit = entitlements.effective_limit(account, MONTHLY_KEYS[account.kind])
    if limit is None:
        logger.error(
            "[CREDITS] monthly credits set to 'no limit', none given | "
            "account=%s:%s",
            account.kind, account.id,
        )
        return 0
    return int(limit)


def grant_for_account(account, now=None) -> str:
    """
    One account's Pro monthly credits, if credits are open, it is eligible
    and they are due. Returns the outcome.

    SAFE TO RUN TWICE: under the account's lock, the grant state's
    ``next_grant_at`` is read and moved a month ahead in the same transaction
    as the lot, so a second run finds them not due.
    """
    now = now or timezone.now()
    if not credits_open():
        return "credits_closed"
    credits = monthly_credits_for(account)
    if credits < 1:
        return "not_eligible"

    with transaction.atomic():
        credit_service.lock_account(account)
        state, _ = CreditGrantState.objects.select_for_update().get_or_create(
            **credit_service.account_fields(account)
        )
        if state.next_grant_at is not None and state.next_grant_at > now:
            return "not_due"
        expires_at = credit_service.add_months(now, 1)
        lot, _ = credit_service.add_lot(
            account,
            source=CreditLot.Source.PRO_MONTHLY,
            credits=credits,
            expires_at=expires_at,
            reason=MONTHLY_REASON,
            now=now,
        )
        state.next_grant_at = expires_at
        state.last_grant_at = now
        state.last_amount = credits
        state.last_lot = lot
        state.save()
    return "granted"


def _monthly_candidates(kind) -> list:
    """
    Who could get Pro's monthly credits: accounts with the Pro badge, plus
    accounts with an override on the key.

    ONLY THOSE TWO GROUPS ARE ASKED (the trial alerts' pattern). A Reader per
    account is a few cached reads, fine for one and far too slow for every
    account. The feature defaults to 0, so it is above 0 only through a plan
    (every plan that includes it gives the badge too, which is what
    ``is_pro`` caches) or through a FeatureOverride. ``effective_limit``
    still decides for each of them.
    """
    model = User if kind == PERSON else Organization
    column = "user_id" if kind == PERSON else "organization_id"
    ids = set(model.objects.filter(is_pro=True).values_list("pk", flat=True))
    ids.update(
        FeatureOverride.objects
        .filter(
            FeatureOverride.active_q(),
            feature__key=str(MONTHLY_KEYS[kind]),
            **{f"{column}__isnull": False},
        )
        .values_list(column, flat=True)
    )
    return sorted(ids)


def grant_monthly(now=None) -> dict:
    """
    The hourly Pro monthly credits job. Only while ``credits_open`` is on.
    Returns counts by outcome. One account's failure is logged and the run
    carries on.

    SAFE TO RUN TWICE: see ``grant_for_account``.
    """
    now = now or timezone.now()
    if not credits_open():
        return {"credits_closed": 1}

    counts = {}
    for kind in (PERSON, ORGANIZATION):
        for account_id in _monthly_candidates(kind):
            account = Account(kind=kind, id=account_id)
            try:
                outcome = grant_for_account(account, now)
            except Exception:
                logger.exception(
                    "[CREDITS] monthly grant failed | account=%s:%s",
                    kind, account_id,
                )
                outcome = "failed"
            counts[outcome] = counts.get(outcome, 0) + 1
    if counts.get("granted") or counts.get("failed"):
        logger.info("[CREDITS] monthly grants | %s", counts)
    return counts


# ---------------------------------------------------------------------
# "Your credits expire soon"
# ---------------------------------------------------------------------

def send_expiry_reminders(now=None) -> int:
    """
    One email per account whose bought or given credits (a pack, autopay, a
    grant — never Pro's monthly ones) expire within 7 days, for lots with at
    least 10 left that were never reminded. Only while ``credits_open`` is on.
    Returns how many emails went out.

    SAFE TO RUN TWICE: each lot is CLAIMED first (``reminded_at``, a
    conditional update), and an account is mailed only for the lots its run
    claimed.
    """
    from utils.transactional_emails import send_credits_expiring_email

    now = now or timezone.now()
    if not credits_open():
        return 0

    due = list(
        CreditLot.objects
        .filter(
            source__in=REMINDED_SOURCES,
            credits_remaining__gte=REMINDER_MIN_CREDITS,
            expires_at__gt=now,
            expires_at__lte=now + REMINDER_WINDOW,
            reminded_at__isnull=True,
        )
        .order_by("expires_at", "created_at")
    )
    claimed = credit_service.claim_reminders([lot.pk for lot in due], now)

    by_account = {}
    for lot in due:
        if lot.pk in claimed:
            by_account.setdefault(lot.account_key, []).append(lot)

    sent = 0
    for (kind, account_id), lots in by_account.items():
        owner = lots[0]
        try:
            send_credits_expiring_email(owner, lots)
            sent += 1
        except Exception:
            logger.exception(
                "[CREDITS] expiry reminder failed | account=%s:%s",
                kind, account_id,
            )
    if sent:
        logger.info("[CREDITS] expiry reminders | sent=%s", sent)
    return sent
