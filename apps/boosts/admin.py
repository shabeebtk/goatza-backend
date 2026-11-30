"""
The boosts admin.

* PRICES are editable: what a boost costs is data the founder changes. A boost
  keeps the price it was bought at.
* BOOSTS are read-only (no add, no edit, no delete): ``boost_service`` is the
  only writer. Two actions stop an active one through it:
    - "Stop and refund unused days" — the owner's own refund rule;
    - "Stop and refund in full" — for a boost of something against the rules.
  Both are ``stop(…, reason="admin")`` and say how many credits went back. The
  owner hears through a BOOST_STOPPED notification (``boost_notifications``).
* BoostView (impressions and taps) is not in the admin: it is counted, not
  read row by row.
"""

from django.contrib import admin, messages

from apps.billing.admin import ReadOnlyAdmin
from apps.boosts.models import Boost, BoostPrice
from apps.boosts.services import boost_service


@admin.register(BoostPrice)
class BoostPriceAdmin(admin.ModelAdmin):
    list_display = ("target_type", "days", "credits", "is_active", "updated_at")
    list_editable = ("credits", "is_active")
    list_filter = ("target_type", "is_active")
    ordering = ("target_type", "days")
    fields = ("target_type", "days", "credits", "is_active", "updated_at")
    readonly_fields = ("updated_at",)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # A price row IS its (type, days): change the credits, not what it is.
        return fields if obj is None else ("target_type", "days", *fields)


@admin.register(Boost)
class BoostAdmin(ReadOnlyAdmin):
    list_display = (
        "title",
        "target_type",
        "whose",
        "status",
        "days",
        "credits",
        "refunded_credits",
        "starts_at",
        "ends_at",
    )
    list_filter = ("status", "target_type", "stop_reason")
    list_select_related = ("user", "organization")
    search_fields = ("title",)
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    actions = ["stop_refund_unused", "stop_refund_in_full"]
    fields = (
        "title",
        "target_type",
        "recruitment",
        "post",
        "page_org",
        "profile_user",
        "user",
        "organization",
        "created_by",
        "status",
        "stop_reason",
        "days",
        "credits",
        "refunded_credits",
        "debit",
        "audience",
        "audience_estimate",
        "pushes_sent",
        "starts_at",
        "ends_at",
        "ended_at",
        "created_at",
    )

    def has_stop_permission(self, request):
        # It moves credits, so it asks for more than looking does.
        return request.user.has_perm("boosts.change_boost")

    def _stop(self, request, queryset, *, refund_all):
        from apps.boosts.services.boost_notifications import notify_stopped

        stopped, refunded = 0, 0
        for boost in queryset.filter(status=Boost.Status.ACTIVE):
            row = boost_service.stop(boost, reason=Boost.StopReason.ADMIN, refund_all=refund_all)
            if row is not None:
                stopped += 1
                refunded += row.refunded_credits
                notify_stopped(row)
        skipped = queryset.count() - stopped
        note = f" {skipped} skipped (not active)." if skipped else ""
        self.message_user(
            request,
            f"Stopped {stopped}; {refunded:,} credits went back.{note}",
            messages.SUCCESS if stopped else messages.WARNING,
        )

    @admin.action(description="Stop and refund unused days", permissions=["stop"])
    def stop_refund_unused(self, request, queryset):
        self._stop(request, queryset, refund_all=False)

    @admin.action(description="Stop and refund in full", permissions=["stop"])
    def stop_refund_in_full(self, request, queryset):
        self._stop(request, queryset, refund_all=True)
