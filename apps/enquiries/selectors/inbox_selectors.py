"""
The org's enquiry inbox — reads only, behind ``enquiries.manage``.

Newest first, 20 a page, by an opaque cursor over ``(created_at, id)``: a page
never repeats or skips a row when new enquiries arrive while someone scrolls.
The ``counts`` follow the program / location filters but never the status or
follow-up filter, so the tabs say how many are in each.

FOLLOW-UPS. ``?follow_up=due`` — a reminder is set, not sent, and its time has
come; ``?follow_up=scheduled`` — set, not sent, still ahead. ``counts``
carries ``follow_ups_due`` on the same base as the other counts.

THE EXPORT (``export_rows``) reads the same program / location filters, plus
status and an IST calendar-day range, newest first, at most 5,000.
"""

import base64
import binascii
import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Q
from django.utils import timezone

from apps.enquiries.models import Enquiry
from apps.orgpages.errors import invalid
from utils.validations import is_valid_uuid

PAGE_SIZE = 20
BAD_CURSOR = "This list changed. Refresh and try again."
FOLLOW_UP_FILTERS = ("due", "scheduled")
EXPORT_MAX_ROWS = 5000
IST = ZoneInfo("Asia/Kolkata")
BAD_DATE = "Choose a date as YYYY-MM-DD."


def encode_cursor(enquiry):
    raw = json.dumps([enquiry.created_at.isoformat(), str(enquiry.id)])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(value):
    """``(created_at, id)``, or 400 invalid on ``cursor``."""
    try:
        padded = value + "=" * (-len(value) % 4)
        created_at, enquiry_id = json.loads(base64.urlsafe_b64decode(padded))
        created_at = datetime.fromisoformat(created_at)
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError):
        raise invalid(BAD_CURSOR, "cursor")
    if created_at.tzinfo is None or not is_valid_uuid(str(enquiry_id)):
        raise invalid(BAD_CURSOR, "cursor")
    return created_at, enquiry_id


def _uuid_param(params, field):
    value = (params.get(field) or "").strip()
    if not value:
        return None
    if not is_valid_uuid(value):
        raise invalid("Choose a valid filter.", field)
    return value


def _status_param(params):
    status = (params.get("status") or "").strip()
    if status and status not in Enquiry.Status.values:
        raise invalid("Choose a valid status.", "status")
    return status


def _filtered(organization, params):
    """The org's enquiries narrowed by program and branch."""
    filtered = Enquiry.objects.filter(organization=organization)
    program_id = _uuid_param(params, "program_id")
    if program_id:
        filtered = filtered.filter(program_id=program_id)
    location_id = _uuid_param(params, "location_id")
    if location_id:
        filtered = filtered.filter(location_id=location_id)
    return filtered


def follow_up_due_q(now):
    """Set, not sent, and its time has come."""
    return Q(
        follow_up_at__isnull=False,
        follow_up_sent_at__isnull=True,
        follow_up_at__lte=now,
    )


def follow_up_scheduled_q(now):
    """Set, not sent, still ahead."""
    return Q(
        follow_up_at__isnull=False,
        follow_up_sent_at__isnull=True,
        follow_up_at__gt=now,
    )


def inbox_page(organization, params, now=None):
    """``{items: [Enquiry], next_cursor, counts}`` for GET /enquiries/inbox."""
    now = now or timezone.now()
    status = _status_param(params)
    follow_up = (params.get("follow_up") or "").strip()
    if follow_up and follow_up not in FOLLOW_UP_FILTERS:
        raise invalid("Choose a valid filter.", "follow_up")

    filtered = _filtered(organization, params)

    counts = filtered.aggregate(
        **{
            value: Count("id", filter=Q(status=value))
            for value in Enquiry.Status.values
        },
        follow_ups_due=Count("id", filter=follow_up_due_q(now)),
    )

    rows = filtered.filter(status=status) if status else filtered
    if follow_up == "due":
        rows = rows.filter(follow_up_due_q(now))
    elif follow_up == "scheduled":
        rows = rows.filter(follow_up_scheduled_q(now))
    cursor = (params.get("cursor") or "").strip()
    if cursor:
        created_at, enquiry_id = decode_cursor(cursor)
        rows = rows.filter(
            Q(created_at__lt=created_at)
            | Q(created_at=created_at, id__lt=enquiry_id)
        )

    page = list(
        rows.select_related("follow_up_by__user__profile")
        .order_by("-created_at", "-id")[: PAGE_SIZE + 1]
    )
    has_more = len(page) > PAGE_SIZE
    page = page[:PAGE_SIZE]

    return {
        "items": page,
        "next_cursor": encode_cursor(page[-1]) if has_more and page else None,
        "counts": counts,
    }


def unread_count(organization):
    return Enquiry.objects.filter(
        organization=organization, status=Enquiry.Status.NEW
    ).count()


def org_enquiry(organization, enquiry_id):
    """One enquiry of this org, or None. Another org's reads like a missing one."""
    if not is_valid_uuid(str(enquiry_id)):
        return None
    return (
        Enquiry.objects
        .filter(id=enquiry_id, organization=organization)
        .select_related(
            "notes_updated_by__user__profile",
            "status_changed_by__user__profile",
            "follow_up_by__user__profile",
        )
        .first()
    )


# ---------------------------------------------------------------------
# GET /enquiries/export
# ---------------------------------------------------------------------

def _date_param(params, field):
    value = (params.get(field) or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise invalid(BAD_DATE, field)


def _ist_midnight(day):
    return datetime.combine(day, time.min, tzinfo=IST)


def export_rows(organization, params):
    """
    The org's enquiries for the download: the inbox's program / branch
    filters, ``status``, and ``from`` / ``to`` as IST calendar days, both
    inclusive. Newest first, at most 5,000. A bad date, or ``to`` before
    ``from``, is 400 ``invalid`` on that field.
    """
    status = _status_param(params)
    start = _date_param(params, "from")
    end = _date_param(params, "to")
    if start and end and end < start:
        raise invalid("The end date is before the start date.", "to")

    rows = _filtered(organization, params)
    if status:
        rows = rows.filter(status=status)
    if start:
        rows = rows.filter(created_at__gte=_ist_midnight(start))
    if end:
        rows = rows.filter(created_at__lt=_ist_midnight(end + timedelta(days=1)))

    return list(
        rows.select_related(
            "status_changed_by__user__profile",
            "follow_up_by__user__profile",
        )
        .order_by("-created_at", "-id")[:EXPORT_MAX_ROWS]
    )
