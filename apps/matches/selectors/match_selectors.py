"""
Read queries for the Match Diary.

There is NO visibility branch anywhere in this file, and that is the point:
in v1 every read is scoped to the owner, so the diary is private by
construction rather than by remembering to filter. ``MatchEntry.visibility``
exists in the schema and nothing here consults it.

When the diary opens up to followers, this is the one file that changes — which
is the whole reason the reads were kept in it.

Every list join is chosen so a page costs a constant number of queries: the
entries, their stats, and the stat catalog rows those stats point at. A diary
page of 20 matches with a dozen stats each must not become 250 queries because
a row learned to render a chip.
"""

from django.db.models import F, Prefetch, QuerySet, Window
from django.db.models.functions import RowNumber

from apps.matches.models import (
    MatchEntry,
    MatchEntryStat,
    SportMatchStatField,
)
from apps.matches.rules import (
    opponent_key,
    opponent_key_expression,
    score_display,
)
from utils.validations import is_valid_uuid


# How many past meetings a fixture previews.
HEAD_TO_HEAD_PREVIEW = 3


def with_entry_joins(queryset) -> QuerySet:
    """Everything MatchEntrySerializer reads, in a constant number of queries."""
    return (
        queryset
        .select_related(
            "sport", "position", "career_entry", "career_entry__organization"
        )
        .prefetch_related(_stats_prefetch(), "photos", "goals")
    )


def _stats_prefetch() -> Prefetch:
    """
    The entry's stats with their catalog row attached, in catalog order.

    Ordering here rather than in the caller means the compact diary row reads
    "G 2 · A 1 · SOT 4" in the order the admin arranged the sport's stats, not
    in whatever order the client happened to POST them.
    """
    return Prefetch(
        "stats",
        queryset=(
            MatchEntryStat.objects
            .select_related("stat_field")
            .order_by("stat_field__order", "stat_field__name")
        ),
    )


def owned_match(user, match_id, *, include_deleted=False):
    """
    One of ``user``'s live matches, fully joined for the detail screen, or None.

    Returns None — never raises — for a match that is missing, deleted, or
    somebody else's. That is the deliberate difference from
    ``MatchService._get_owned_match``, which separates 404 from 403 because a
    write needs to tell the player which it was. A read has nothing to gain
    from confirming that another player's match id exists.

    ``include_deleted`` is for one caller: answering a resend of a match
    (``client_ref``) the player has deleted since.
    """
    if user is None or not is_valid_uuid(match_id):
        return None

    rows = MatchEntry.objects.filter(id=match_id, user=user)
    if not include_deleted:
        rows = rows.filter(is_deleted=False)

    return with_entry_joins(rows).first()


def head_to_head_preview(user, fixtures) -> dict:
    """
    ``{fixture id: [{match_id, date, score_display, result}, ...]}`` — the
    player's last 3 PLAYED matches against each fixture's opponent, newest
    first, in the same sport. Names are compared trimmed and case-insensitive.

    ONE query for any number of fixtures. A fixture with no opponent name has
    no history: every unnamed opponent would otherwise look like one team.
    """
    fixtures = list(fixtures)
    wanted = {
        (fixture.sport_id, opponent_key(fixture.opponent_name))
        for fixture in fixtures
        if opponent_key(fixture.opponent_name)
    }
    if user is None or not wanted:
        return {fixture.id: [] for fixture in fixtures}

    rows = (
        MatchEntry.objects
        .filter(user=user, is_deleted=False, status=MatchEntry.Status.PLAYED)
        .annotate(_opponent=opponent_key_expression())
        .filter(
            _opponent__in={name for _, name in wanted},
            sport_id__in={sport_id for sport_id, _ in wanted},
        )
        .annotate(
            _rank=Window(
                expression=RowNumber(),
                partition_by=[F("sport_id"), F("_opponent")],
                order_by=[F("date").desc(), F("created_at").desc()],
            )
        )
        .filter(_rank__lte=HEAD_TO_HEAD_PREVIEW)
        .order_by("_rank")
    )

    history = {}
    for row in rows:
        history.setdefault((row.sport_id, row._opponent), []).append({
            "match_id": str(row.id),
            "date": row.date.isoformat(),
            "score_display": score_display(row),
            "result": row.result,
        })

    return {
        fixture.id: history.get(
            (fixture.sport_id, opponent_key(fixture.opponent_name)), []
        )
        for fixture in fixtures
    }


def list_matches(user, *, status=None, year=None, sport_id=None) -> QuerySet:
    """
    ``user``'s diary — newest match first, which is how a diary is read.

    Filters are all optional and all narrowing: ``status`` for the played /
    scheduled tabs, ``year`` for the season switcher, ``sport_id`` for a
    multi-sport player. ``year`` matches on the MATCH date, not on when the row
    was written, for the same reason the streak does.

    A constant number of queries for any page size: the entries with their
    sport/position/career joins, then the stats (with their catalog rows), the
    photos and the goal details.
    """
    if user is None:
        return MatchEntry.objects.none()

    queryset = with_entry_joins(
        MatchEntry.objects.filter(user=user, is_deleted=False)
    ).order_by("-date", "-created_at")

    if status:
        queryset = queryset.filter(status=status)

    if year:
        queryset = queryset.filter(date__year=year)

    if sport_id:
        if not is_valid_uuid(sport_id):
            return MatchEntry.objects.none()
        queryset = queryset.filter(sport_id=sport_id)

    return queryset


def upcoming_matches(user, *, limit=None) -> QuerySet:
    """
    ``user``'s fixtures, NEXT ONE FIRST.

    Its own selector rather than a status filter on :func:`list_matches`
    because the ordering is the opposite: a diary reads backwards from today,
    a fixture list reads forwards. Sharing one function would mean a caller
    silently getting the furthest-away match at the top of "Up next".

    Deliberately NOT filtered by date. A fixture whose date has passed and that
    was never promoted is exactly what this list should keep showing — it is
    the prompt to go and log it, and hiding it is how a match gets lost.

    Matches with no kick-off time sort after timed ones on the same day
    (Postgres puts NULLs last on an ascending sort), which is the right way
    round: a known 3pm is more useful above a "sometime Saturday".
    """
    if user is None:
        return MatchEntry.objects.none()

    queryset = with_entry_joins(
        MatchEntry.objects.filter(
            user=user,
            is_deleted=False,
            status=MatchEntry.Status.SCHEDULED,
        )
    ).order_by("date", "kickoff_time")

    if limit:
        return queryset[:limit]

    return queryset


def active_stat_fields(sport_id) -> QuerySet:
    """
    The stats a player can log for one sport — what the quick-add form is built
    from.

    Retired fields (``is_active=False``) are excluded, so a stat the admin
    stopped recording disappears from new forms while every value already
    logged against it stays readable.

    ``positions`` is prefetched even though v1 filters on nothing: the form
    ships the links so the client can start using them the moment the position
    rule lands, without this selector changing shape.
    """
    if not sport_id or not is_valid_uuid(sport_id):
        return SportMatchStatField.objects.none()

    return (
        SportMatchStatField.objects
        .filter(sport_id=sport_id, is_active=True)
        .prefetch_related("positions")
        .order_by("order", "name")
    )
