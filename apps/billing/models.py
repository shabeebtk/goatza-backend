"""
Plans and the switchboard behind them: what features exist, what each plan
gives, and who has been given what.

VALUES ARE DATA. Every limit, switch, plan and price is a row here that the
founder edits in the Django admin. Code only knows feature KEYS
(``apps.billing.catalog.FeatureKey``) and asks ``apps.billing.entitlements``,
which is the one place these rows are read for a decision.

WHAT THESE ROWS MAY NEVER DO: change a ranking, a search order or an applicant
list. Nothing in this app may be read by a list query.

Every catalog and account model's ``save()`` runs its ``clean()``
(``CleanOnSave``), so a shell edit is held to the same rules as the admin form.
``clean()`` raises plain sentences rather than per-field errors on purpose: the
admin shows several of these fields read-only, and Django refuses (with a 500)
an error on a field its form does not have.

PAYMENTS (Phase 2) are the last section: ``Subscription`` (OUR record, and the
source of truth for the plan it pays for), ``Payment`` (a receipt),
``ReceiptCounter``, and the two provider logs ``ProviderPlan`` and
``ProviderEvent``. Their money columns are never edited by hand: the admin shows
them read-only, and only ``apps/billing/payments`` and its services write them.

CREDITS (Phase 4A) add a second kind of plan (``Plan.kind``): autopay boost
credits ride on the same Subscription machinery, and never give a plan, a
feature or the badge. The wallet itself is ``apps/credits``.
"""

import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import (
    CREDITS,
    FREE,
    LIMIT,
    MEMBERSHIP,
    ORGANIZATION,
    PERSON,
    PRO,
    SWITCH,
)
from apps.billing.catalog import FeatureKey
from apps.organization.models import Organization
from shared.models import BaseUUIDModel

PLACEHOLDERS = ("{count}", "{limit}", "{plan}")
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")

ONE_DEFAULT_MESSAGE = (
    "Another plan is already the default for this audience. Untick it there "
    "first."
)
ONE_ACCOUNT_MESSAGE = "Choose a person or an organization, not both."

# The dual-actor rule: exactly one of the two accounts.
EXACTLY_ONE_ACCOUNT = (
    Q(user__isnull=False, organization__isnull=True)
    | Q(user__isnull=True, organization__isnull=False)
)


class Audience(models.TextChoices):
    PERSON = PERSON, "People"
    ORGANIZATION = ORGANIZATION, "Organizations"


class CleanOnSave(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class Feature(CleanOnSave, BaseUUIDModel):
    """One thing a plan can include: a switch (on/off) or a limit (a number)."""

    class Kind(models.TextChoices):
        SWITCH = SWITCH, "Switch (on / off)"
        LIMIT = LIMIT, "Limit (a number)"

    # No `choices`: the list lives in code (FeatureKey), and choices here would
    # make every new key a schema migration. clean() holds it instead.
    key = models.CharField(
        max_length=64,
        unique=True,
        help_text=(
            "The name the code uses, e.g. org.squads. It can't change once "
            "the feature exists."
        ),
    )
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        help_text="Who this feature is for.",
    )
    kind = models.CharField(
        max_length=10,
        choices=Kind.choices,
        help_text="A switch is on or off. A limit is a number.",
    )
    name = models.CharField(
        max_length=60,
        help_text='Shown on the pricing page and in messages, e.g. "Squads".',
    )
    unit = models.CharField(
        max_length=30,
        blank=True,
        help_text='Limits only. What is counted, plural: "squads".',
    )
    unit_singular = models.CharField(
        max_length=30,
        blank=True,
        help_text='Limits only. The same word for one: "squad".',
    )
    description = models.CharField(
        max_length=200,
        blank=True,
        help_text="A short note about the feature. Optional.",
    )
    limit_message = models.CharField(
        max_length=200,
        blank=True,
        help_text=(
            "The sentence people see when they hit the limit, or when the "
            "switch is off. You can use {count} (\"2 squads\"), {limit} (\"2\") "
            "and {plan} (the name of their plan). Blank uses a standard "
            "sentence."
        ),
    )
    enforced = models.BooleanField(
        default=True,
        help_text=(
            "Off: plans are ignored for this feature and everyone gets the "
            "default below, whatever their plan."
        ),
    )
    is_available = models.BooleanField(
        default=True,
        help_text=(
            "Off: not built yet, or switched off for everyone. A switch then "
            'reads as off for every account, and pricing shows "Soon". Has no '
            "effect on a limit's number."
        ),
    )
    default_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Switches only. What everyone gets while plans are off, or while "
            '"enforced" is off. This is how the app works without plans.'
        ),
    )
    default_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Limits only. What everyone gets while plans are off, or while "
            '"enforced" is off. Empty means no limit.'
        ),
    )
    show_on_pricing = models.BooleanField(
        default=True,
        help_text="Whether this feature is a row on the pricing page.",
    )
    sort_order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Order on the pricing page, lowest first.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_features"
        ordering = ["audience", "sort_order", "key"]

    @property
    def is_limit(self):
        return self.kind == self.Kind.LIMIT

    def clean(self):
        problems = []

        if self.key not in FeatureKey.values:
            problems.append(
                f'"{self.key}" is not a feature the code knows. A new key is '
                f"added in apps/billing/catalog.py first."
            )
        if self.is_limit and not (self.unit and self.unit_singular):
            problems.append(
                "A limit needs both words for what it counts (unit and unit "
                "singular)."
            )

        unknown = [
            found for found in _PLACEHOLDER_RE.findall(self.limit_message or "")
            if found not in PLACEHOLDERS
        ]
        if unknown:
            problems.append(
                f"The message uses {', '.join(unknown)}, which isn't one of "
                f"{', '.join(PLACEHOLDERS)}."
            )

        if problems:
            raise ValidationError(problems)

    def __str__(self):
        return f"{self.name} ({self.key})"


