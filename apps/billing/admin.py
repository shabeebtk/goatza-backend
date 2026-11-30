"""
The founder's switchboard.

Everything here is editable on purpose — that is the point of the app — and
every save runs the model's ``clean()`` (``CleanOnSave``), so a form, the
changelist's editable columns and an action are all held to the same rules.
Saving also clears the caches and re-syncs the Pro badge (``signals.py``), so a
change is live as soon as it is saved.

What can't change once it exists is what other rows depend on: a feature's or a
plan's key and audience, and whose grant a grant is.

PAYMENTS ARE THE EXCEPTION, at the bottom: subscriptions, payments, webhook
events and provider plans are READ-ONLY here. Money is never edited by hand;
the provider and the payment services write those rows, and a refund for a
duplicate charge is made from the Razorpay dashboard.
"""

import json

from django import forms
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.html import format_html

from apps.billing.catalog import FeatureKey
from apps.billing.models import (
    BillingSettings,
    Feature,
    FeatureOverride,
    Payment,
    Plan,
    PlanFeature,
    PlanGrant,
    PlanPrice,
    ProviderEvent,
    ProviderPlan,
    Subscription,
)
from apps.billing.payments.base import ProviderError
from apps.billing.payments.registry import provider_for
from apps.billing.services.grant_service import (
    end_grant,
    end_override,
    ensure_plan_features,
)


def money(amount, currency):
    """Minor units as people read them: 9900 INR → "₹99.00"."""
    if amount is None:
        return "—"
    symbol = "₹" if currency == "INR" else f"{currency} "
    return f"{symbol}{amount / 100:,.2f}"


# ---------------------------------------------------------------------
# The switchboard
# ---------------------------------------------------------------------

@admin.register(BillingSettings)
class BillingSettingsAdmin(admin.ModelAdmin):
    """One row, so the list is skipped: opening it opens the switches."""

    fieldsets = (
        ("Plans", {
            "fields": ("plans_live", "pricing_visible", "subscriptions_open"),
        }),
        ("Credits and boosts (Phase 4)", {
            "description": (
                "Turn these two on together, once boosts are built (Phase "
                "4B). Until credits_open is on, nobody sees or gets credits."
            ),
            "fields": ("credits_open", "boosts_open"),
        }),
        (None, {"fields": ("updated_at",)}),
    )
    readonly_fields = ("updated_at",)

    def changelist_view(self, request, extra_context=None):
        solo = BillingSettings.get_solo()
        return redirect(
            reverse("admin:billing_billingsettings_change", args=[solo.pk])
        )

    def has_add_permission(self, request):
        return not BillingSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


# ---------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------

