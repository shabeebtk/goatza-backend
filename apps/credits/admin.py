"""
The credits admin.

* PACKS are editable: what is for sale is data the founder changes. Every
  save runs ``CreditPack.clean()``. A purchase keeps the price it was bought
  at, so editing a pack never changes one already made.
* LOTS, the LEDGER and PURCHASES are READ-ONLY (no add, no edit, no delete):
  ``credit_service`` is the only writer. Two doors write through it:
    - "Give credits" (the button on Credit lots): a grant lot for one
      account, ``add_lot(source=grant, created_by=<staff>)``, logged;
    - "Mark refunded (duplicate charge)" on purchases: what is left of the
      lot is reversed and the purchase marked refunded. The money itself is
      refunded from the Razorpay dashboard.
"""

import logging
from datetime import timedelta

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import AutocompleteSelect
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.admin import ReadOnlyAdmin, money
from apps.billing.entitlements import account_for_org, account_for_user
from apps.credits.models import (
    CreditLot,
    CreditPack,
    CreditPurchase,
    CreditTransaction,
)
from apps.credits.services import credit_service, purchase_service
from apps.organization.models import Organization

logger = logging.getLogger(__name__)

ACCOUNT_SEARCH = (
    "user__email",
    "user__username",
    "organization__name",
    "organization__username",
)

GRANT_REASON = "Credits from Goatza"
MAX_GRANT = 1_000_000


# ---------------------------------------------------------------------
# Packs
# ---------------------------------------------------------------------

