"""
DRF's exception handler, plus two cases: a plan refusal and a rate limit.

A ``PlanError`` that reaches DRF answers in the project's own envelope with
everything the client needs to open the upgrade sheet (``data.code`` is
``plan_limit`` or ``plan_required``).

A ``Throttled`` answers in the envelope too, with ``data.code``
``rate_limited`` and ``data.retry_after`` in seconds. DRF's own sentence
("Request was throttled. Expected available in 45 seconds.") was being shown to
people as it was. The ``Retry-After`` header stays.

Everything else is DRF's default, byte for byte: the terms and guardian gates
and permission refusals depend on that shape.

This is the floor, not the enforcement point. Most writes are views that catch
exceptions themselves, and each of those maps a PlanError explicitly — see
apps/billing/errors.py. Several map ``Throttled`` too, with a sentence about
their own action and the code ``throttled``, which clients already read.
"""

import math

from rest_framework.exceptions import Throttled
from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.views import set_rollback

from apps.billing.errors import PlanError, plan_error_response


def throttled_message(wait):
    """
    "Please wait a minute" only when that is true. Some limits run for an hour
    or a day (password reset, account deletion), and somebody told "a minute"
    would keep trying and keep being refused.
    """
    if wait <= 60:
        period = "a minute"
    elif wait <= 90 * 60:
        period = f"{math.ceil(wait / 60)} minutes"
    else:
        period = f"{math.ceil(wait / 3600)} hours"

    return f"Too many tries. Please wait {period} and try again."


def exception_handler(exc, context):
    if isinstance(exc, PlanError):
        # What DRF's own handler does for every exception it answers.
        set_rollback()
        return plan_error_response(exc)

    response = drf_exception_handler(exc, context)

    if isinstance(exc, Throttled):
        # Only the body changes: DRF has already set the Retry-After header.
        wait = int(exc.wait or 0)
        response.data = {
            "success": False,
            "message": throttled_message(wait),
            "data": {"code": "rate_limited", "retry_after": wait},
        }

    return response