class FeatureForm(forms.ModelForm):
    class Meta:
        model = Feature
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2, "cols": 70}),
            "limit_message": forms.Textarea(attrs={"rows": 3, "cols": 70}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only on "add": the key is read-only once the feature exists.
        if "key" in self.fields:
            self.fields["key"].widget = forms.Select(choices=FeatureKey.choices)


@admin.register(Feature)
class FeatureAdmin(admin.ModelAdmin):
    form = FeatureForm

    list_display = (
        "key",
        "name",
        "audience",
        "kind",
        "enforced",
        "is_available",
        "show_on_pricing",
        "default_value",
    )
    list_editable = ("enforced", "is_available", "show_on_pricing")
    list_filter = ("audience", "kind", "enforced", "is_available")
    search_fields = ("key", "name")
    ordering = ("audience", "sort_order", "key")
    list_per_page = 50

    readonly_fields = ("updated_at",)

    fieldsets = (
        (None, {
            "fields": ("key", "audience", "kind", "name", "description"),
        }),
        ("Switches", {
            "fields": ("enforced", "is_available"),
        }),
        ("While plans are off (how the app works today)", {
            "fields": ("default_enabled", "default_limit"),
        }),
        ("Words", {
            "fields": ("unit", "unit_singular", "limit_message"),
        }),
        ("Pricing page", {
            "fields": ("show_on_pricing", "sort_order"),
        }),
        (None, {
            "fields": ("updated_at",),
        }),
    )

    @admin.display(description="Default (plans off)")
    def default_value(self, obj):
        if obj.is_limit:
            if obj.default_limit is None:
                return "No limit"
            return f"{obj.default_limit} {obj.unit}"
        return "On" if obj.default_enabled else "Off"

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # Plans already hold values for it under this key, audience and kind.
        return fields if obj is None else ("key", "audience", "kind", *fields)


# ---------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------

class PlanFeatureForm(forms.ModelForm):
    """Greys out the half that means nothing for this kind of feature."""

    class Meta:
        model = PlanFeature
        fields = ("enabled", "limit", "display")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.feature_id:
            return
        if self.instance.feature.is_limit:
            self.fields["enabled"].disabled = True
            self.fields["limit"].widget.attrs["placeholder"] = "no limit"
        else:
            self.fields["limit"].disabled = True


class PlanFeatureInline(admin.TabularInline):
    """
    What this plan includes, one row per feature. Rows can't be added or
    removed: every feature of the audience has one (``ensure_plan_features``
    fills in any that are missing when the plan is saved).
    """

    model = PlanFeature
    form = PlanFeatureForm
    extra = 0
    fields = ("feature_name", "feature_kind", "enabled", "limit", "display")
    readonly_fields = ("feature_name", "feature_kind")
    ordering = ("feature__sort_order", "feature__key")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("feature", "plan")

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Feature")
    def feature_name(self, obj):
        soon = "" if obj.feature.is_available else " (soon)"
        return f"{obj.feature.name}{soon}"

    @admin.display(description="Kind")
    def feature_kind(self, obj):
        if obj.feature.is_limit:
            return f"Limit ({obj.feature.unit})"
        return "Switch"


class PlanPriceFormSet(forms.BaseInlineFormSet):
    def clean(self):
        """Two new active rows alike would only be caught by the database."""
        super().clean()
        seen = set()
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE") or not data.get("is_active"):
                continue
            key = ((data.get("currency") or "").upper(), data.get("interval"))
            if key in seen:
                raise forms.ValidationError(
                    "A plan has one active price per currency and interval."
                )
            seen.add(key)


class PlanPriceInline(admin.TabularInline):
    model = PlanPrice
    formset = PlanPriceFormSet
    extra = 0
    fields = ("currency", "interval", "amount", "in_rupees", "is_active")
    readonly_fields = ("in_rupees",)

    @admin.display(description="Reads as")
    def in_rupees(self, obj):
        return money(obj.amount, obj.currency)


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    """
    Membership plans (Free / Pro) and credits plans (monthly autopay credits,
    ``Plan.kind``). A credits plan has no feature values, only a monthly
    price and its ``monthly_credits``; ``Plan.clean`` holds the rules.
    """

    list_display = (
        "name",
        "key",
        "kind",
        "audience",
        "tier",
        "monthly_credits",
        "is_default",
        "is_public",
        "sort_order",
    )
    list_filter = ("kind", "audience", "tier", "is_public")
    search_fields = ("key", "name")
    ordering = ("kind", "audience", "sort_order", "key")

    fields = (
        "key",
        "kind",
        "audience",
        "name",
        "tagline",
        "tier",
        "monthly_credits",
        "is_default",
        "is_public",
        "sort_order",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("created_at", "updated_at")

    inlines = [PlanFeatureInline, PlanPriceInline]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # The kind too: its subscriptions and values were made for it.
        return fields if obj is None else ("key", "kind", "audience", *fields)

    def get_inlines(self, request, obj):
        # A credits plan includes no features: only its price is edited.
        if obj is not None and obj.is_credits:
            return [PlanPriceInline]
        return super().get_inlines(request, obj)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        # A new plan, or a feature added since: its rows appear on this page.
        ensure_plan_features(form.instance)


# ---------------------------------------------------------------------
# Grants and overrides
# ---------------------------------------------------------------------

class ActiveNowFilter(admin.SimpleListFilter):
    title = "active now"
    parameter_name = "active"

    def lookups(self, request, model_admin):
        return (("yes", "Yes"), ("no", "No"))

    def queryset(self, request, queryset):
        active = queryset.model.active_q()
        if self.value() == "yes":
            return queryset.filter(active)
        if self.value() == "no":
            return queryset.exclude(pk__in=queryset.filter(active).values("pk"))
        return queryset


class AccountRowAdmin(admin.ModelAdmin):
    """
    Shared by the two per-account tables. Whose row it is can't change once it
    exists: give the other account its own, so both histories stay true.
    """

    autocomplete_fields = ("user", "organization")
    search_fields = (
        "user__email",
        "user__username",
        "organization__name",
        "organization__username",
        "reason",
    )
    list_select_related = ("user", "organization", "created_by")
    actions = ["end_now"]

    @admin.display(description="Account")
    def account(self, obj):
        return obj.user or obj.organization

    @admin.display(boolean=True, description="Active now")
    def active_now(self, obj):
        return obj.is_active

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields if obj is None else ("user", "organization", *fields)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def end_row(self, obj):
        raise NotImplementedError

    @admin.action(description="End now", permissions=["change"])
    def end_now(self, request, queryset):
        # One by one, not update(): the save is what clears the account's
        # cache and takes its badge away.
        ended = 0
        for obj in queryset:
            if not obj.is_over:
                self.end_row(obj)
                ended += 1
        self.message_user(request, f"Ended {ended}.")


@admin.register(PlanGrant)
class PlanGrantAdmin(AccountRowAdmin):
    list_display = (
        "account",
        "plan",
        "active_now",
        "starts_at",
        "ends_at",
        "revoked_at",
        "reason",
        "created_by",
    )
    list_filter = (ActiveNowFilter, "plan")
    list_select_related = ("user", "organization", "plan", "created_by")
    date_hierarchy = "starts_at"
    ordering = ("-starts_at",)

    fields = (
        "user",
        "organization",
        "plan",
        "starts_at",
        "ends_at",
        "reason",
        "revoked_at",
        "created_by",
        "created_at",
    )
    readonly_fields = ("revoked_at", "created_by", "created_at")

    def end_row(self, obj):
        end_grant(obj)


@admin.register(FeatureOverride)
class FeatureOverrideAdmin(AccountRowAdmin):
    list_display = (
        "account",
        "feature",
        "value",
        "active_now",
        "ends_at",
        "reason",
        "created_by",
    )
    list_filter = (ActiveNowFilter, "feature")
    list_select_related = ("user", "organization", "feature", "created_by")
    ordering = ("-created_at",)

    fields = (
        "user",
        "organization",
        "feature",
        "enabled",
        "limit",
        "no_limit",
        "ends_at",
        "reason",
        "created_by",
        "created_at",
    )
    readonly_fields = ("created_by", "created_at")

    @admin.display(description="Value")
    def value(self, obj):
        if obj.feature.is_limit:
            return "No limit" if obj.no_limit else obj.limit
        return "On" if obj.enabled else "Off"

    def end_row(self, obj):
        end_override(obj)


# ---------------------------------------------------------------------
# Payments: read-only
# ---------------------------------------------------------------------

class ReadOnlyAdmin(admin.ModelAdmin):
    """
    Look, never touch: no add, no edit, no delete. Without the change
    permission Django shows every field read-only and drops the save buttons.
    """

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Account")
    def whose(self, obj):
        return obj.user or obj.organization

    @admin.display(description="Provider / account")
    def provider_account(self, obj):
        return f"{obj.provider} / {obj.account}"

    @admin.display(description="Amount")
    def amount_display(self, obj):
        return money(obj.amount, obj.currency)


@admin.register(Subscription)
class SubscriptionAdmin(ReadOnlyAdmin):
    # Each one is an HTTP call of up to 10 s; more than this would outlive the
    # request.
    SYNC_LIMIT = 10

    list_display = (
        "whose",
        "plan",
        "interval",
        "amount_display",
        "status",
        "current_period_end",
        "cancel_at_period_end",
        "provider_account",
    )
    list_filter = ("status", "provider", "account")
    list_select_related = ("user", "organization", "plan")
    search_fields = (
        "provider_subscription_id",
        "user__email",
        "user__username",
        "organization__name",
        "organization__username",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    actions = ["sync_from_provider"]

    fieldsets = (
        (None, {
            "fields": ("user", "organization", "plan", "price", "status"),
        }),
        ("What was bought", {
            "fields": ("interval", "amount_display", "currency"),
        }),
        ("Periods", {
            "fields": (
                "starts_at",
                "current_period_start",
                "current_period_end",
                "next_charge_at",
                "cancel_at_period_end",
                "cancelled_at",
                "ended_at",
            ),
        }),
        ("Provider", {
            "fields": (
                "provider",
                "account",
                "provider_plan_id",
                "provider_subscription_id",
                "last_synced_at",
            ),
        }),
        ("History", {
            "fields": (
                "replaces",
                "started_by",
                "reminder_sent_for",
                "created_at",
                "updated_at",
            ),
        }),
    )
    readonly_fields = ("amount_display",)

    def has_sync_permission(self, request):
        # Syncing writes the provider's truth onto the row, so it asks for
        # more than looking does.
        return request.user.has_perm("billing.change_subscription")

    @admin.action(description="Sync from provider", permissions=["sync"])
    def sync_from_provider(self, request, queryset):
        """
        Asks the provider for each selected subscription and applies what it
        answered (``subscription_service.apply_state``: the same rules as a
        webhook, terminal states kept). Nothing here is typed by hand.
        """
        from apps.billing.services.subscription_service import apply_state

        rows = list(queryset.order_by("-created_at")[: self.SYNC_LIMIT + 1])
        if len(rows) > self.SYNC_LIMIT:
            self.message_user(
                request,
                f"Only the first {self.SYNC_LIMIT} were checked. Select fewer "
                f"to check the rest.",
                messages.WARNING,
            )
            rows = rows[: self.SYNC_LIMIT]

        for row in rows:
            if not row.provider_subscription_id:
                self.message_user(
                    request,
                    f"{row.pk}: never reached the provider, nothing to check.",
                    messages.WARNING,
                )
                continue
            try:
                remote = provider_for(row).fetch_subscription(
                    row.provider_subscription_id
                )
            except ProviderError as exc:
                self.message_user(
                    request,
                    f"{row.provider_subscription_id}: {exc.message}",
                    messages.ERROR,
                )
                continue
            before = row.status
            applied = apply_state(row, remote, source="admin")
            if applied.status == before:
                outcome = f"still {applied.status}"
            else:
                outcome = f"{before} → {applied.status}"
            if applied.status != remote.status:
                outcome += f" (the provider says {remote.status}; kept)"
            self.message_user(
                request,
                f"{remote.id}: synced, {outcome}.",
                messages.SUCCESS,
            )


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdmin):
    list_display = (
        "receipt_number",
        "whose",
        "amount_display",
        "status",
        "method_detail",
        "paid_at",
        "provider_account",
    )
    list_filter = ("status", "provider", "account")
    list_select_related = ("user", "organization")
    search_fields = (
        "receipt_number",
        "provider_payment_id",
        "user__email",
        "user__username",
        "organization__name",
        "organization__username",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at",)

    fields = (
        "receipt_number",
        "user",
        "organization",
        "subscription",
        "status",
        "amount_display",
        "currency",
        "method",
        "method_detail",
        "description",
        "period_start",
        "period_end",
        "paid_at",
        "provider",
        "account",
        "provider_payment_id",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("amount_display",)


@admin.register(ProviderEvent)
class ProviderEventAdmin(ReadOnlyAdmin):
    list_display = (
        "event_type",
        "event_id",
        "provider_account",
        "received_at",
        "processed_at",
        "failed",
    )
    list_filter = (
        "provider",
        "account",
        "event_type",
        ("processed_at", admin.EmptyFieldListFilter),
    )
    search_fields = ("event_id", "event_type")
    date_hierarchy = "received_at"
    ordering = ("-received_at",)

    fields = (
        "provider",
        "account",
        "event_id",
        "event_type",
        "received_at",
        "processed_at",
        "error",
        "payload_pretty",
    )
    readonly_fields = ("payload_pretty",)

    @admin.display(boolean=True, description="Error")
    def failed(self, obj):
        return bool(obj.error)

    @admin.display(description="Payload")
    def payload_pretty(self, obj):
        text = json.dumps(
            obj.payload, indent=2, sort_keys=True, ensure_ascii=False
        )
        return format_html(
            '<pre style="white-space: pre-wrap; margin: 0;">{}</pre>', text
        )


@admin.register(ProviderPlan)
class ProviderPlanAdmin(ReadOnlyAdmin):
    list_display = (
        "provider_plan_id",
        "price",
        "provider_account",
        "amount_display",
        "interval",
        "created_at",
    )
    list_filter = ("provider", "account", "interval")
    list_select_related = ("price",)
    search_fields = ("provider_plan_id",)
    ordering = ("-created_at",)

    fields = (
        "price",
        "provider",
        "account",
        "provider_plan_id",
        "amount_display",
        "currency",
        "interval",
        "created_at",
    )
    readonly_fields = ("amount_display",)