@admin.register(CreditPack)
class CreditPackAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "key",
        "credits",
        "bonus_credits",
        "price",
        "audience",
        "highlight",
        "is_active",
        "sort_order",
    )
    list_editable = ("is_active", "sort_order")
    list_filter = ("is_active", "audience")
    search_fields = ("key", "name")
    ordering = ("sort_order", "key")

    fields = (
        "key",
        "name",
        "credits",
        "bonus_credits",
        "amount",
        "price",
        "currency",
        "audience",
        "highlight",
        "is_active",
        "sort_order",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("price", "created_at", "updated_at")

    @admin.display(description="Reads as")
    def price(self, obj):
        return money(obj.amount, obj.currency)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # Purchases snapshot it, but code and links use the key.
        return fields if obj is None else ("key", *fields)

    def has_delete_permission(self, request, obj=None):
        # A pack that was ever bought is PROTECTed by its purchases; switch it
        # off instead. One never bought can go.
        if obj is not None and obj.purchases.exists():
            return False
        return super().has_delete_permission(request, obj)


# ---------------------------------------------------------------------
# Give credits
# ---------------------------------------------------------------------

class GiveCreditsForm(forms.Form):
    """One account (a person OR an organization), how many, for how long."""

    user = forms.ModelChoiceField(
        queryset=User.objects.all(),
        required=False,
        help_text="The person, OR pick an organization below. Never both.",
    )
    organization = forms.ModelChoiceField(
        queryset=Organization.objects.all(),
        required=False,
        help_text="The organization, OR pick a person above. Never both.",
    )
    credits = forms.IntegerField(min_value=1, max_value=MAX_GRANT)
    expires_in_days = forms.IntegerField(
        min_value=1,
        max_value=3650,
        initial=365,
        help_text="They expire this many days from now.",
    )
    reason = forms.CharField(
        max_length=200,
        help_text=(
            "Why, for whoever looks at this later. Kept on the lot; the "
            f'person\'s history says "{GRANT_REASON}".'
        ),
    )

    def __init__(self, *args, admin_site=None, **kwargs):
        super().__init__(*args, **kwargs)
        if admin_site is not None:
            for name in ("user", "organization"):
                widget = AutocompleteSelect(
                    CreditLot._meta.get_field(name), admin_site
                )
                # A widget set after the field was built has no choices yet.
                widget.choices = self.fields[name].choices
                self.fields[name].widget = widget

    def clean(self):
        data = super().clean()
        if bool(data.get("user")) == bool(data.get("organization")):
            raise forms.ValidationError(
                "Choose a person or an organization, not both."
            )
        return data


# ---------------------------------------------------------------------
# The wallet: read-only
# ---------------------------------------------------------------------

@admin.register(CreditLot)
class CreditLotAdmin(ReadOnlyAdmin):
    change_list_template = "admin/credits/creditlot/change_list.html"

    list_display = (
        "whose",
        "source",
        "credits_remaining",
        "credits_total",
        "expires_at",
        "created_at",
        "reversed_at",
    )
    list_filter = ("source",)
    list_select_related = ("user", "organization")
    search_fields = ACCOUNT_SEARCH
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    fields = (
        "user",
        "organization",
        "source",
        "credits_total",
        "credits_remaining",
        "expires_at",
        "created_at",
        "purchase",
        "payment",
        "subscription",
        "note",
        "reminded_at",
        "reversed_at",
    )

    def has_give_permission(self, request):
        return request.user.has_perm("credits.add_creditlot")

    def get_urls(self):
        return [
            path(
                "give/",
                self.admin_site.admin_view(self.give_view),
                name="credits_creditlot_give",
            ),
            *super().get_urls(),
        ]

    def changelist_view(self, request, extra_context=None):
        extra_context = {
            **(extra_context or {}),
            "can_give": self.has_give_permission(request),
            "give_url": reverse("admin:credits_creditlot_give"),
        }
        return super().changelist_view(request, extra_context)

    def give_view(self, request):
        """
        Give one account credits: a grant lot through ``add_lot`` (the one
        writer), ``created_by`` the staff member. Logged with who, whom and
        how many; never the reason's text.
        """
        if not self.has_give_permission(request):
            raise PermissionDenied
        form = GiveCreditsForm(
            request.POST or None, admin_site=self.admin_site
        )
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            account = (
                account_for_user(data["user"]) if data["user"]
                else account_for_org(data["organization"])
            )
            now = timezone.now()
            lot, _ = credit_service.add_lot(
                account,
                source=CreditLot.Source.GRANT,
                credits=data["credits"],
                expires_at=now + timedelta(days=data["expires_in_days"]),
                reason=GRANT_REASON,
                note=data["reason"],
                created_by=request.user,
                now=now,
            )
            logger.info(
                "[CREDITS] admin grant | staff=%s account=%s:%s credits=%s "
                "lot=%s",
                request.user.pk, account.kind, account.id, data["credits"],
                lot.pk,
            )
            self.message_user(
                request,
                f"Gave {data['credits']:,} credits to "
                f"{data['user'] or data['organization']}, until "
                f"{lot.expires_at:%d %b %Y}.",
                messages.SUCCESS,
            )
            return redirect("admin:credits_creditlot_changelist")

        context = {
            **self.admin_site.each_context(request),
            "title": "Give credits",
            "form": form,
            "opts": self.model._meta,
            "media": self.media + form.media,
        }
        return TemplateResponse(
            request, "admin/credits/creditlot/give.html", context
        )


@admin.register(CreditTransaction)
class CreditTransactionAdmin(ReadOnlyAdmin):
    list_display = (
        "whose",
        "kind",
        "amount",
        "balance_after",
        "reason",
        "created_at",
        "created_by",
    )
    list_filter = ("kind",)
    list_select_related = ("user", "organization", "created_by")
    search_fields = (*ACCOUNT_SEARCH, "reason", "ref_id")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    fields = (
        "user",
        "organization",
        "kind",
        "amount",
        "balance_after",
        "reason",
        "ref_type",
        "ref_id",
        "allocations",
        "refund_of",
        "created_by",
        "created_at",
    )


@admin.register(CreditPurchase)
class CreditPurchaseAdmin(ReadOnlyAdmin):
    list_display = (
        "whose",
        "pack_name",
        "amount_display",
        "status",
        "created_at",
        "paid_at",
        "started_by",
    )
    list_filter = ("status", "pack_key")
    list_select_related = ("user", "organization", "started_by")
    search_fields = (*ACCOUNT_SEARCH, "provider_order_id", "pack_key")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    actions = ["mark_refunded"]
    fields = (
        "user",
        "organization",
        "pack",
        "pack_key",
        "pack_name",
        "credits",
        "bonus_credits",
        "amount_display",
        "currency",
        "status",
        "payment",
        "provider",
        "account_label",
        "provider_order_id",
        "started_by",
        "created_at",
        "paid_at",
    )
    readonly_fields = ("amount_display",)

    def has_refund_permission(self, request):
        # It reverses credits, so it asks for more than looking does.
        return request.user.has_perm("credits.change_creditpurchase")

    @admin.action(
        description="Mark refunded (duplicate charge)", permissions=["refund"]
    )
    def mark_refunded(self, request, queryset):
        done = 0
        for purchase in queryset:
            if purchase_service.mark_refunded(purchase, by=request.user):
                done += 1
        skipped = queryset.count() - done
        note = f" {skipped} skipped (not paid)." if skipped else ""
        self.message_user(
            request,
            f"Marked {done} refunded: what was left of their credits is "
            f"removed.{note} Refund the money itself from the Razorpay "
            f"dashboard.",
            messages.SUCCESS if done else messages.WARNING,
        )
