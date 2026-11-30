"""
Credits: Goatza's own currency for boosts (Phase 4B spends them).

An ACCOUNT (a person or an organization) has a wallet, which is nothing but
its rows here:

  * ``CreditLot`` — one arrival of credits, with its own expiry. A balance is
    the sum of the unexpired lots' ``credits_remaining``.
  * ``CreditTransaction`` — the LEDGER. Append-only: every change to a lot
    writes one row, and no row is ever updated or deleted (the account purge
    is the one exception, ``purge_account``).
  * ``CreditPurchase`` — one pack bought with a one-time payment (a Razorpay
    order).
  * ``CreditGrantState`` — the clock of Pro's monthly credits.
  * ``CreditPack`` — what packs are for sale; edited in the admin.

THE INVARIANT (asserted by the tests): after ``credit_service.expire_due(now)``,
the sum of an account's transaction amounts == ``balance(account, now)`` ==
the sum of its lots' ``credits_remaining``.

``apps.credits.services.credit_service`` IS THE ONLY WRITER of lots and
transactions, under the account row's lock. Credits have no cash value: no
refunds, not transferable, gone when the account is deleted. Nothing here is
visible or happens until ``BillingSettings.credits_open`` is on.

Every row is dual-actor: exactly one of ``user`` / ``organization``, held by a
DB check.
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.billing.models import (
    EXACTLY_ONE_ACCOUNT,
    ONE_ACCOUNT_MESSAGE,
    CleanOnSave,
    Payment,
    Subscription,
)
from apps.organization.models import Organization
from shared.models import BaseUUIDModel


class AccountOwned(models.Model):
    """
    Exactly one account: a person OR an organization. The check constraint is
    declared on each concrete model (its name carries the model's).
    """

    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        help_text="The person. Empty when it is an organization's.",
    )
    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        help_text="The organization. Empty when it is a person's.",
    )

    class Meta:
        abstract = True

    @property
    def account_key(self):
        """``(kind, id)``, the shape billing's caches and badge use."""
        if self.user_id:
            return PERSON, self.user_id
        return ORGANIZATION, self.organization_id

    @property
    def account_obj(self):
        return self.user if self.user_id else self.organization

    def _one_account(self):
        if bool(self.user_id) == bool(self.organization_id):
            raise ValidationError(ONE_ACCOUNT_MESSAGE)


# ---------------------------------------------------------------------
# What is for sale
# ---------------------------------------------------------------------

class CreditPack(CleanOnSave, BaseUUIDModel):
    """One pack of credits for sale, bought with a one-time payment."""

    class Audience(models.TextChoices):
        ANY = "any", "Everyone"
        PERSON = PERSON, "People"
        ORGANIZATION = ORGANIZATION, "Organizations"

    key = models.CharField(
        max_length=40,
        unique=True,
        help_text=(
            "The name the code and the website use, e.g. credits_550. It "
            "can't change once the pack exists."
        ),
    )
    name = models.CharField(
        max_length=60, help_text='What people see, e.g. "550 credits".'
    )
    credits = models.PositiveIntegerField(
        help_text="The credits the price buys, before any bonus. 1 or more."
    )
    bonus_credits = models.PositiveIntegerField(
        default=0, help_text="Extra credits on top, shown as a bonus. 0 or more."
    )
    amount = models.PositiveIntegerField(
        help_text=(
            "The price in paise, tax included: ₹499 is 49900. A purchase "
            "keeps the price it was bought at."
        ),
    )
    currency = models.CharField(
        max_length=3, default="INR", help_text="Three letters, e.g. INR."
    )
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        default=Audience.ANY,
        help_text="Who can buy it.",
    )
    is_active = models.BooleanField(
        default=True, help_text="Off: not offered. Purchases already made stay."
    )
    sort_order = models.PositiveSmallIntegerField(
        default=0, help_text="Order in the wallet, lowest first."
    )
    highlight = models.CharField(
        max_length=24,
        blank=True,
        help_text='An optional chip on the card, e.g. "Popular".',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "credits_packs"
        ordering = ["sort_order", "key"]
        constraints = [
            models.CheckConstraint(
                condition=Q(credits__gte=1), name="credits_pack_credits_min"
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0), name="credits_pack_amount_positive"
            ),
        ]

    @property
    def total(self):
        return self.credits + self.bonus_credits

    def is_for(self, account_kind) -> bool:
        return self.audience in (self.Audience.ANY, account_kind)

    def clean(self):
        problems = []
        self.currency = (self.currency or "").strip().upper()
        if len(self.currency) != 3 or not self.currency.isalpha():
            problems.append("The currency is three letters, e.g. INR.")
        if not self.credits or self.credits < 1:
            problems.append("A pack has at least 1 credit.")
        if not self.amount or self.amount < 1:
            problems.append("A pack has a price above zero.")
        if problems:
            raise ValidationError(problems)

    def __str__(self):
        return f"{self.name} ({self.key})"


# ---------------------------------------------------------------------
# The wallet
# ---------------------------------------------------------------------

