"""
DRF's exception handler, plus one case: a plan refusal.

A ``PlanError`` that reaches DRF answers in the project's own envelope with
everything the client needs to open the upgrade sheet (``data.code`` is
``plan_limit`` or ``plan_required``). Everything else is DRF's default,
byte for byte: the terms and guardian gates, throttles and permission refusals
depend on that shape.

This is the floor, not the enforcement point. Most writes are views that catch
exceptions themselves, and each of those maps a PlanError explicitly — see
apps/billing/errors.py.
"""

from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.views import set_rollback

from apps.billing.errors import PlanError, plan_error_response


def exception_handler(exc, context):
    if isinstance(exc, PlanError):
        # What DRF's own handler does for every exception it answers.
        set_rollback()
        return plan_error_response(exc)

    return drf_exception_handler(exc, context)
