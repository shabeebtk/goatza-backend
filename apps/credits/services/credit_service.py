"""
THE ONLY WRITER of credit lots and the ledger.

Every write runs in one transaction that first LOCKS THE ACCOUNT ROW (User or
Organization, ``FOR NO KEY UPDATE``: the same lock billing's checkout takes),
so two spends at once queue and neither sees credits the other took. Then:

  1. what has expired by ``now`` is swept for this account
     (``_expire_locked``: one "expire" row), so every ``balance_after`` is the
     balance a person could really spend;
  2. the write itself: one lot and/or one ledger row.

The functions:

  * ``balance(account, now)`` — the unexpired lots' ``credits_remaining``,
    one aggregate. Reads, never locks.
  * ``add_lot`` — credits arrive (a pack, autopay, Pro's monthly, a grant).
  * ``spend`` — take credits, SOONEST EXPIRY FIRST (ties by arrival), all or
    nothing: too few → ``InsufficientCredits`` and nothing is taken (4B).
  * ``refund`` — give a spend back into the SAME lots it took from (4B).
  * ``expire_due`` — the hourly job: every account's due lots.
  * ``reverse_lot`` — take back what is left of a lot (a refunded duplicate
    charge). Credits already spent are not taken back.

THE INVARIANT: after ``expire_due(now)``, the sum of an account's
transaction amounts == ``balance(account, now)`` == the sum of its lots'
``credits_remaining``. Every function here keeps it, because each change to a
lot writes a ledger row of exactly that size.

Credits have no cash value: nothing here moves money, and nothing refunds a
payment.
"""

import logging

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.billing.entitlements import Account
from apps.credits.errors import InsufficientCredits
from apps.credits.models import CreditLot, CreditTransaction
from apps.organization.models import Organization

logger = logging.getLogger(__name__)

Kind = CreditTransaction.Kind
Source = CreditLot.Source

EXPIRED_REASON = "Expired"


# ---------------------------------------------------------------------
# Accounts, time, the lock
# ---------------------------------------------------------------------

def add_months(when, months):
    """``when`` plus whole calendar months (31 Jan + 1 → 28/29 Feb)."""
    return when + relativedelta(months=months)


def purchased_expiry(now=None):
    """When credits that were paid for expire: 12 months from arrival
    (``CREDITS_PURCHASED_EXPIRY_MONTHS``)."""
    return add_months(
        now or timezone.now(), settings.CREDITS_PURCHASED_EXPIRY_MONTHS
    )


def account_fields(account) -> dict:
    if account.kind == PERSON:
        return {"user_id": account.id}
    return {"organization_id": account.id}


def account_of(row) -> Account:
    """The account a lot, a ledger row or a purchase belongs to."""
    if row.user_id:
        return Account(kind=PERSON, id=row.user_id)
    return Account(kind=ORGANIZATION, id=row.organization_id)


def lock_account(account):
    """
    The account's own row, ``FOR NO KEY UPDATE``: every credits write for one
    account queues behind it, and nothing that merely references the account
    (a post, a message) is blocked. Only inside a transaction.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("lock_account must run inside a transaction.")
    model = User if account.kind == PERSON else Organization
    model.objects.select_for_update(no_key=True).filter(pk=account.id).first()


def _whole(value, what):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{what} must be a whole number of 1 or more.")
    return value


# ---------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------

def live_lots(account, now=None):
    """Unexpired lots with something left, soonest expiry first."""
    now = now or timezone.now()
    return (
        CreditLot.objects
        .filter(credits_remaining__gt=0, expires_at__gt=now, **account_fields(account))
        .order_by("expires_at", "created_at", "id")
    )


def balance(account, now=None) -> int:
    """What the account can spend at ``now``. One aggregate."""
    now = now or timezone.now()
    return CreditLot.objects.filter(
        credits_remaining__gt=0, expires_at__gt=now, **account_fields(account)
    ).aggregate(total=Coalesce(Sum("credits_remaining"), 0))["total"]


def ledger_total(account) -> int:
    """The sum of every ledger amount: equals ``balance`` once the account's
    due lots are expired (the invariant)."""
    return CreditTransaction.objects.filter(
        **account_fields(account)
    ).aggregate(total=Coalesce(Sum("amount"), 0))["total"]


# ---------------------------------------------------------------------
# Writing the ledger
# ---------------------------------------------------------------------

def _write(account, *, kind, amount, reason, allocations, now, ref_type="",
           ref_id="", created_by=None, refund_of=None):
    """One ledger row, its ``balance_after`` read from the lots just
    changed. Called under the account's lock only."""
    return CreditTransaction.objects.create(
        **account_fields(account),
        kind=kind,
        amount=amount,
        balance_after=balance(account, now),
        reason=str(reason or "")[:120],
        ref_type=str(ref_type or "")[:32],
        ref_id=str(ref_id or "")[:64],
        allocations=allocations,
        refund_of=refund_of,
        created_by=created_by,
        created_at=now,
    )