class CreditPurchase(CleanOnSave, AccountOwned, BaseUUIDModel):
    """
    One pack bought. The pack's words and price are SNAPSHOTS taken at
    checkout, so editing a pack later never changes a purchase. Kept when the
    account is deleted: it is the money's record, like a Payment.
    """

    class Status(models.TextChoices):
        CREATED = "created", "Created (checkout not finished)"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired (never paid)"
        REFUNDED = "refunded", "Refunded (duplicate charge)"

    pack = models.ForeignKey(
        CreditPack,
        on_delete=models.PROTECT,
        related_name="purchases",
        help_text="The pack bought.",
    )
    pack_key = models.CharField(max_length=40, help_text="The pack's key, as bought.")
    pack_name = models.CharField(max_length=60, help_text="The pack's name, as bought.")
    credits = models.PositiveIntegerField(help_text="Credits, as bought.")
    bonus_credits = models.PositiveIntegerField(help_text="Bonus credits, as bought.")
    amount = models.PositiveIntegerField(help_text="The price in paise, as bought.")
    currency = models.CharField(max_length=3, help_text="The currency, as bought.")
    provider = models.CharField(
        max_length=20, help_text='The payment provider, e.g. "razorpay".'
    )
    account_label = models.CharField(
        max_length=32,
        help_text='The label of the provider account, e.g. "primary".',
    )
    provider_order_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "The provider's order id. Empty only between saving this row and "
            "the provider answering."
        ),
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.CREATED,
        help_text="Where the purchase is.",
    )
    payment = models.OneToOneField(
        Payment,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="credit_purchase",
        help_text="The receipt, once paid.",
    )
    started_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who went through checkout (for a club, the member).",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When checkout opened."
    )
    paid_at = models.DateTimeField(
        null=True, blank=True, help_text="When the money was captured."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "credits_purchases"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="credits_purchase_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "created_at"],
                name="credits_purchase_status",
            ),
            models.Index(
                fields=["user", "created_at"],
                condition=Q(user__isnull=False),
                name="credits_purchase_user",
            ),
            models.Index(
                fields=["organization", "created_at"],
                condition=Q(organization__isnull=False),
                name="credits_purchase_org",
            ),
        ]

    @property
    def total(self):
        return self.credits + self.bonus_credits

    def clean(self):
        self._one_account()

    def __str__(self):
        return f"{self.pack_key} ({self.status}) → {self.user_id or self.organization_id}"


class CreditLot(AccountOwned, BaseUUIDModel):
    """
    One arrival of credits. ``credits_remaining`` goes down as they are spent
    or expire, and up only by a refund of a spend that took from this lot.
    Written ONLY by ``credit_service``.
    """

    class Source(models.TextChoices):
        PACK = "pack", "Pack"
        AUTOPAY = "autopay", "Monthly credits (autopay)"
        PRO_MONTHLY = "pro_monthly", "Pro monthly credits"
        GRANT = "grant", "Given by Goatza"

    source = models.CharField(
        max_length=12, choices=Source.choices, help_text="Where they came from."
    )
    credits_total = models.PositiveIntegerField(help_text="How many arrived.")
    credits_remaining = models.PositiveIntegerField(
        help_text="How many are left to spend."
    )
    expires_at = models.DateTimeField(help_text="When what is left expires.")
    created_at = models.DateTimeField(
        default=timezone.now, editable=False, help_text="When they arrived."
    )
    purchase = models.OneToOneField(
        CreditPurchase,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="lot",
        help_text="The pack purchase they came from.",
    )
    # One lot per payment, whatever path records it: the unique column is what
    # makes a redelivered webhook or a repeated confirm add nothing.
    payment = models.OneToOneField(
        Payment,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="credit_lot",
        help_text="The payment that bought them.",
    )
    subscription = models.ForeignKey(
        Subscription,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="credit_lots",
        help_text="The monthly credits subscription they came from.",
    )
    note = models.CharField(
        max_length=200, blank=True, help_text="Why, for a grant."
    )
    reminded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the 'expiring soon' email went out for it.",
    )
    reversed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When what was left was taken back (a refunded duplicate charge). "
            "A refunded spend never puts credits back into a reversed lot."
        ),
    )

    class Meta:
        db_table = "credits_lots"
        ordering = ["expires_at", "created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="credits_lot_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
            models.CheckConstraint(
                condition=Q(credits_total__gte=1), name="credits_lot_total_min"
            ),
            models.CheckConstraint(
                condition=Q(credits_remaining__lte=F("credits_total")),
                name="credits_lot_remaining_within_total",
            ),
        ]
        indexes = [
            # What every spend, balance and expiry asks: this account's lots
            # with something left, soonest expiry first.
            models.Index(
                fields=["user", "expires_at"],
                condition=Q(credits_remaining__gt=0, user__isnull=False),
                name="credits_lot_user_live",
            ),
            models.Index(
                fields=["organization", "expires_at"],
                condition=Q(credits_remaining__gt=0, organization__isnull=False),
                name="credits_lot_org_live",
            ),
            models.Index(
                fields=["expires_at"],
                condition=Q(credits_remaining__gt=0),
                name="credits_lot_due",
            ),
        ]

    def __str__(self):
        return (
            f"{self.source} {self.credits_remaining}/{self.credits_total} "
            f"→ {self.user_id or self.organization_id}"
        )