CREDITS_PLAN_DEFAULT_MESSAGE = (
    "A credits plan can't be the default plan: every account has the default."
)
CREDITS_PLAN_FEATURES_MESSAGE = (
    "A credits plan includes no features: it only brings credits. Remove its "
    "feature values first."
)
CREDITS_PLAN_MONTHLY_MESSAGE = "A credits plan is only sold monthly."
CREDITS_PLAN_AMOUNT_MESSAGE = (
    "A credits plan needs the number of credits each paid month brings (1 or "
    "more)."
)
MEMBERSHIP_PLAN_CREDITS_MESSAGE = (
    "Leave monthly credits empty on a membership plan: Pro's monthly credits "
    "are its feature value, person.monthly_credits / org.monthly_credits."
)
KIND_FIXED_MESSAGE = "A plan's kind can't change once the plan exists."


class Plan(CleanOnSave, BaseUUIDModel):
    """One plan of one audience. Its values are its PlanFeature rows."""

    class Tier(models.TextChoices):
        FREE = FREE, "Free"
        PRO = PRO, "Pro"

    class Kind(models.TextChoices):
        MEMBERSHIP = MEMBERSHIP, "Membership (Free / Pro)"
        CREDITS = CREDITS, "Credits (monthly autopay)"

    # THE RULE: A CREDITS PLAN NEVER GIVES A PLAN, A FEATURE OR THE BADGE.
    # It is a Plan only so autopay credits reuse Phase 2's subscription
    # machinery (checkout, apply_state, webhooks, reconcile, receipts). Every
    # read that decides what an account HAS is scoped to kind "membership":
    #   * entitlements.Reader._subscribed_plan / _active_grant_plan (the plan),
    #     and Reader.upgrade_for (what to sell);
    #   * catalog_selectors: each cached subscription row carries "kind", and
    #     CatalogSnapshot.default_plan / build_public_plans skip credits plans;
    #   * badge_service._candidate_ids;
    #   * subscription_service.current_subscription / scheduled_subscription
    #     (a ``kind`` argument, membership by default);
    #   * grant_service.ensure_plan_features (a credits plan has no values).
    # PlanFeature.clean and PlanGrant.clean refuse a credits plan outright.
    kind = models.CharField(
        max_length=12,
        choices=Kind.choices,
        default=MEMBERSHIP,
        help_text=(
            "Membership: Free / Pro, what the features come from. Credits: a "
            "monthly autopay that only brings boost credits and never gives a "
            "feature or the Pro badge. Can't change once the plan exists."
        ),
    )
    key = models.CharField(
        max_length=40,
        unique=True,
        help_text=(
            "The name the code and the website use, e.g. club_pro. It can't "
            "change once the plan exists."
        ),
    )
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        help_text="Who this plan is for.",
    )
    name = models.CharField(
        max_length=40, help_text='What people see, e.g. "Club Pro".'
    )
    tagline = models.CharField(
        max_length=140,
        blank=True,
        help_text="One line under the name on the pricing page. Optional.",
    )
    tier = models.CharField(
        max_length=10,
        choices=Tier.choices,
        help_text="Free or Pro. Used for how the plan is shown, never for limits.",
    )
    is_default = models.BooleanField(
        default=False,
        help_text=(
            "The plan every account of this audience has until it is given "
            "another. Exactly one per audience: untick the old one first."
        ),
    )
    is_public = models.BooleanField(
        default=True,
        help_text="Shown on the pricing page and offered as an upgrade.",
    )
    sort_order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Order on the pricing page, lowest first.",
    )
    monthly_credits = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Credits plans only: the credits each paid month brings, e.g. "
            "300. Empty on a membership plan."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_plans"
        ordering = ["audience", "sort_order", "key"]
        constraints = [
            models.UniqueConstraint(
                fields=["audience"],
                condition=Q(is_default=True),
                name="unique_default_plan_per_audience",
                violation_error_message=ONE_DEFAULT_MESSAGE,
            ),
        ]

    @property
    def is_credits(self):
        return self.kind == self.Kind.CREDITS

    def clean(self):
        problems = []
        stored_kind = None
        if not self._state.adding:
            stored_kind = (
                Plan.objects.filter(pk=self.pk)
                .values_list("kind", flat=True).first()
            )
        if stored_kind is not None and stored_kind != self.kind:
            # Its subscriptions, grants and values were made for that kind.
            problems.append(KIND_FIXED_MESSAGE)

        if self.is_credits:
            if self.is_default:
                problems.append(CREDITS_PLAN_DEFAULT_MESSAGE)
            if not self.monthly_credits or self.monthly_credits < 1:
                problems.append(CREDITS_PLAN_AMOUNT_MESSAGE)
            if not self._state.adding:
                if self.plan_features.exists():
                    problems.append(CREDITS_PLAN_FEATURES_MESSAGE)
                if self.prices.exclude(
                    interval=PlanPrice.Interval.MONTH
                ).exists():
                    problems.append(CREDITS_PLAN_MONTHLY_MESSAGE)
        elif self.monthly_credits is not None:
            problems.append(MEMBERSHIP_PLAN_CREDITS_MESSAGE)

        # The constraint below it says the same, but the admin shows the
        # audience read-only, and Django skips a constraint on a field its
        # form does not have.
        if self.is_default and (
            Plan.objects
            .filter(audience=self.audience, is_default=True)
            .exclude(pk=self.pk)
            .exists()
        ):
            problems.append(ONE_DEFAULT_MESSAGE)

        if problems:
            raise ValidationError(problems)

    def __str__(self):
        return f"{self.name} ({self.key})"