def _expire_locked(account, now):
    """
    Every lot of this account with something left whose time has come → 0,
    and ONE "expire" row for them all. None when nothing was due. Called
    under the account's lock only.
    """
    due = list(
        CreditLot.objects
        .select_for_update()
        .filter(
            credits_remaining__gt=0,
            expires_at__lte=now,
            **account_fields(account),
        )
        .order_by("expires_at", "created_at", "id")
    )
    if not due:
        return None
    allocations = [
        {"lot_id": str(lot.pk), "amount": lot.credits_remaining} for lot in due
    ]
    total = sum(lot.credits_remaining for lot in due)
    CreditLot.objects.filter(pk__in=[lot.pk for lot in due]).update(
        credits_remaining=0
    )
    return _write(
        account, kind=Kind.EXPIRE, amount=-total, reason=EXPIRED_REASON,
        allocations=allocations, now=now,
    )


# ---------------------------------------------------------------------
# Credits arrive
# ---------------------------------------------------------------------

def add_lot(account, *, source, credits, expires_at, reason, purchase=None,
            payment=None, subscription=None, note="", created_by=None,
            now=None):
    """
    ``(lot, txn)``: credits arrive as one lot, with one "credit" row for the
    whole amount.

    ONCE PER PAYMENT AND PER PURCHASE. ``CreditLot.payment`` and
    ``.purchase`` are unique; when a lot for either already exists (a
    redelivered webhook, a repeated confirm), that lot comes back with
    ``txn`` None and nothing is written. Checked under the account's lock, so
    two at once cannot both add.
    """
    now = now or timezone.now()
    if source not in Source.values:
        raise ValueError(f"Unknown credits source: {source!r}.")
    _whole(credits, "Credits")
    if expires_at is None or expires_at <= now:
        raise ValueError("Credits must expire after they arrive.")

    with transaction.atomic():
        lock_account(account)
        existing = None
        if payment is not None:
            existing = CreditLot.objects.filter(payment=payment).first()
        if existing is None and purchase is not None:
            existing = CreditLot.objects.filter(purchase=purchase).first()
        if existing is not None:
            return existing, None

        _expire_locked(account, now)
        lot = CreditLot.objects.create(
            **account_fields(account),
            source=source,
            credits_total=credits,
            credits_remaining=credits,
            expires_at=expires_at,
            created_at=now,
            purchase=purchase,
            payment=payment,
            subscription=subscription,
            note=str(note or "")[:200],
        )
        txn = _write(
            account, kind=Kind.CREDIT, amount=credits, reason=reason,
            allocations=[{"lot_id": str(lot.pk), "amount": credits}],
            now=now, created_by=created_by,
        )
    logger.info(
        "[CREDITS] lot added | account=%s:%s lot=%s source=%s credits=%s "
        "expires_at=%s",
        account.kind, account.id, lot.pk, source, credits, expires_at,
    )
    return lot, txn


