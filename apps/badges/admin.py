"""
Badges in the Django admin.

  * Badges: editable, with their tiers inline. The counter is a Select of the
    registry (``apps/badges/counters.py``). The key is read-only once saved.
    A challenge's badge is made from its challenge and is read-only here.
  * Challenges: editable. The counter is a Select of the WINDOWABLE counters;
    saving makes or updates the reward badge (``ChallengeService.sync_badge``).
    The slug is read-only once saved. One that players joined can't be
    deleted (unpublish it instead).
  * What players earned (UserBadge), their settings and their challenge
    entries: read-only, for support.

A new or changed badge is earned by existing players at their next
evaluation; the "Evaluate everyone now" action queues it for everyone.
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q

from apps.badges import counters
from apps.badges.models import (
    TIER_RANK,
    Badge,
    BadgeSettings,
    BadgeTier,
    Challenge,
    ChallengeEntry,
    UserBadge,
    rising_problem,
)
from apps.badges.services.challenge_service import ChallengeService

EVALUATION_HELP = (
    "A new or changed badge is earned by existing players at their next "
    "evaluation (a session, a match, or the nightly catch-up). To award it "
    "now, use the “Evaluate everyone now” action on the badge list. A "
    "challenge's badge is made from its challenge: edit the challenge instead."
)

CHALLENGE_HELP = (
    "Players see a challenge on the Training home while it's live, and on the "
    "Challenges page from 30 days before it starts. Everyone who reaches the "
    "target between the dates (their own local dates, both included) "
    "completes it; nobody is ranked. The badge is made for you when you save: "
    "its name, icon and sports follow the challenge."
)


def badge_counter_choices():
    """Every counter but challenge_completed: a challenge's badge is made by code."""
    return counters.choices(exclude=(counters.CHALLENGE_COMPLETED,))


def challenge_counter_choices():
    return counters.choices(windowable=True)


class BadgeAdminForm(forms.ModelForm):
    counter = forms.ChoiceField(choices=badge_counter_choices, help_text="What is counted (from code).")

    class Meta:
        model = Badge
        fields = "__all__"


class BadgeTierForm(forms.ModelForm):
    class Meta:
        model = BadgeTier
        fields = ("tier", "threshold")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The formset checks the whole new set; the model's row-by-row check
        # against the STORED siblings would refuse a set raised in one save.
        self.instance._skip_sibling_check = True