class PlanFeature(CleanOnSave, BaseUUIDModel):
    """
    What one plan gives for one feature.

    A MISSING row means "not included": a switch is off and a limit is 0.
    """

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="plan_features",
        help_text="The plan this value belongs to.",
    )
    feature = models.ForeignKey(
        Feature,
        on_delete=models.PROTECT,
        related_name="plan_features",
        help_text="The feature this value is for.",
    )
    enabled = models.BooleanField(
        default=False,
        help_text="Switches only: whether this plan includes it.",
    )
    limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Limits only: how many. Empty means no limit, 0 means none.",
    )
    display = models.CharField(
        max_length=30,
        blank=True,
        help_text=(
            "Optional pricing text that replaces the tick, the dash or the "
            'number, e.g. "Full list".'
        ),
    )

    class Meta:
        db_table = "billing_plan_features"
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "feature"], name="unique_feature_per_plan"
            ),
        ]

    def clean(self):
        if self.plan_id and self.plan.kind == CREDITS:
            # Plan.kind: a credits plan never gives a feature.
            raise ValidationError(CREDITS_PLAN_FEATURES_MESSAGE)
        if self.plan_id and self.feature_id:
            if self.feature.audience != self.plan.audience:
                raise ValidationError(
                    f'"{self.feature.name}" is for '
                    f"{self.feature.get_audience_display().lower()}, and this "
                    f"plan is for {self.plan.get_audience_display().lower()}."
                )

    def __str__(self):
        return f"{self.plan_id}: {self.feature_id}"