# ---------------------------------------------------------------------
# Credits leave
# ---------------------------------------------------------------------

def spend(account, amount, *, reason, ref_type, ref_id, created_by=None,
          now=None):
    """
    Take ``amount`` credits, soonest-expiring lot first (ties: the earliest
    arrival), and write one "debit" with the lots it took from. Too few →
    ``InsufficientCredits`` (``balance``, ``needed``) and NOTHING is taken.
    """
    now = now or timezone.now()
    _whole(amount, "A spend")

    with transaction.atomic():
        lock_account(account)
        _expire_locked(account, now)
        lots = list(live_lots(account, now).select_for_update())
        available = sum(lot.credits_remaining for lot in lots)
        if available < amount:
            raise InsufficientCredits(balance=available, needed=amount)

        left, allocations = amount, []
        for lot in lots:
            take = min(left, lot.credits_remaining)
            lot.credits_remaining -= take
            lot.save(update_fields=["credits_remaining"])
            allocations.append({"lot_id": str(lot.pk), "amount": take})
            left -= take
            if not left:
                break

        txn = _write(
            account, kind=Kind.DEBIT, amount=-amount, reason=reason,
            allocations=allocations, now=now, ref_type=ref_type,
            ref_id=ref_id, created_by=created_by,
        )
    logger.info(
        "[CREDITS] spent | account=%s:%s txn=%s amount=%s ref=%s:%s",
        account.kind, account.id, txn.pk, amount, ref_type, ref_id,
    )
    return txn


def refund(debit_txn, amount=None, *, reason, now=None):
    """
    Give up to ``amount`` of a spend back (default: all of it, less what was
    refunded already) into the SAME lots it took from, latest-expiring first
    (the most useful to get back). Never into a lot that has expired or was
    reversed, never above a lot's ``credits_total``, never more to a lot than
    the spend took from it.

    What can't go back is lost: the returned "refund" row's ``amount`` is
    what was restored, and None means nothing could be.

    A spend can't be refunded beyond itself: what was refunded already is the
    sum of the refunds that point at it (``refund_of``), so the ledger is
    never updated to track it.
    """
    now = now or timezone.now()
    account = account_of(debit_txn)

    with transaction.atomic():
        lock_account(account)
        _expire_locked(account, now)
        debit = CreditTransaction.objects.get(pk=debit_txn.pk)
        if debit.kind != Kind.DEBIT:
            raise ValueError("Only a spend can be refunded.")

        refunds = list(debit.refunds.all())
        refundable = -debit.amount - sum(row.amount for row in refunds)
        want = refundable if amount is None else min(_whole(amount, "A refund"), refundable)
        if want <= 0:
            return None

        given_back = {}
        for row in refunds:
            for part in row.allocations:
                given_back[part["lot_id"]] = (
                    given_back.get(part["lot_id"], 0) + part["amount"]
                )
        owed = [
            (part["lot_id"], part["amount"] - given_back.get(part["lot_id"], 0))
            for part in debit.allocations
        ]
        lots = {
            str(lot.pk): lot
            for lot in CreditLot.objects.select_for_update().filter(
                pk__in=[lot_id for lot_id, _ in owed],
                **account_fields(account),
            )
        }

        restored, allocations = 0, []
        for lot_id, still_owed in reversed(owed):  # latest expiry first
            if restored >= want:
                break
            lot = lots.get(lot_id)
            if (
                lot is None
                or still_owed <= 0
                or lot.expires_at <= now
                or lot.reversed_at is not None
            ):
                continue
            room = lot.credits_total - lot.credits_remaining
            put = min(still_owed, room, want - restored)
            if put <= 0:
                continue
            lot.credits_remaining += put
            lot.save(update_fields=["credits_remaining"])
            allocations.append({"lot_id": lot_id, "amount": put})
            restored += put

        if not restored:
            logger.info(
                "[CREDITS] refund restored nothing | account=%s:%s debit=%s "
                "asked=%s",
                account.kind, account.id, debit.pk, want,
            )
            return None

        txn = _write(
            account, kind=Kind.REFUND, amount=restored, reason=reason,
            allocations=allocations, now=now, ref_type=debit.ref_type,
            ref_id=debit.ref_id, refund_of=debit,
        )
    logger.info(
        "[CREDITS] refunded | account=%s:%s debit=%s asked=%s restored=%s",
        account.kind, account.id, debit.pk, want, restored,
    )
    return txn


