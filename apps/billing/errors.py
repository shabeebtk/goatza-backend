"""
The two ways a plan refuses, and the one shape that refusal reaches a client
in: 403 with ``data.code`` of ``plan_limit`` or ``plan_required``.

WHERE THE MAPPING HAPPENS. ``core.exception_handler`` answers any PlanError
that reaches DRF. Most writes in this app never let it get that far: their
views and mixins catch exceptions themselves (``SquadErrorsMixin``,
``OrgMemberErrorsMixin``, ``PageErrorsMixin``, the ``except Exception`` in the
recruitment, location and highlight views). Each of those maps it explicitly,
``plan_error_response(exc)``, ABOVE its broad branch. A new view that catches
broadly must do the same, or a plan refusal becomes a 500.

A PlanError is an APIException, so it is never mistaken for a PermissionDenied:
a member without a permission and an account without a plan are two different
sentences and two different codes.

The codes are a contract with the frontend. Add one; never rename one.
"""

from rest_framework import status
from rest_framework.exceptions import APIException

from utils.errors import error_body
from utils.response import response_data


class PlanError(APIException):
    """
    ``message`` is a whole sentence for a person. ``limit`` and ``used`` are
    None for a switch.
    """

    status_code = status.HTTP_403_FORBIDDEN
    default_detail = "This isn't included in your plan."
    default_code = "plan_required"

    def __init__(self, account, feature_key, *, message, limit=None, used=None):
        super().__init__(detail=message, code=self.default_code)
        self.account = account
        self.feature_key = str(feature_key)
        self.message = message
        self.limit = limit
        self.used = used

    @property
    def code(self):
        return self.default_code

    def payload(self) -> dict:
        """The response's ``data``. Built when the response is, after any rollback."""
        # entitlements raises these, so it imports this module first.
        from apps.billing.entitlements import Reader

        reader = Reader(self.account)
        feature = reader.feature(self.feature_key)
        plan = reader.plan_info()

        return {
            "code": self.code,
            **error_body(self.message),
            "feature": self.feature_key,
            "feature_name": feature.name,
            "audience": self.account.kind,
            "limit": self.limit,
            "used": self.used,
            "plan": {"key": plan.key, "name": plan.name},
            "upgrade": reader.upgrade_for(feature),
            "pricing_visible": reader.catalog.pricing_visible,
            "subscriptions_open": reader.catalog.subscriptions_open,
        }


class PlanLimitReached(PlanError):
    """The account already has as many as its plan includes."""

    default_code = "plan_limit"


class PlanFeatureRequired(PlanError):
    """The account's plan does not include this at all."""

    default_code = "plan_required"


def plan_error_response(exc):
    return response_data(
        success=False,
        message=exc.message,
        data=exc.payload(),
        status_code=exc.status_code,
    )


# ---------------------------------------------------------------------
# Payments: the refusals of checkout, cancel, switch and resume
# ---------------------------------------------------------------------
#
# A contract with the frontend, like the two above. Add one; never rename one.
#
#   subscriptions_closed 403   payments_unavailable 503   invalid_plan 400
#   wrong_audience 400         invalid_interval 400       already_subscribed 409
#   use_switch 409             use_resume 409             nothing_to_cancel 409
#   nothing_to_switch 409      nothing_to_resume 409      invalid_signature 400
#   forbidden 403              not_found 404              invalid_cursor 400
#   throttled 429
#
# Credits (Phase 4A, apps/credits):
#
#   credits_closed 403         invalid 400 (a ``kind`` that isn't one)
#   invalid_pack 400           not_enough_credits 400 (4B's spends)
#
# ``forbidden`` and ``throttled`` come from DRF's own exceptions, mapped by
# ``views.billing_views.BillingErrorsMixin``; everything else is a BillingError.

class BillingError(Exception):
    """One refusal: a stable ``code``, a sentence for a person, an HTTP status."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def __repr__(self):
        return f"BillingError({self.code!r}, status={self.status})"


def billing_error_response(code, message, status):
    return response_data(
        success=False,
        message=message,
        data={"code": code, **error_body(message)},
        status_code=status,
    )