class PlanPrice(CleanOnSave, BaseUUIDModel):
    """
    What one plan costs. Display only in Phase 1: nothing charges anyone yet.
    """

    class Interval(models.TextChoices):
        MONTH = "month", "per month"
        YEAR = "year", "per year"

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="prices",
        help_text="The plan this price is for.",
    )
    currency = models.CharField(
        max_length=3,
        default="INR",
        help_text="Three letters, e.g. INR.",
    )
    interval = models.CharField(
        max_length=10,
        choices=Interval.choices,
        help_text="How often it is paid.",
    )
    amount = models.PositiveIntegerField(
        help_text=(
            "In the currency's smallest unit. For rupees that is paise, and "
            "₹ = paise / 100: ₹99 is 9900, ₹7,999 is 799900."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=(
            "Only the active price is shown. To change a price, edit the "
            "amount; to keep the old one on record, switch it off and save, "
            "then add the new one."
        ),
    )

    class Meta:
        db_table = "billing_plan_prices"
        ordering = ["currency", "interval"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "currency", "interval"],
                condition=Q(is_active=True),
                name="unique_active_price",
                violation_error_message=(
                    "This plan already has an active price for that currency "
                    "and interval. Switch it off first."
                ),
            ),
        ]

    def clean(self):
        self.currency = (self.currency or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValidationError("The currency is three letters, e.g. INR.")
        if (
            self.plan_id
            and self.plan.kind == CREDITS
            and self.interval != self.Interval.MONTH
        ):
            raise ValidationError(CREDITS_PLAN_MONTHLY_MESSAGE)

    def __str__(self):
        return f"{self.currency} {self.amount / 100:.2f} / {self.interval}"


class BillingSettings(CleanOnSave, models.Model):
    """
    The launch switches: three for plans, two for credits and boosts. One
    row, pk 1 (``get_solo``).

    Not a BaseUUIDModel: the fixed pk is what makes a second row impossible
    (and the check constraint is what makes that true in SQL).
    """

    SOLO_PK = 1

    id = models.PositiveSmallIntegerField(primary_key=True, editable=False)

    plans_live = models.BooleanField(
        default=False,
        help_text=(
            "Off: everyone keeps today's limits. On: Free plan limits apply, "
            "and Pro accounts get theirs. Nothing is ever deleted either way."
        ),
    )
    pricing_visible = models.BooleanField(
        default=False,
        help_text=(
            "Off: the pricing page says plans are coming soon and nobody is "
            "offered an upgrade. On: plans and prices are shown."
        ),
    )
    subscriptions_open = models.BooleanField(
        default=False,
        help_text=(
            "Off: nobody can buy a plan. On: checkout is open. (Payments "
            "arrive in Phase 2; until then this only changes what the pricing "
            "page says.)"
        ),
    )
    credits_open = models.BooleanField(
        default=False,
        help_text=(
            "Off: nobody sees or gets credits. On: credit packs and monthly "
            "credit plans can be bought, Pro's monthly credits are given, and "
            "the wallet is shown. Turn it on together with boosts_open, once "
            "boosts are built (Phase 4B)."
        ),
    )
    boosts_open = models.BooleanField(
        default=False,
        help_text=(
            "Off: credits can't be spent on boosts yet. On: boosts can be "
            "bought with credits (Phase 4B). Turn it on together with "
            "credits_open."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_settings"
        verbose_name = "switchboard"
        verbose_name_plural = "switchboard"
        constraints = [
            models.CheckConstraint(
                condition=Q(id=1), name="billing_settings_is_one_row"
            ),
        ]

    def save(self, *args, **kwargs):
        self.pk = self.SOLO_PK
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        solo, _ = cls.objects.get_or_create(pk=cls.SOLO_PK)
        return solo

    def __str__(self):
        return "Switchboard"


class AccountRow(CleanOnSave, BaseUUIDModel):
    """
    What PlanGrant and FeatureOverride share: exactly one account (a person OR
    an organization), why, and by whom.
    """

    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        help_text="The person, OR pick an organization below. Never both.",
    )
    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="%(class)ss",
        help_text="The organization, OR pick a person above. Never both.",
    )
    reason = models.CharField(
        max_length=200,
        blank=True,
        help_text="Why, for whoever looks at this later.",
    )
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The staff member who made this.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True

    @property
    def audience(self):
        return Audience.PERSON if self.user_id else Audience.ORGANIZATION

    @property
    def account_key(self):
        """``(kind, id)``, the shape the caches and the badge use."""
        if self.user_id:
            return PERSON, self.user_id
        return ORGANIZATION, self.organization_id

    def clean(self):
        if bool(self.user_id) == bool(self.organization_id):
            raise ValidationError(ONE_ACCOUNT_MESSAGE)


class PlanGrant(AccountRow):
    """
    Gives an account a plan for a time: for testing, support or a thank-you.

    Ending one never deletes it: it is revoked (``revoked_at``) or runs out
    (``ends_at``), and the row stays as the record.
    """

    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name="grants",
        help_text="The plan they get.",
    )
    starts_at = models.DateTimeField(
        default=timezone.now, help_text="When it begins. Now, by default."
    )
    ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When it ends. Empty means until you end it.",
    )
    revoked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Set by "End now". Once set, the grant is over.',
    )

    class Meta:
        db_table = "billing_plan_grants"
        ordering = ["-starts_at", "-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="billing_grant_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]
        indexes = [
            # What the resolution asks: this account's grants that were never
            # revoked, by when they start.
            models.Index(
                fields=["user", "starts_at"],
                condition=Q(revoked_at__isnull=True, user__isnull=False),
                name="billing_grant_user_live",
            ),
            models.Index(
                fields=["organization", "starts_at"],
                condition=Q(revoked_at__isnull=True, organization__isnull=False),
                name="billing_grant_org_live",
            ),
        ]

    @staticmethod
    def active_q(now=None):
        now = now or timezone.now()
        return (
            Q(revoked_at__isnull=True, starts_at__lte=now)
            & (Q(ends_at__isnull=True) | Q(ends_at__gt=now))
        )

    @property
    def is_over(self):
        """Revoked, or past its end. One that hasn't started yet is not over."""
        return self.revoked_at is not None or (
            self.ends_at is not None and self.ends_at <= timezone.now()
        )

    @property
    def is_active(self):
        return (
            not self.is_over
            and self.starts_at is not None
            and self.starts_at <= timezone.now()
        )

    def clean(self):
        super().clean()
        if self.plan_id and self.plan.kind == CREDITS:
            # A grant gives a membership. Credits are given from the credits
            # admin ("Give credits"), as a lot of their own.
            raise ValidationError(
                f'"{self.plan.name}" is a credits plan. A grant gives a '
                f"membership plan; give credits from Credits → Give credits."
            )
        if self.plan_id and self.plan.audience != self.audience:
            raise ValidationError(
                f'"{self.plan.name}" is a plan for '
                f"{self.plan.get_audience_display().lower()}."
            )
        if self.ends_at and self.starts_at and self.ends_at <= self.starts_at:
            raise ValidationError("It has to end after it starts.")

    def __str__(self):
        return f"{self.plan_id} → {self.user_id or self.organization_id}"


