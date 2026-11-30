"""
The calendar a boost's day is counted in: Asia/Kolkata, whatever ``TIME_ZONE``
(UTC) says. The results (``BoostView.day``), the frequency caps and the pacing
all read it from here, so "today" means one thing for a boost.
"""

from zoneinfo import ZoneInfo

from django.utils import timezone

BOOST_DAY_TIMEZONE = ZoneInfo("Asia/Kolkata")


def boost_day(now=None):
    """Today (or ``now``'s day) in Asia/Kolkata."""
    return (now or timezone.now()).astimezone(BOOST_DAY_TIMEZONE).date()
