"""
What the wallet shows (GET /billing/credits) and its history — reads only.

ONE READ, CONSTANT QUERIES: the cached catalog (switches, credits plans and
their prices), the account's cached billing rows (for Pro's monthly credits),
then one query each for the lots, the packs, the credits subscription, a
scheduled one, its payment method and the monthly grant state — whatever the
number of lots or packs.
"""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.billing.catalog import CREDITS
from apps.billing.entitlements import Reader
from apps.billing.selectors.payment_selectors import decode_cursor, encode_cursor
from apps.billing.services import subscription_service as subscriptions
from apps.credits.models import (
    CreditGrantState,
    CreditPack,
    CreditTransaction,
)
from apps.credits.services import credit_service
from apps.credits.services.credit_jobs import MONTHLY_KEYS

EXPIRING_SOON = timedelta(days=30)
HISTORY_PAGE_SIZE = 20


def lot_payload(lot) -> dict:
    return {
        "id": str(lot.pk),
        "source": lot.source,
        "credits_total": lot.credits_total,
        "credits_remaining": lot.credits_remaining,
        "expires_at": lot.expires_at,
        "created_at": lot.created_at,
    }


def pack_payload(pack) -> dict:
    return {
        "key": pack.key,
        "name": pack.name,
        "credits": pack.credits,
        "bonus_credits": pack.bonus_credits,
        "total": pack.total,
        "amount": pack.amount,
        "currency": pack.currency,
        "highlight": pack.highlight,
    }


def _credits_plans(catalog, kind) -> list:
    """Active public credits plans of this audience with a monthly INR price."""
    plans = []
    for plan in catalog.plans:
        if plan.kind != CREDITS or not plan.is_public or plan.audience != kind:
            continue
        price = plan.price("month")
        if price is None:
            continue
        plans.append({
            "key": plan.key,
            "name": plan.name,
            "monthly_credits": plan.monthly_credits,
            "amount": price["amount"],
            "currency": price["currency"],
        })
    return plans


def _monthly(reader, account) -> dict | None:
    """Pro's monthly credits, when this account gets them."""
    feature = reader.feature(MONTHLY_KEYS[account.kind])
    credits, _ = reader.resolve(feature)
    if not credits:  # 0, or None ("no limit" is not a number of credits)
        return None
    state = CreditGrantState.objects.filter(
        **credit_service.account_fields(account)
    ).only("next_grant_at").first()
    return {
        "credits": credits,
        "next_grant_at": state.next_grant_at if state else None,
    }


def wallet(account, actor=None, now=None) -> dict:
    """
    ``{credits_open, boosts_open, can_manage, balance, expiring_soon, lots,
    packs, plans, subscription, scheduled, monthly}``. While credits are
    closed nothing is offered: no packs, no plans, no monthly credits.
    """
    now = now or timezone.now()
    reader = Reader(account)
    catalog = reader.catalog
    is_open = catalog.credits_open

    lots = list(credit_service.live_lots(account, now))
    soonest = lots[0] if lots else None

    packs, plans, monthly = [], [], None
    if is_open:
        packs = [
            pack_payload(pack)
            for pack in CreditPack.objects.filter(
                is_active=True,
                audience__in=(CreditPack.Audience.ANY, account.kind),
            ).order_by("sort_order", "key")
        ]
        plans = _credits_plans(catalog, account.kind)
        monthly = _monthly(reader, account)

    current = subscriptions.current_subscription(account, now, kind=CREDITS)
    scheduled = subscriptions.scheduled_subscription(account, now, kind=CREDITS)

    return {
        "credits_open": is_open,
        "boosts_open": catalog.boosts_open,
        "can_manage": subscriptions.can_manage(actor) if actor is not None else False,
        "balance": sum(lot.credits_remaining for lot in lots),
        "expiring_soon": (
            {"credits": soonest.credits_remaining, "expires_at": soonest.expires_at}
            if soonest is not None and soonest.expires_at <= now + EXPIRING_SOON
            else None
        ),
        "lots": [lot_payload(lot) for lot in lots],
        "packs": packs,
        "plans": plans,
        "subscription": subscriptions.subscription_block(account, current),
        "scheduled": subscriptions.scheduled_block(scheduled),
        "monthly": monthly,
    }


def transaction_row(txn) -> dict:
    return {
        "id": str(txn.pk),
        "kind": txn.kind,
        "amount": txn.amount,
        "balance_after": txn.balance_after,
        "reason": txn.reason,
        "created_at": txn.created_at,
    }


def history_page(account, cursor="") -> dict:
    """``{results, next_cursor}``: the ledger, 20 a page, newest first, by an
    opaque cursor over ``(created_at, id)`` (billing's payments cursor)."""
    rows = CreditTransaction.objects.filter(
        **credit_service.account_fields(account)
    )
    cursor = (cursor or "").strip()
    if cursor:
        created_at, txn_id = decode_cursor(cursor)
        rows = rows.filter(
            Q(created_at__lt=created_at) | Q(created_at=created_at, id__lt=txn_id)
        )
    page = list(rows.order_by("-created_at", "-id")[: HISTORY_PAGE_SIZE + 1])
    has_more = len(page) > HISTORY_PAGE_SIZE
    page = page[:HISTORY_PAGE_SIZE]
    return {
        "results": [transaction_row(txn) for txn in page],
        "next_cursor": encode_cursor(page[-1]) if has_more and page else None,
    }