class FeatureOverride(AccountRow):
    """
    One account's exception for one feature, whatever its plan says. It beats
    the plan both ways: it can give more or less.
    """

    feature = models.ForeignKey(
        Feature,
        on_delete=models.PROTECT,
        related_name="overrides",
        help_text="The feature this account gets an exception for.",
    )
    enabled = models.BooleanField(
        null=True,
        blank=True,
        help_text="Switches only: on or off for this account.",
    )
    limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Limits only: the number for this account.",
    )
    no_limit = models.BooleanField(
        default=False,
        help_text="Limits only: no limit at all for this account.",
    )
    ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When it ends. Empty means until you end it.",
    )

    class Meta:
        db_table = "billing_feature_overrides"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="billing_override_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "ends_at"],
                condition=Q(user__isnull=False),
                name="billing_override_user",
            ),
            models.Index(
                fields=["organization", "ends_at"],
                condition=Q(organization__isnull=False),
                name="billing_override_org",
            ),
        ]

    @staticmethod
    def active_q(now=None):
        now = now or timezone.now()
        return Q(ends_at__isnull=True) | Q(ends_at__gt=now)

    @property
    def is_over(self):
        return self.ends_at is not None and self.ends_at <= timezone.now()

    @property
    def is_active(self):
        return not self.is_over

    def clean(self):
        super().clean()
        if not self.feature_id:
            return

        if self.feature.audience != self.audience:
            raise ValidationError(
                f'"{self.feature.name}" is for '
                f"{self.feature.get_audience_display().lower()}."
            )

        if self.feature.is_limit:
            if self.enabled is not None:
                raise ValidationError(
                    "This feature is a limit. Leave the on/off value unset."
                )
            if (self.limit is not None) == bool(self.no_limit):
                raise ValidationError(
                    'Give a number OR tick "no limit", not both.'
                )
        else:
            if self.limit is not None or self.no_limit:
                raise ValidationError(
                    "This feature is a switch. Leave the limit fields empty."
                )
            if self.enabled is None:
                raise ValidationError("Choose on or off for this switch.")

        if self.is_active and self._other_active().exists():
            raise ValidationError(
                "This account already has an active override for this "
                "feature. End that one first."
            )

    def _other_active(self):
        return (
            FeatureOverride.objects
            .filter(
                self.active_q(),
                feature_id=self.feature_id,
                user_id=self.user_id,
                organization_id=self.organization_id,
            )
            .exclude(pk=self.pk)
        )

    def __str__(self):
        return f"{self.feature_id} → {self.user_id or self.organization_id}"


# ---------------------------------------------------------------------
# Payments (Phase 2)
# ---------------------------------------------------------------------

class SubscriptionStatus(models.TextChoices):
    """
    The provider's own words (Razorpay's), so a webhook's status is stored as
    it came. What each one means for the plan is ``gives_access`` and nothing
    else.
    """

    CREATED = "created", "Created (checkout not finished)"
    AUTHENTICATED = "authenticated", "Authorised (first charge on its way)"
    ACTIVE = "active", "Active"
    PENDING = "pending", "Renewal failed, being retried"
    HALTED = "halted", "Halted (retries ran out)"
    CANCELLED = "cancelled", "Cancelled"
    COMPLETED = "completed", "Completed (every charge made)"
    EXPIRED = "expired", "Expired (never authorised)"
    PAUSED = "paused", "Paused"


# Pro stays on while a failed renewal is retried ("pending"); it goes when the
# retries run out ("halted").
ACCESS_STATUSES = (
    SubscriptionStatus.AUTHENTICATED,
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.PENDING,
)