def expire_due(now=None, batch=500) -> dict:
    """
    The hourly job: for every account with a lot whose time has come, under
    that account's lock, those lots → 0 and one "expire" row (per account
    per run). ``batch`` accounts are read at a time. Returns counts.

    SAFE TO RUN TWICE: an expired lot has nothing left, so a second run
    finds nothing; one account's failure is logged and the run carries on.
    """
    now = now or timezone.now()
    counts = {"accounts": 0, "lots": 0, "credits": 0, "failed": 0}
    seen = set()

    while True:
        keys = [
            key for key in (
                CreditLot.objects
                .filter(credits_remaining__gt=0, expires_at__lte=now)
                .order_by("user_id", "organization_id")
                .values_list("user_id", "organization_id")
                .distinct()[:batch]
            )
            if key not in seen
        ]
        if not keys:
            break

        for user_id, organization_id in keys:
            seen.add((user_id, organization_id))
            account = (
                Account(kind=PERSON, id=user_id) if user_id
                else Account(kind=ORGANIZATION, id=organization_id)
            )
            try:
                with transaction.atomic():
                    lock_account(account)
                    txn = _expire_locked(account, now)
            except Exception:
                counts["failed"] += 1
                logger.exception(
                    "[CREDITS] expiry failed | account=%s:%s",
                    account.kind, account.id,
                )
                continue
            if txn is not None:
                counts["accounts"] += 1
                counts["lots"] += len(txn.allocations)
                counts["credits"] += -txn.amount

    if counts["accounts"] or counts["failed"]:
        logger.info("[CREDITS] expired | %s", counts)
    return counts


def claim_reminders(lot_ids, now=None) -> set:
    """
    Stamp ``reminded_at`` on the lots of ``lot_ids`` that have none, one
    conditional update each, and return the ids THIS call stamped: the
    expiry reminder mails only those, so two runs never mail the same lot.
    Touches no credits, so no lock and no ledger row.
    """
    now = now or timezone.now()
    claimed = set()
    for lot_id in lot_ids:
        if CreditLot.objects.filter(
            pk=lot_id, reminded_at__isnull=True
        ).update(reminded_at=now):
            claimed.add(lot_id)
    return claimed


def reverse_lot(lot, *, reason, by=None, now=None):
    """
    Take back what is left of one lot ("reversal"), for a duplicate charge
    whose money was refunded from the provider's dashboard. Credits already
    spent from it are not taken back. Stamps ``reversed_at`` (a later refund
    of a spend never puts credits back into it). Returns the row, or None
    when nothing was left (or it was reversed already).
    """
    now = now or timezone.now()
    account = account_of(lot)

    with transaction.atomic():
        lock_account(account)
        _expire_locked(account, now)
        lot = CreditLot.objects.select_for_update().get(pk=lot.pk)
        if lot.reversed_at is not None:
            return None
        left = lot.credits_remaining
        lot.credits_remaining = 0
        lot.reversed_at = now
        lot.save(update_fields=["credits_remaining", "reversed_at"])
        if not left:
            return None
        txn = _write(
            account, kind=Kind.REVERSAL, amount=-left, reason=reason,
            allocations=[{"lot_id": str(lot.pk), "amount": left}],
            now=now, created_by=by,
        )
    logger.info(
        "[CREDITS] lot reversed | account=%s:%s lot=%s credits=%s",
        account.kind, account.id, lot.pk, left,
    )
    return txn
