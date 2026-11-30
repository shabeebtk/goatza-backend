"""
Starting, cancelling, stopping and ending boosts. THE ONLY WRITER of Boost
rows; credits move only through ``credit_service`` (spend, refund).

THE LOCKS. Every write takes the PAYING ACCOUNT's row first
(``credit_service.lock_account``: User or Organization, FOR NO KEY UPDATE), then
the target's row, then the boost's. The same order everywhere, so two writes
never deadlock; and the account lock is what queues a double tap.

  * ``start`` — eligibility (ownership + the target now), the audience, the
    price (``BoostPrice``), then in ONE transaction: the spend (a "debit" with
    ref "boost" / the boost's id) and the boost. At most one active boost per
    target is a partial unique constraint: a second insert raises
    IntegrityError, answered 409 ``already_boosted``, and the spend rolls back
    with it. ``InsufficientCredits`` passes through (400
    ``not_enough_credits``, with ``balance`` and ``needed``).
  * ``cancel`` — the paying account stops its own active boost. Unused WHOLE
    days come back (``refund_amount``) through ``credit_service.refund``, into
    the lots the spend took from; credits from a lot that expired meanwhile
    are lost, so ``refunded_credits`` is what really came back.
  * ``stop`` — the lifecycle job (``target_unavailable``) or the admin: the
    same refund, or the whole price with ``refund_all``.
  * ``end_due`` — active boosts past ``ends_at`` → ended. No refund.

THE REFUND RULE: whole days left = floor((ends_at − now) / 1 day), at most
``days``; amount = floor(credits × whole days left / days). A boost stopped in
its last day refunds nothing.
"""

import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing.entitlements import account_for_actor
from apps.billing.models import BillingSettings
from apps.boosts import errors
from apps.boosts.models import BOOST_DAYS, TARGET_FIELDS, Boost, BoostPrice, TargetType
from apps.boosts.services import audience as audiences
from apps.boosts.services import eligibility
from apps.credits.services import credit_service
from apps.organization.models import OrganizationMember
from apps.organization.permissions import OrgPermission, has_org_permission

logger = logging.getLogger(__name__)

DAY = timedelta(days=1)

TYPE_WORDS = {
    TargetType.TRIAL: "Trial",
    TargetType.POST: "Post",
    TargetType.PAGE: "Page",
    TargetType.PROFILE: "Profile",
}
INVALID_TYPE_MESSAGE = "Choose what to boost: a trial, a post, a page or a profile."
POST_TITLE_LENGTH = 80


# ---------------------------------------------------------------------
# Switches and permissions
# ---------------------------------------------------------------------

def boosts_open() -> bool:
    row = BillingSettings.objects.filter(pk=BillingSettings.SOLO_PK).first()
    return bool(row and row.boosts_open)


def require_open():
    if not boosts_open():
        raise errors.boosts_closed()


def can_manage(actor) -> bool:
    """A person boosts their own; a club's boosts need ``billing.manage``."""
    if not actor.is_org:
        return True
    return has_org_permission(actor.organization_member, OrgPermission.BILLING_MANAGE)


def require_manage(actor):
    if not can_manage(actor):
        raise errors.forbidden()


def _manager_after_lock(actor):
    """The acting member again, read after the lock: an owner demoted since
    the request began must not finish a boost."""
    if not actor.is_org:
        return
    member = OrganizationMember.objects.filter(pk=actor.organization_member.pk).first()
    if not has_org_permission(member, OrgPermission.BILLING_MANAGE):
        raise errors.forbidden()


def paying_user(actor):
    return actor.organization_member.user if actor.is_org else actor.user


def check_type(target_type):
    if target_type not in TargetType.values:
        raise errors.invalid(INVALID_TYPE_MESSAGE)
    return target_type


def parse_days(days):
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise errors.invalid_days()
    if days not in BOOST_DAYS:
        raise errors.invalid_days()
    return days


# ---------------------------------------------------------------------
# Prices and words
# ---------------------------------------------------------------------

def prices() -> dict:
    """``{type: {"3": n, "7": n, "14": n}}``, active prices only."""
    table = {kind: {} for kind in TargetType.values}
    for kind, days, credits in BoostPrice.objects.filter(is_active=True).values_list(
        "target_type", "days", "credits"
    ):
        table.setdefault(kind, {})[str(days)] = credits
    return table


def price_of(target_type, days) -> int:
    row = BoostPrice.objects.filter(
        target_type=target_type, days=days, is_active=True
    ).first()
    if row is None:
        raise errors.invalid_days()
    return row.credits


def title_of(target_type, target) -> str:
    """What a boost is of, as lists and notifications name it (≤ 140)."""
    if target_type == TargetType.TRIAL:
        text = target.title
    elif target_type == TargetType.POST:
        content = " ".join((target.content or "").split())
        if len(content) > POST_TITLE_LENGTH:
            content = content[: POST_TITLE_LENGTH - 1].rstrip() + "…"
        text = content or "A post"
    elif target_type == TargetType.PAGE:
        text = target.name
    else:
        profile = getattr(target, "profile", None)
        text = (getattr(profile, "name", "") or target.username or "A profile")
    return (text or "")[:140]


