"""
Boosts: credits spent to show ONE thing to more of the right people, for 3, 7
or 14 days, always labelled Promoted.

The four things a boost can be of (``TargetType``):

  * a TRIAL — an organization's recruitment;
  * a POST — a person's or an organization's;
  * a PAGE — an organization's profile page;
  * a PROFILE — a person's.

A boost NEVER changes organic ranking, search, an applicant list or any
profile (Plans rule 6). It only fills separate, labelled Promoted slots
(``selectors/delivery.py``).

  * ``BoostPrice`` — what each type costs for each length, in credits. Data:
    edited in the admin.
  * ``Boost`` — one boost: who paid (the account), what it is of (exactly one
    target column, matching ``target_type``: a DB check), the price paid and
    the ledger row that paid it, the audience, and where it is in its life.
    AT MOST ONE ACTIVE BOOST PER TARGET: a partial unique constraint per
    target column, which is also what turns a double tap into one boost.
  * ``BoostView`` — one viewer's day with a boost: seen (an impression) and
    maybe tapped. What the results are counted from.

``services/boost_service.py`` is the only writer of boosts; credits move only
through ``apps.credits.services.credit_service``.
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.billing.models import (
    EXACTLY_ONE_ACCOUNT,
    ONE_ACCOUNT_MESSAGE,
    CleanOnSave,
)
from apps.credits.models import CreditTransaction
from apps.organization.models import Organization
from apps.posts.models import Post
from apps.recruitments.models import Recruitment
from shared.models import BaseUUIDModel


class TargetType(models.TextChoices):
    TRIAL = "trial", "Trial"
    POST = "post", "Post"
    PAGE = "page", "Club page"
    PROFILE = "profile", "Profile"


# The target column each type fills. Exactly one is set (a DB check).
TARGET_FIELDS = {
    TargetType.TRIAL: "recruitment",
    TargetType.POST: "post",
    TargetType.PAGE: "page_org",
    TargetType.PROFILE: "profile_user",
}

BOOST_DAYS = (3, 7, 14)


def _only_target(target_type):
    """The DB-check clause: this type's column set, every other one empty."""
    clause = Q(target_type=target_type)
    for kind, field in TARGET_FIELDS.items():
        clause &= Q(**{f"{field}__isnull": kind != target_type})
    return clause


