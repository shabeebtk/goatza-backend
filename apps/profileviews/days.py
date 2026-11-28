"""
The calendar a profile view's ``day`` is counted in: Asia/Kolkata, whatever
``TIME_ZONE`` (UTC) says. The day rule (one row per viewer per profile per
day), the windows and the trend all read it from here.
"""

from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

VIEW_DAY_TIMEZONE = ZoneInfo("Asia/Kolkata")


def view_day(now=None):
    """Today (or ``now``'s day) in Asia/Kolkata."""
    return (now or timezone.now()).astimezone(VIEW_DAY_TIMEZONE).date()


def window_start(days, now=None):
    """The first day of a ``days``-long window that ends today: 7 days is
    today and the six before it."""
    return view_day(now) - timedelta(days=days - 1)