# ---------------------------------------------------------------------
# Preparing (shared by start and the estimate)
# ---------------------------------------------------------------------

def prepare(actor, *, target_type, target_id, radius_km=None, same_sport=None,
            who=None, now=None):
    """
    ``(target, audience)`` for a boost the actor wants to start, or the
    refusal: ``invalid`` (options), ``not_eligible`` (ownership or the
    target now), ``no_location``.
    """
    now = now or timezone.now()
    check_type(target_type)
    radius, same, chosen = audiences.parse_options(
        target_type, radius_km=radius_km, same_sport=same_sport, who=who
    )
    target = eligibility.load_target(target_type, target_id)
    verdict = eligibility.check(actor, target_type, target, now)
    if not verdict.ok:
        raise errors.not_eligible(verdict.reason)
    audience = audiences.build(
        target_type, target, radius_km=radius, same_sport=same, who=chosen, now=now
    )
    return target, audience


def _lock_target(target_type, target):
    type(target).objects.select_for_update(no_key=True).filter(pk=target.pk).first()


def _active_boost_of(target_type, target):
    return Boost.objects.filter(
        status=Boost.Status.ACTIVE, **{TARGET_FIELDS[target_type]: target}
    ).first()


def active_boost_for(target_type, target):
    return _active_boost_of(target_type, target)


# ---------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------

def start(actor, *, target_type, target_id, days, radius_km=None,
          same_sport=None, who=None, now=None) -> Boost:
    """A new active boost, paid for now. See the module docstring."""
    now = now or timezone.now()
    require_open()
    check_type(target_type)
    require_manage(actor)
    days = parse_days(days)
    target, audience = prepare(
        actor, target_type=target_type, target_id=target_id,
        radius_km=radius_km, same_sport=same_sport, who=who, now=now,
    )
    credits = price_of(target_type, days)
    owner_key = eligibility.owner_of(target_type, target)
    # Outside the lock: the estimate reads many rows and decides nothing.
    people = audiences.estimate(target_type, target, audience, owner_key=owner_key, now=now)

    account = account_for_actor(actor)
    user = paying_user(actor)
    with transaction.atomic():
        credit_service.lock_account(account)
        _manager_after_lock(actor)
        _lock_target(target_type, target)
        if _active_boost_of(target_type, target) is not None:
            raise errors.already_boosted()

        boost = Boost(
            **credit_service.account_fields(account),
            created_by=user,
            target_type=target_type,
            **{TARGET_FIELDS[target_type]: target},
            days=days,
            credits=credits,
            audience=audience.as_json(),
            title=title_of(target_type, target),
            status=Boost.Status.ACTIVE,
            starts_at=now,
            ends_at=now + days * DAY,
            audience_estimate=people,
        )
        # Our id is chosen at construction (UUIDv7), so the debit names it.
        boost.debit = credit_service.spend(
            account,
            credits,
            reason=f"Boost · {TYPE_WORDS[target_type]} · {days} days",
            ref_type="boost",
            ref_id=str(boost.pk),
            created_by=user,
            now=now,
        )
        try:
            with transaction.atomic():
                boost.save()
        except IntegrityError:
            # Another start for this target won the race: the constraint is
            # the last word, and raising here rolls the spend back too.
            raise errors.already_boosted()

        boost_id = boost.pk
        transaction.on_commit(lambda: on_boost_started(boost_id))

    logger.info(
        "[BOOSTS] started | boost=%s type=%s target=%s account=%s:%s days=%s "
        "credits=%s",
        boost.pk, target_type, boost.target_id, account.kind, account.id, days, credits,
    )
    return boost


def on_boost_started(boost_id):
    """
    After a boost's commit: a trial boost enqueues its one push
    (``boosts.push_trial``). Nothing else happens here; the other types are
    only ever shown in the Promoted slots.
    """
    from apps.boosts.tasks import push_trial
    from utils.background_jobs import enqueue

    is_trial = Boost.objects.filter(
        pk=boost_id, target_type=TargetType.TRIAL, status=Boost.Status.ACTIVE,
    ).exists()
    if is_trial:
        enqueue(push_trial, (str(boost_id),))


# ---------------------------------------------------------------------
# Refunds, cancel, stop, end
# ---------------------------------------------------------------------