class LedgerQuerySet(models.QuerySet):
    """
    The ledger is append-only. ``update()`` and ``delete()`` refuse; the one
    way rows ever leave is ``purge_account``, for the account purge.
    """

    def update(self, **kwargs):
        raise TypeError("The credits ledger is append-only: never updated.")

    def delete(self):
        raise TypeError(
            "The credits ledger is append-only: rows leave only through "
            "CreditTransaction.objects.purge_account()."
        )

    def purge_account(self, *, user_id=None, organization_id=None):
        """Delete one account's whole ledger, for the account purge only."""
        if bool(user_id) == bool(organization_id):
            raise ValueError("Name one account.")
        rows = self.model.objects.all()
        rows = (
            rows.filter(user_id=user_id) if user_id
            else rows.filter(organization_id=organization_id)
        )
        return models.QuerySet.delete(rows)


class CreditTransaction(AccountOwned, BaseUUIDModel):
    """
    One change to an account's credits. APPEND-ONLY: never updated, never
    deleted (the purge aside), read-only in the admin.

    ``amount`` is signed: credit and refund add (+), debit, expire and
    reversal take away (−). ``balance_after`` is the account's balance once
    this row was written. ``allocations`` says which lots it touched:
    ``[{"lot_id", "amount"}]``, amounts positive.
    """

    class Kind(models.TextChoices):
        CREDIT = "credit", "Added"
        DEBIT = "debit", "Spent"
        EXPIRE = "expire", "Expired"
        REFUND = "refund", "Refunded"
        REVERSAL = "reversal", "Removed"

    ADDS = (Kind.CREDIT, Kind.REFUND)
    TAKES = (Kind.DEBIT, Kind.EXPIRE, Kind.REVERSAL)

    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.IntegerField(help_text="Signed: + added, − taken away.")
    balance_after = models.IntegerField(help_text="The balance once it was written.")
    reason = models.CharField(
        max_length=120,
        help_text='What people see, e.g. "Pack · 550 credits".',
    )
    ref_type = models.CharField(
        max_length=32, blank=True, help_text="What a spend paid for (4B), e.g. boost."
    )
    ref_id = models.CharField(
        max_length=64, blank=True, help_text="Its id."
    )
    allocations = models.JSONField(
        default=list, help_text="Which lots it touched: [{lot_id, amount}]."
    )
    # How much of a debit has been refunded is the sum of the refunds that
    # point at it: a column on the debit would mean updating the ledger.
    # DO_NOTHING: ledger rows only ever leave together, a whole account at a
    # time (the purge), and Postgres checks the key at commit (Django's FKs
    # are deferred), when the refund is gone too. PROTECT would refuse that
    # purge even though both rows go.
    refund_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.DO_NOTHING,
        related_name="refunds",
        help_text="Refunds only: the spend it gives back.",
    )
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who did it, when a person did (a spend, a grant).",
    )
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    objects = LedgerQuerySet.as_manager()

    class Meta:
        db_table = "credits_transactions"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="credits_txn_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
            models.CheckConstraint(
                condition=(
                    Q(kind__in=("credit", "refund"), amount__gt=0)
                    | Q(kind__in=("debit", "expire", "reversal"), amount__lt=0)
                ),
                name="credits_txn_sign_matches_kind",
            ),
            models.CheckConstraint(
                condition=Q(balance_after__gte=0),
                name="credits_txn_balance_not_negative",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "-created_at"],
                condition=Q(user__isnull=False),
                name="credits_txn_user",
            ),
            models.Index(
                fields=["organization", "-created_at"],
                condition=Q(organization__isnull=False),
                name="credits_txn_org",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError("The credits ledger is append-only: never updated.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError("The credits ledger is append-only: never deleted.")

    def __str__(self):
        return f"{self.kind} {self.amount:+d} → {self.user_id or self.organization_id}"


class CreditGrantState(BaseUUIDModel):
    """
    Pro's monthly credits: when an account got them last and when it gets
    them next. One row per account, made the first time they are given.
    """

    user = models.OneToOneField(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credit_grant_state",
    )
    organization = models.OneToOneField(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credit_grant_state",
    )
    next_grant_at = models.DateTimeField(
        null=True, blank=True, help_text="When the next month's arrive."
    )
    last_grant_at = models.DateTimeField(null=True, blank=True)
    last_amount = models.PositiveIntegerField(default=0)
    last_lot = models.ForeignKey(
        CreditLot,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "credits_grant_states"
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="credits_grant_state_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]

    def __str__(self):
        return f"next {self.next_grant_at} → {self.user_id or self.organization_id}"