def gives_access(status, starts_at, current_period_end, now):
    """
    THE ONE RULE for whether a subscription gives its plan right now. Read by
    ``Subscription.gives_access`` and, from cached rows, by
    ``entitlements.Reader.plan``; ``Subscription.access_q`` is the same rule in
    SQL and must change with it.

    * authenticated, active or pending, and started (``starts_at`` empty or
      not in the future) → yes. Pending is a renewal being retried: Pro stays.
    * cancelled, while ``current_period_end`` is still ahead → yes. Cancel is
      at the end of the paid period, and paid time is honoured.
    * anything else → no: created (checkout not finished), halted (retries ran
      out), completed, expired, paused, or one that starts later (a switch or
      a resume waiting for the current period to end) — cancelled or not.
    """
    started = starts_at is None or starts_at <= now
    if status in ACCESS_STATUSES:
        return started
    if status == SubscriptionStatus.CANCELLED:
        return (
            started
            and current_period_end is not None
            and current_period_end > now
        )
    return False


def _one_account(row):
    if bool(row.user_id) == bool(row.organization_id):
        raise ValidationError(ONE_ACCOUNT_MESSAGE)


def _account_key(row):
    if row.user_id:
        return PERSON, row.user_id
    return ORGANIZATION, row.organization_id


class ProviderPlan(BaseUUIDModel):
    """
    Which provider plan charges one price, on one provider account.

    Made once per (price row, provider, account, amount) by
    ``PaymentProvider.ensure_plan``. A price whose amount is edited gets a new
    one; subscriptions on the old one keep it.
    """

    price = models.ForeignKey(
        PlanPrice,
        on_delete=models.PROTECT,
        related_name="provider_plans",
        help_text="The price this provider plan charges.",
    )
    provider = models.CharField(
        max_length=20, help_text='The payment provider, e.g. "razorpay".'
    )
    account = models.CharField(
        max_length=32,
        help_text='The label of the provider account, e.g. "primary".',
    )
    amount = models.PositiveIntegerField(
        help_text="What it charges, in paise, as it was when it was made."
    )
    currency = models.CharField(
        max_length=3, help_text="The currency, as it was when it was made."
    )
    interval = models.CharField(
        max_length=10,
        choices=PlanPrice.Interval.choices,
        help_text="How often it charges, as it was when it was made.",
    )
    provider_plan_id = models.CharField(
        max_length=64, help_text="The provider's id for the plan."
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When it was made at the provider."
    )

    class Meta:
        db_table = "billing_provider_plans"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["price", "provider", "account", "amount"],
                name="billing_provider_plan_once",
            ),
        ]

    def __str__(self):
        return f"{self.provider}:{self.account} {self.provider_plan_id}"