class BadgeTierFormSet(forms.models.BaseInlineFormSet):
    """At least one tier; thresholds strictly rise bronze < silver < gold."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        pairs = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            tier, threshold = data.get("tier"), data.get("threshold")
            if tier in TIER_RANK and threshold is not None:
                pairs.append((tier, threshold))
        if not pairs:
            raise ValidationError("A badge needs at least one tier.")
        problem = rising_problem(pairs)
        if problem:
            raise ValidationError(problem)


class BadgeTierInline(admin.TabularInline):
    model = BadgeTier
    form = BadgeTierForm
    formset = BadgeTierFormSet
    extra = 0
    min_num = 1
    max_num = 3
    fields = ("tier", "threshold")


@admin.register(Badge)
class BadgeAdmin(admin.ModelAdmin):
    form = BadgeAdminForm
    inlines = (BadgeTierInline,)
    list_display = (
        "name", "key", "counter", "param", "tiers_label", "sports_label",
        "is_active", "earned_count",
    )
    list_filter = ("is_active", "counter", "sports")
    search_fields = ("name", "key")
    filter_horizontal = ("sports",)
    actions = ("evaluate_everyone_now",)
    fieldsets = (
        (None, {
            "description": EVALUATION_HELP,
            "fields": (
                "key", "name", "description", "icon", "unit", "unit_singular",
                "counter", "param", "sports", "order", "is_active",
            ),
        }),
        ("Dates", {"fields": ("created_at", "updated_at")}),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = ["created_at", "updated_at"]
        if obj is not None:
            fields.insert(0, "key")
        return fields

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_challenge_badge:
            return False  # made from its challenge: edit the challenge
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_challenge_badge:
            return False
        return super().has_delete_permission(request, obj)

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .annotate(earned_total=Count("earned", distinct=True))
            .prefetch_related("tiers", "sports")
        )

    @admin.display(description="Tiers")
    def tiers_label(self, obj):
        tiers = sorted(obj.tiers.all(), key=lambda tier: TIER_RANK.get(tier.tier, 99))
        return " / ".join(str(tier.threshold) for tier in tiers) or "—"

    @admin.display(description="Sports")
    def sports_label(self, obj):
        names = [sport.name for sport in obj.sports.all()]
        return ", ".join(names) if names else "All sports"

    @admin.display(description="Earned", ordering="earned_total")
    def earned_count(self, obj):
        return obj.earned_total

    @admin.action(description="Evaluate everyone now")
    def evaluate_everyone_now(self, request, queryset):
        from apps.badges.tasks import evaluate_everyone
        from utils.background_jobs import enqueue

        enqueue(evaluate_everyone)
        self.message_user(
            request,
            "Queued: every player is being evaluated against every active badge. "
            "New badges arrive as in-app notifications.",
            messages.SUCCESS,
        )


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserBadge)
class UserBadgeAdmin(ReadOnlyAdmin):
    list_display = ("user", "badge", "tier", "earned_at", "upgraded_at", "seen_at")
    list_filter = ("badge", "tier")
    search_fields = ("user__username", "badge__name", "badge__key")
    list_select_related = ("user", "badge")


@admin.register(BadgeSettings)
class BadgeSettingsAdmin(ReadOnlyAdmin):
    list_display = ("user", "show_on_profile", "updated_at")
    list_filter = ("show_on_profile",)
    search_fields = ("user__username",)


# ---------------------------------------------------------------------------
# challenges
# ---------------------------------------------------------------------------

class ChallengeAdminForm(forms.ModelForm):
    counter = forms.ChoiceField(
        choices=challenge_counter_choices,
        help_text="What is counted between the dates (from code).",
    )

    class Meta:
        model = Challenge
        fields = "__all__"


def _short_date(day) -> str:
    return f"{day.day} {day:%b %Y}"


@admin.register(Challenge)
class ChallengeAdmin(admin.ModelAdmin):
    form = ChallengeAdminForm
    list_display = (
        "name", "dates_label", "counter", "target", "participants", "completed",
        "is_published",
    )
    list_filter = ("is_published", "counter", "sports")
    search_fields = ("name", "slug")
    filter_horizontal = ("sports",)
    fieldsets = (
        (None, {
            "description": CHALLENGE_HELP,
            "fields": (
                "slug", "name", "description", "icon", "counter", "param", "target",
                "unit", "unit_singular", "starts_on", "ends_on", "sports",
                "is_published", "order",
            ),
        }),
        ("Reward", {"fields": ("badge",)}),
        ("Dates", {"fields": ("created_at", "updated_at")}),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = ["badge", "created_at", "updated_at"]
        if obj is not None:
            fields.insert(0, "slug")
        return fields

    def get_queryset(self, request):
        return (
            super().get_queryset(request)
            .annotate(
                participants_total=Count("entries", distinct=True),
                completed_total=Count(
                    "entries", filter=Q(entries__completed_at__isnull=False), distinct=True
                ),
            )
        )

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)  # one at a time, through the guard below
        return actions

    def save_related(self, request, form, formsets, change):
        # The sports are saved here: the badge copies them, so it is synced last.
        super().save_related(request, form, formsets, change)
        ChallengeService.sync_badge(form.instance)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.entries.exists():
            return False  # players joined it: unpublish it instead
        return super().has_delete_permission(request, obj)

    def delete_model(self, request, obj):
        badge_id = obj.badge_id
        obj.delete()
        if badge_id:
            # Nobody joined, so nobody earned it: the badge goes with it.
            Badge.objects.filter(pk=badge_id, earned__isnull=True).delete()

    @admin.display(description="Dates", ordering="starts_on")
    def dates_label(self, obj):
        return f"{_short_date(obj.starts_on)} – {_short_date(obj.ends_on)}"

    @admin.display(description="Participants", ordering="participants_total")
    def participants(self, obj):
        return obj.participants_total

    @admin.display(description="Completed", ordering="completed_total")
    def completed(self, obj):
        return obj.completed_total


class CompletedFilter(admin.SimpleListFilter):
    title = "completed"
    parameter_name = "completed"

    def lookups(self, request, model_admin):
        return (("yes", "Completed"), ("no", "Not completed"))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(completed_at__isnull=False)
        if self.value() == "no":
            return queryset.filter(completed_at__isnull=True)
        return queryset


@admin.register(ChallengeEntry)
class ChallengeEntryAdmin(ReadOnlyAdmin):
    list_display = ("user", "challenge", "joined_at", "completed_at", "value_at_completion")
    list_filter = ("challenge", CompletedFilter)
    search_fields = ("user__username",)
    list_select_related = ("user", "challenge")
