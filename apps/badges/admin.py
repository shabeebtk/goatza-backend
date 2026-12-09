"""
Badges in the Django admin.

  * Badges: editable, with their tiers inline. The counter is a Select of the
    registry (``apps/badges/counters.py``). The key is read-only once saved.
  * What players earned (UserBadge) and their settings: read-only, for support.

A new or changed badge is earned by existing players at their next
evaluation; the "Evaluate everyone now" action queues it for everyone.
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count

from apps.badges import counters
from apps.badges.models import (
    TIER_RANK,
    Badge,
    BadgeSettings,
    BadgeTier,
    UserBadge,
    rising_problem,
)

EVALUATION_HELP = (
    "A new or changed badge is earned by existing players at their next "
    "evaluation (a session, a match, or the nightly catch-up). To award it "
    "now, use the “Evaluate everyone now” action on the badge list."
)


class BadgeAdminForm(forms.ModelForm):
    counter = forms.ChoiceField(choices=counters.choices, help_text="What is counted (from code).")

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