class Subscription(CleanOnSave, BaseUUIDModel):
    """
    One paid plan for one account. OUR RECORD IS THE TRUTH: this row decides
    the plan (``gives_access``), and webhooks plus the reconcile job keep it in
    step with the provider.

    The price, interval, amount and provider plan are SNAPSHOTS taken when it
    was made, so editing a price later never changes what an existing
    subscription is charged. ``provider`` + ``account`` say which provider
    account it lives on for its whole life.

    Switching monthly ↔ yearly, and resuming after cancelling, are a NEW row
    that ``replaces`` this one and ``starts_at`` the end of its period: the
    provider can't change a UPI / eMandate subscription in place.
    """

    Status = SubscriptionStatus

    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="billing_subscriptions",
        help_text="The person it is for. Empty when it is an organization's.",
    )
    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="billing_subscriptions",
        help_text="The organization it is for. Empty when it is a person's.",
    )
    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name="subscriptions",
        help_text="The plan it pays for.",
    )
    price = models.ForeignKey(
        PlanPrice,
        on_delete=models.PROTECT,
        related_name="subscriptions",
        help_text="The price row it was bought at.",
    )
    interval = models.CharField(
        max_length=10,
        choices=PlanPrice.Interval.choices,
        help_text="How often it is charged, as bought.",
    )
    amount = models.PositiveIntegerField(
        help_text="What each charge is, in paise, as bought (tax included)."
    )
    currency = models.CharField(max_length=3, help_text="The currency, as bought.")
    provider = models.CharField(
        max_length=20, help_text='The payment provider, e.g. "razorpay".'
    )
    account = models.CharField(
        max_length=32,
        help_text=(
            'The label of the provider account it lives on, e.g. "primary". '
            "It renews there for its whole life."
        ),
    )
    provider_plan_id = models.CharField(
        max_length=64, help_text="The provider's plan it charges."
    )
    provider_subscription_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "The provider's id for it. Empty only between saving this row "
            "and the provider answering."
        ),
    )
    status = models.CharField(
        max_length=20,
        choices=SubscriptionStatus.choices,
        default=SubscriptionStatus.CREATED,
        help_text="The provider's status, as last heard.",
    )
    current_period_start = models.DateTimeField(
        null=True, blank=True, help_text="When the paid period it is in began."
    )
    current_period_end = models.DateTimeField(
        null=True, blank=True, help_text="When the paid period it is in ends."
    )
    next_charge_at = models.DateTimeField(
        null=True, blank=True, help_text="When the provider charges next."
    )
    starts_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When it begins giving the plan. Empty: as soon as it is "
            "authorised. Set for a switch or a resume that begins when the "
            "current period ends."
        ),
    )
    cancel_at_period_end = models.BooleanField(
        default=False,
        help_text="Cancelled, and ends when the paid period does.",
    )
    cancelled_at = models.DateTimeField(
        null=True, blank=True, help_text="When it was cancelled."
    )
    ended_at = models.DateTimeField(
        null=True, blank=True, help_text="When it stopped giving the plan."
    )
    replaces = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="replaced_by",
        help_text="The subscription this one follows (a switch or a resume).",
    )
    started_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who went through checkout for it.",
    )
    last_synced_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When it was last brought in step with the provider.",
    )
    reminder_sent_for = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "The next charge date a renewal reminder already went out for."
        ),
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When it was made."
    )
    updated_at = models.DateTimeField(
        auto_now=True, help_text="When it last changed."
    )

    class Meta:
        db_table = "billing_subscriptions"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="billing_subscription_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "status"],
                condition=Q(user__isnull=False),
                name="billing_sub_user_status",
            ),
            models.Index(
                fields=["organization", "status"],
                condition=Q(organization__isnull=False),
                name="billing_sub_org_status",
            ),
            models.Index(
                fields=["status", "next_charge_at"],
                name="billing_sub_status_charge",
            ),
            models.Index(
                fields=["status", "created_at"],
                name="billing_sub_status_created",
            ),
        ]

    # ---- the rule ----

    def gives_access(self, now=None):
        """Whether this subscription gives its plan at ``now``. See the
        module-level ``gives_access``, which is the rule itself."""
        return gives_access(
            self.status,
            self.starts_at,
            self.current_period_end,
            now or timezone.now(),
        )

    @staticmethod
    def access_q(now=None):
        """``gives_access`` in SQL: the rows that give their plan at ``now``."""
        now = now or timezone.now()
        started = Q(starts_at__isnull=True) | Q(starts_at__lte=now)
        return started & (
            Q(status__in=ACCESS_STATUSES)
            | Q(status=SubscriptionStatus.CANCELLED, current_period_end__gt=now)
        )

    @staticmethod
    def live_q(now=None):
        """``access_q``, plus the ones that will start giving it later: what
        an account's cached rows hold, so a start inside the cache's 300 s is
        right the moment it comes."""
        now = now or timezone.now()
        return Q(status__in=ACCESS_STATUSES) | Q(
            status=SubscriptionStatus.CANCELLED, current_period_end__gt=now
        )

    # ---- whose ----

    @property
    def audience(self):
        return Audience.PERSON if self.user_id else Audience.ORGANIZATION

    @property
    def account_key(self):
        """``(kind, id)``, the shape the caches and the badge use."""
        return _account_key(self)

    @property
    def is_credits(self):
        """Autopay credits (``Plan.kind``): never gives a plan or a feature."""
        return self.plan.kind == CREDITS

    def clean(self):
        _one_account(self)
        if self.plan_id and self.plan.audience != self.audience:
            raise ValidationError(
                f'"{self.plan.name}" is a plan for '
                f"{self.plan.get_audience_display().lower()}."
            )
        if self.plan_id and self.price_id and self.price.plan_id != self.plan_id:
            raise ValidationError("The price belongs to another plan.")

    def __str__(self):
        return (
            f"{self.provider_subscription_id or self.pk} "
            f"({self.status}) → {self.user_id or self.organization_id}"
        )


