"""
Where activity comes from: one function per source, each answering the set of
``(iso_year, iso_week)`` pairs with activity in it.

Plain functions, and every model is imported INSIDE them (the billing/usage.py
pattern), so neither matches nor training imports this app at module level and
this app imports neither of them.

Adding a source = one function here and one entry in ``SOURCES``.
"""

from django.db.models import Count
from django.db.models.functions import ExtractIsoYear, ExtractWeek


def _weeks(queryset, date_field):
    # Grouped in the database, one query. order_by() drops Meta.ordering,
    # which would otherwise join the SELECT and defeat the DISTINCT.
    return set(
        queryset
        .order_by()
        .annotate(
            iso_year=ExtractIsoYear(date_field),
            iso_week=ExtractWeek(date_field),
        )
        .values_list("iso_year", "iso_week")
        .distinct()
    )


def match_weeks(user) -> set:
    """Weeks with a PLAYED, not deleted diary entry, by the match DATE."""
    from apps.matches.models import MatchEntry

    return _weeks(
        MatchEntry.objects.filter(
            user=user,
            status=MatchEntry.Status.PLAYED,
            is_deleted=False,
        ),
        "date",
    )


def training_weeks(user) -> set:
    """Weeks with a not deleted training session, by its LOCAL date."""
    from apps.training.models import TrainingSession

    return _weeks(
        TrainingSession.objects.filter(user=user, is_deleted=False),
        "local_date",
    )


SOURCES = (match_weeks, training_weeks)


def day_counts(user, start, end) -> dict:
    """
    ``{date: {"training": n, "matches": n}}`` for the days in [start, end]
    that had any activity. For the week dots and the calendar. Two grouped
    queries.
    """
    from apps.matches.models import MatchEntry
    from apps.training.models import TrainingSession

    days = {}

    sessions = (
        TrainingSession.objects
        .filter(
            user=user, is_deleted=False,
            local_date__gte=start, local_date__lte=end,
        )
        .order_by()
        .values("local_date")
        .annotate(n=Count("id"))
    )
    for row in sessions:
        days.setdefault(row["local_date"], {"training": 0, "matches": 0})
        days[row["local_date"]]["training"] = row["n"]

    matches = (
        MatchEntry.objects
        .filter(
            user=user, status=MatchEntry.Status.PLAYED, is_deleted=False,
            date__gte=start, date__lte=end,
        )
        .order_by()
        .values("date")
        .annotate(n=Count("id"))
    )
    for row in matches:
        days.setdefault(row["date"], {"training": 0, "matches": 0})
        days[row["date"]]["matches"] = row["n"]

    return days