class BoostPrice(CleanOnSave, BaseUUIDModel):
    """What one type of boost costs for one length, in credits."""

    target_type = models.CharField(
        max_length=10, choices=TargetType.choices, help_text="What is boosted."
    )
    days = models.PositiveSmallIntegerField(
        choices=[(days, f"{days} days") for days in BOOST_DAYS],
        help_text="How long it runs.",
    )
    credits = models.PositiveIntegerField(help_text="The price, in credits. 1 or more.")
    is_active = models.BooleanField(
        default=True,
        help_text="Off: this length can't be bought for this type.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "boosts_prices"
        ordering = ["target_type", "days"]
        constraints = [
            models.UniqueConstraint(
                fields=["target_type", "days"], name="boosts_price_once"
            ),
            models.CheckConstraint(
                condition=Q(credits__gte=1), name="boosts_price_credits_min"
            ),
        ]

    def clean(self):
        if not self.credits or self.credits < 1:
            raise ValidationError("A boost costs at least 1 credit.")

    def __str__(self):
        return f"{self.get_target_type_display()} · {self.days} days · {self.credits}"


class Boost(CleanOnSave, BaseUUIDModel):
    """One boost. Written only by ``services/boost_service.py``."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        ENDED = "ended", "Ended"
        CANCELLED = "cancelled", "Cancelled (by the owner)"
        STOPPED = "stopped", "Stopped"

    class StopReason(models.TextChoices):
        NONE = "", "—"
        TARGET_UNAVAILABLE = "target_unavailable", "What it promoted is no longer available"
        ADMIN = "admin", "Stopped by Goatza"

    TargetType = TargetType

    # ── who paid ──
    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="paid_boosts",
        help_text="The person who paid. Empty when an organization did.",
    )
    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="paid_boosts",
        help_text="The organization that paid. Empty when a person did.",
    )
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who started it (for a club, the member).",
    )

    # ── what it is of: exactly one, matching target_type ──
    target_type = models.CharField(max_length=10, choices=TargetType.choices)
    recruitment = models.ForeignKey(
        Recruitment, null=True, blank=True, on_delete=models.CASCADE,
        related_name="boosts",
    )
    post = models.ForeignKey(
        Post, null=True, blank=True, on_delete=models.CASCADE,
        related_name="boosts",
    )
    page_org = models.ForeignKey(
        Organization, null=True, blank=True, on_delete=models.CASCADE,
        related_name="page_boosts",
    )
    profile_user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.CASCADE,
        related_name="profile_boosts",
    )

    # ── what was bought ──
    days = models.PositiveSmallIntegerField(help_text="How long it was bought for.")
    credits = models.PositiveIntegerField(help_text="The price paid, in credits.")
    debit = models.ForeignKey(
        CreditTransaction,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The ledger row that paid for it.",
    )
    audience = models.JSONField(
        default=dict,
        help_text=(
            "Who it is shown to: radius_km, the centre (and every point of a "
            "trial), sport_ids / same_sport, who."
        ),
    )
    title = models.CharField(
        max_length=140, help_text="What it promoted, as it was when bought."
    )

    # ── its life ──
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.ACTIVE
    )
    stop_reason = models.CharField(
        max_length=24, choices=StopReason.choices, default="", blank=True
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    refunded_credits = models.PositiveIntegerField(default=0)
    pushes_sent = models.PositiveIntegerField(default=0)
    audience_estimate = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "boosts"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=EXACTLY_ONE_ACCOUNT,
                name="boosts_user_or_org",
                violation_error_message=ONE_ACCOUNT_MESSAGE,
            ),
            models.CheckConstraint(
                condition=(
                    _only_target(TargetType.TRIAL)
                    | _only_target(TargetType.POST)
                    | _only_target(TargetType.PAGE)
                    | _only_target(TargetType.PROFILE)
                ),
                name="boosts_one_target_matching_type",
            ),
            # At most ONE active boost per target. Also what makes a double
            # tap one boost: the second insert fails here.
            *[
                models.UniqueConstraint(
                    fields=[field],
                    condition=Q(status="active"),
                    name=f"boosts_one_active_{kind}",
                )
                for kind, field in (
                    ("trial", "recruitment"),
                    ("post", "post"),
                    ("page", "page_org"),
                    ("profile", "profile_user"),
                )
            ],
        ]
        indexes = [
            models.Index(fields=["status", "ends_at"], name="boosts_status_ends"),
            models.Index(
                fields=["user", "-created_at"],
                condition=Q(user__isnull=False),
                name="boosts_user_created",
            ),
            models.Index(
                fields=["organization", "-created_at"],
                condition=Q(organization__isnull=False),
                name="boosts_org_created",
            ),
        ]

    @property
    def account_key(self):
        if self.user_id:
            return PERSON, self.user_id
        return ORGANIZATION, self.organization_id

    @property
    def target_id(self):
        return getattr(self, f"{TARGET_FIELDS[self.target_type]}_id")

    @property
    def target(self):
        return getattr(self, TARGET_FIELDS[self.target_type])

    def clean(self):
        if bool(self.user_id) == bool(self.organization_id):
            raise ValidationError(ONE_ACCOUNT_MESSAGE)

    def __str__(self):
        return f"{self.target_type} · {self.title} ({self.status})"


class BoostView(BaseUUIDModel):
    """
    One viewer's day with one boost: an impression, and maybe a tap.
    ``viewer_key`` is "u:<user id>" or "o:<org id>", the profile views'
    spelling; ``day`` is the IST calendar day.
    """

    boost = models.ForeignKey(Boost, on_delete=models.CASCADE, related_name="views")
    viewer_key = models.CharField(max_length=48)
    day = models.DateField()
    tapped = models.BooleanField(default=False)
    first_at = models.DateTimeField(default=timezone.now)
    tapped_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "boosts_views"
        constraints = [
            models.UniqueConstraint(
                fields=["boost", "viewer_key", "day"], name="boosts_view_once_a_day"
            ),
        ]
        indexes = [models.Index(fields=["boost", "day"], name="boosts_view_day")]

    def __str__(self):
        return f"{self.boost_id} · {self.viewer_key} · {self.day}"