class Payment(CleanOnSave, BaseUUIDModel):
    """
    One charge, and the RECEIPT for it. The seller is not GST-registered, so a
    receipt is never a tax invoice: no GSTIN, no tax line.

    ``receipt_number`` is given once the money is captured
    (``ReceiptCounter.next_receipt_number``) and never changes after, a refund
    included.
    """

    class Status(models.TextChoices):
        CAPTURED = "captured", "Paid"
        FAILED = "failed", "Failed"
        REFUNDED = "refunded", "Refunded"

    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="billing_payments",
        help_text="The person who was charged. Empty for an organization.",
    )
    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="billing_payments",
        help_text="The organization that was charged. Empty for a person.",
    )
    subscription = models.ForeignKey(
        Subscription,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payments",
        help_text="The subscription it paid for, when there is one.",
    )
    provider = models.CharField(
        max_length=20, help_text='The payment provider, e.g. "razorpay".'
    )
    account = models.CharField(
        max_length=32, help_text="The label of the provider account."
    )
    provider_payment_id = models.CharField(
        max_length=64, unique=True, help_text="The provider's id for the charge."
    )
    amount = models.PositiveIntegerField(
        help_text="How much, in paise (tax included)."
    )
    currency = models.CharField(max_length=3, help_text="The currency.")
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        help_text="Paid, failed or refunded.",
    )
    method = models.CharField(
        max_length=20,
        blank=True,
        help_text='How it was paid, in the provider\'s word: "upi", "card"…',
    )
    method_detail = models.CharField(
        max_length=80,
        blank=True,
        help_text='The masked line a receipt prints, e.g. "Visa •••• 4242".',
    )
    description = models.CharField(
        max_length=200,
        blank=True,
        help_text='What it was for, e.g. "Club Pro, yearly".',
    )
    period_start = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The start of the period it paid for, when known.",
    )
    period_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The end of the period it paid for, when known.",
    )
    paid_at = models.DateTimeField(
        null=True, blank=True, help_text="When the money was captured."
    )
    receipt_number = models.CharField(
        max_length=32,
        unique=True,
        null=True,
        blank=True,
        help_text="Given once it is paid, e.g. GZ-2026-000042. Never reused.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When we first heard of it."
    )
    updated_at = models.DateTimeField(
        auto_now=True, help_text="When it last changed (a refund, say)."
    )

    class Meta:
        db_table = "billing_payments"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="billing_payment_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "created_at"],
                condition=Q(user__isnull=False),
                name="billing_payment_user",
            ),
            models.Index(
                fields=["organization", "created_at"],
                condition=Q(organization__isnull=False),
                name="billing_payment_org",
            ),
        ]

    @property
    def account_key(self):
        return _account_key(self)

    def clean(self):
        _one_account(self)
        if self.status == self.Status.FAILED and self.receipt_number:
            raise ValidationError("A failed payment has no receipt.")

    def __str__(self):
        return self.receipt_number or self.provider_payment_id


class ReceiptCounter(models.Model):
    """
    The last receipt number given in a year. One row per year.

    GAPLESS: ``next_receipt_number`` takes the number under the row's lock,
    inside the transaction that saves the receipt, so a receipt that fails to
    save gives its number back. UNIQUE: two at once queue on the lock.
    """

    year = models.PositiveSmallIntegerField(
        primary_key=True, help_text="The calendar year the numbers belong to."
    )
    last = models.PositiveIntegerField(
        default=0, help_text="The last number given that year; 0 = none yet."
    )

    class Meta:
        db_table = "billing_receipt_counters"
        ordering = ["-year"]

    @classmethod
    def next_receipt_number(cls, year) -> str:
        """
        The next ``<BILLING_RECEIPT_PREFIX>-<year>-<000001>``.

        Must be called inside the transaction that saves the receipt: outside
        one, the number would be spent even if the save after it failed.
        """
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError(
                "next_receipt_number must run inside the transaction that "
                "saves the receipt, or a failed save leaves a gap."
            )
        # INSERT … ON CONFLICT DO NOTHING: the year's first receipt makes the
        # row, and two first receipts at once can't both try.
        cls.objects.bulk_create([cls(year=year, last=0)], ignore_conflicts=True)
        counter = cls.objects.select_for_update().get(year=year)
        counter.last += 1
        counter.save(update_fields=["last"])
        return f"{settings.BILLING_RECEIPT_PREFIX}-{year}-{counter.last:06d}"

    def __str__(self):
        return f"{self.year}: {self.last}"


class ProviderEvent(BaseUUIDModel):
    """
    The webhook log: every delivery a provider made, as it came, once.

    The unique (provider, account, event_id) is what makes a redelivery a
    no-op. ``processed_at`` empty = not applied yet; ``error`` says why one
    could not be.
    """

    provider = models.CharField(
        max_length=20, help_text='The payment provider, e.g. "razorpay".'
    )
    account = models.CharField(
        max_length=32, help_text="The label of the provider account it came to."
    )
    event_id = models.CharField(
        max_length=100, help_text="The provider's id for the delivery."
    )
    event_type = models.CharField(
        max_length=64, help_text='What happened, e.g. "subscription.charged".'
    )
    payload = models.JSONField(
        default=dict, help_text="The body as the provider sent it."
    )
    received_at = models.DateTimeField(
        default=timezone.now, help_text="When it arrived."
    )
    processed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When it was applied. Empty: not yet.",
    )
    error = models.TextField(
        blank=True, help_text="Why it could not be applied, if it couldn't."
    )

    class Meta:
        db_table = "billing_provider_events"
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "account", "event_id"],
                name="billing_provider_event_once",
            ),
        ]
        indexes = [
            models.Index(
                fields=["received_at"],
                condition=Q(processed_at__isnull=True),
                name="billing_event_unprocessed",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} ({self.event_id})"