def whole_days_left(boost, now=None) -> int:
    """THE REFUND'S days: whole UNUSED days, rounded DOWN, at most ``days``.

    What is refunded counts only days nobody has started yet, so the day the
    boost is in never comes back (a 7-day boost stopped an hour in refunds 6
    days). What is SHOWN is ``days_left_shown``, which counts that day too:
    the two differ by design, and the refund never reads the shown number.
    """
    now = now or timezone.now()
    left = int((boost.ends_at - now) // DAY) if boost.ends_at > now else 0
    return max(0, min(boost.days, left))


def days_left_shown(boost, now=None) -> int:
    """THE PAYLOAD'S ``days_left``: the days the boost still runs, rounded UP
    (ceil((ends_at − now) / 1 day)), at most ``days``; 0 once ``ends_at`` has
    passed.

    It counts the day you are in, so a 3-day boost reads "3 days left" the
    moment it starts and "1 day left" in its last hours. The refund counts
    only whole unused days instead (``whole_days_left``): never refund from
    this one.
    """
    now = now or timezone.now()
    if boost.ends_at <= now:
        return 0
    remaining = boost.ends_at - now
    left = int(remaining // DAY) + (1 if remaining % DAY else 0)
    return max(0, min(boost.days, left))


def refund_amount(boost, now=None) -> int:
    """floor(credits × whole days left / days): nothing in the last day.
    Whole UNUSED days (``whole_days_left``), never the shown count."""
    return boost.credits * whole_days_left(boost, now) // boost.days


def _close(row, *, status, stop_reason, amount, refund_reason, now):
    """Under the account's and the boost's locks: refund, then the status."""
    refunded = 0
    if amount > 0:
        txn = credit_service.refund(row.debit, amount, reason=refund_reason, now=now)
        refunded = txn.amount if txn is not None else 0
    row.status = status
    row.stop_reason = stop_reason
    row.ended_at = now
    row.refunded_credits = refunded
    row.save(update_fields=[
        "status", "stop_reason", "ended_at", "refunded_credits", "updated_at",
    ])
    return row


def _refund_reason(days_back, in_full=False):
    if in_full:
        return "Boost stopped · refunded in full"
    return f"Boost stopped · {days_back} days back"


def own_boost(account, boost_id):
    """One of the account's boosts, or 404."""
    from utils.validations import is_valid_uuid

    if not boost_id or not is_valid_uuid(str(boost_id)):
        raise errors.not_found()
    boost = Boost.objects.filter(
        pk=boost_id, **credit_service.account_fields(account)
    ).first()
    if boost is None:
        raise errors.not_found()
    return boost


def cancel(actor, boost_id, now=None) -> Boost:
    """The paying account stops its own active boost; unused whole days back."""
    now = now or timezone.now()
    account = account_for_actor(actor)
    boost = own_boost(account, boost_id)
    require_manage(actor)

    with transaction.atomic():
        credit_service.lock_account(account)
        _manager_after_lock(actor)
        row = Boost.objects.select_for_update().select_related("debit").get(pk=boost.pk)
        if row.status != Boost.Status.ACTIVE:
            raise errors.not_active()
        days_back = whole_days_left(row, now)
        _close(
            row,
            status=Boost.Status.CANCELLED,
            stop_reason="",
            amount=refund_amount(row, now),
            refund_reason=_refund_reason(days_back),
            now=now,
        )
    logger.info(
        "[BOOSTS] cancelled | boost=%s refunded=%s", row.pk, row.refunded_credits
    )
    return row


def stop(boost, *, reason, refund_all=False, now=None):
    """
    Stop an active boost (the lifecycle job: ``target_unavailable``; the admin:
    ``admin``). Unused whole days back, or the whole price with
    ``refund_all``. Returns the boost, or None when it was no longer active.
    """
    now = now or timezone.now()
    kind, account_id = boost.account_key
    from apps.billing.entitlements import Account

    account = Account(kind=kind, id=account_id)
    with transaction.atomic():
        credit_service.lock_account(account)
        row = Boost.objects.select_for_update().select_related("debit").get(pk=boost.pk)
        if row.status != Boost.Status.ACTIVE:
            return None
        amount = row.credits if refund_all else refund_amount(row, now)
        _close(
            row,
            status=Boost.Status.STOPPED,
            stop_reason=reason,
            amount=amount,
            refund_reason=_refund_reason(whole_days_left(row, now), in_full=refund_all),
            now=now,
        )
    logger.info(
        "[BOOSTS] stopped | boost=%s reason=%s refunded=%s",
        row.pk, reason, row.refunded_credits,
    )
    return row


def end_due(now=None, limit=200) -> list:
    """
    Active boosts whose time is up → ended (no refund). Each is CLAIMED by a
    conditional update from active, so a second run, or a racing stop, ends
    nothing twice. Returns the boosts this call ended.
    """
    now = now or timezone.now()
    ended = []
    rows = list(
        Boost.objects.filter(status=Boost.Status.ACTIVE, ends_at__lte=now)
        .order_by("ends_at")[:limit]
    )
    for row in rows:
        claimed = Boost.objects.filter(pk=row.pk, status=Boost.Status.ACTIVE).update(
            status=Boost.Status.ENDED, ended_at=now, updated_at=now
        )
        if claimed:
            row.status = Boost.Status.ENDED
            row.ended_at = now
            ended.append(row)
    if ended:
        logger.info("[BOOSTS] ended | count=%s", len(ended))
    return ended
