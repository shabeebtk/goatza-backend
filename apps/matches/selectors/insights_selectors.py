"""
Advanced match stats — the owner's alone (Pro, ``person.match_stats``).

GET /matches/insights ?sport_id= &season=YYYY|all, for the player acting as
themselves (``MatchService.require_player``, the summary's own guard). The
public showcase summary is untouched: nothing here is reachable by anyone but
the owner.

SCOPE: played matches only, not deleted, the sport if given (else the
player's primary sport; with neither, every sport and no per-stat rows), and
the calendar year when ``season`` is a year.

LOCKED (no person.match_stats): ``{locked: true, sport_id, season, matches}``
— the count for the teaser and nothing else. Never a 403.

AGGREGATED IN THE DATABASE, like ``summary_selectors``: nothing pulls every
row into Python. At most FIFTEEN queries unlocked, whatever the number of
matches: the primary sport (only when no ``sport_id``), the totals (with the
previous season's count folded in), the sport's active fields, the per-stat
sums (previous season folded in), the best per field (ONE window query), the
last ten ratings, by month, by match type, by format, by home / away, the
opponents and their goals, the two seasons compared and their goals, the goals
by method.

SEASON COMPARE is always two calendar years side by side: the one asked for and
the one before, or this year and last when every season was asked for.
``last`` is null when nothing was played that year.

PER 90: integer stats only, over the matches WITH minutes — the stat summed
over those matches × 90 ÷ the minutes summed over those matches. Null when
none of the matches in scope has minutes (or they add up to zero). A decimal
stat (a percentage, a distance) has no per 90.

BEST: the highest value of a stat in one match (ties: the latest match), or
null when it was never logged above zero. "Highest" for every stat, because
the module is sport-agnostic: there is no branch on a sport's or a stat's
name, so a stat where lower is better still reports its highest.
"""

from decimal import Decimal

from django.db.models import Avg, Count, F, Max, Q, Sum, Window
from django.db.models.functions import Coalesce, RowNumber, TruncMonth
from django.utils import timezone

from apps.matches.models import (
    MatchEntry,
    MatchEntryStat,
    MatchGoal,
    SportMatchStatField,
)
from apps.matches.rules import (
    ASSISTS_STAT,
    GOALS_STAT,
    opponent_key_expression,
    scored_q,
)
from apps.sports.models import UserSport

TREND_LENGTH = 10

_MATCH_TYPE_ORDER = [value for value, _ in MatchEntry.MatchType.choices]
_MATCH_TYPE_LABELS = dict(MatchEntry.MatchType.choices)


def resolve_sport_id(user, sport_id):
    """The given sport, else the player's primary sport, else None."""
    if sport_id:
        return str(sport_id)
    primary = (
        UserSport.objects
        .filter(user=user, is_primary=True)
        .values_list("sport_id", flat=True)
        .first()
    )
    return str(primary) if primary else None


def _entry_filters(user, sport_id):
    filters = {
        "user": user,
        "status": MatchEntry.Status.PLAYED,
        "is_deleted": False,
    }
    if sport_id:
        filters["sport_id"] = sport_id
    return filters


def played(user, sport_id, years=None):
    rows = MatchEntry.objects.filter(**_entry_filters(user, sport_id))
    if years:
        rows = rows.filter(date__year__in=years)
    return rows


def _season_q(season, prefix=""):
    """The current season as a Q, or None when it is every season."""
    if season is None:
        return None
    return Q(**{f"{prefix}date__year": season})


def _with(q, extra=None):
    """``filter=`` kwargs for an aggregate: the season AND ``extra``."""
    parts = [part for part in (q, extra) if part is not None]
    if not parts:
        return {}
    combined = parts[0]
    for part in parts[1:]:
        combined &= part
    return {"filter": combined}


def locked_insights(user, sport_id, season):
    sport_id = resolve_sport_id(user, sport_id)
    rows = played(user, sport_id, [season] if season else None)
    return {
        "locked": True,
        "sport_id": sport_id,
        "season": season if season is not None else "all",
        "matches": rows.count(),
    }


def _number(value, value_type):
    """A stat value as the client shows it: a whole number, or 2 dp."""
    if value is None:
        return None
    if value_type == SportMatchStatField.ValueType.INTEGER:
        return int(value)
    return round(float(value), 2)


def _ratio(numerator, denominator, scale=1):
    if not denominator:
        return None
    return round(float(numerator) * scale / float(denominator), 2)


def _record() -> dict:
    """
    Played / W / D / L and the team's goals, for a grouped query.

    Matches logged before scores existed have none and add 0 to the goals, so
    ``scored_matches`` says how many of the matches those totals speak for.
    """
    return {
        "matches": Count("id"),
        "wins": Count("id", filter=Q(result=MatchEntry.Result.WIN)),
        "draws": Count("id", filter=Q(result=MatchEntry.Result.DRAW)),
        "losses": Count("id", filter=Q(result=MatchEntry.Result.LOSS)),
        "goals_for": Coalesce(Sum("team_score"), 0),
        "goals_against": Coalesce(Sum("opponent_score"), 0),
        "scored_matches": Count("id", filter=scored_q()),
    }


_RECORD_KEYS = (
    "matches", "wins", "draws", "losses", "goals_for", "goals_against",
    "scored_matches",
)


def _goal_sums() -> dict:
    """The player's own goals and assists, for a grouped query over entries."""
    return {
        "my_goals": Sum(
            "stats__value", filter=Q(stats__stat_field__name__iexact=GOALS_STAT)
        ),
        "my_assists": Sum(
            "stats__value", filter=Q(stats__stat_field__name__iexact=ASSISTS_STAT)
        ),
    }


def _grouped(entries, field, choices) -> list:
    """One record per value of a choice field that occurs, in the model's order."""
    rows = {
        row[field]: row
        for row in entries.order_by().values(field).annotate(**_record())
    }
    return [
        {
            field: value,
            "label": str(label),
            **{key: rows[value][key] for key in _RECORD_KEYS},
        }
        for value, label in choices
        if value in rows
    ]


def _head_to_head(entries) -> list:
    """
    Every named opponent with at least one match, the most played first. Names
    are grouped trimmed and case-insensitive. Two queries: the records, then
    the player's goals (apart, because joining the stats would count a match
    once per stat).
    """
    named = (
        entries.order_by()
        .annotate(_opponent=opponent_key_expression())
        .exclude(_opponent="")
    )
    mine = {
        row["_opponent"]: row
        for row in named.values("_opponent").annotate(**_goal_sums())
    }
    rows = named.values("_opponent").annotate(
        opponent_name=Max("opponent_name"), last_played=Max("date"), **_record()
    )
    found = [
        {
            "opponent_name": row["opponent_name"].strip(),
            **{key: row[key] for key in _RECORD_KEYS},
            "my_goals": int(mine[row["_opponent"]]["my_goals"] or 0),
            "my_assists": int(mine[row["_opponent"]]["my_assists"] or 0),
            "last_played": row["last_played"].isoformat(),
        }
        for row in rows
        if row["_opponent"] in mine
    ]
    # Most played, then the most recent, then by name. Three stable sorts.
    found.sort(key=lambda row: row["opponent_name"].lower())
    found.sort(key=lambda row: row["last_played"], reverse=True)
    found.sort(key=lambda row: row["matches"], reverse=True)
    return found


def _season_compare(user, sport_id, season) -> dict:
    season = season if season is not None else timezone.localdate().year
    years = [season, season - 1]
    entries = played(user, sport_id, years).order_by()

    timed = Q(minutes_played__isnull=False)
    totals = {
        row["date__year"]: row
        for row in entries.values("date__year").annotate(
            **_record(),
            minutes=Coalesce(Sum("minutes_played"), 0),
            average=Avg("self_rating"),
        )
    }

    def own(name, extra=None):
        wanted = Q(stats__stat_field__name__iexact=name)
        return Sum("stats__value", filter=wanted & extra if extra else wanted)

    stats = {
        row["date__year"]: row
        for row in entries.values("date__year").annotate(
            goals=own(GOALS_STAT),
            assists=own(ASSISTS_STAT),
            goals_timed=own(GOALS_STAT, timed),
            assists_timed=own(ASSISTS_STAT, timed),
        )
    }

    def side(year):
        row = totals.get(year)
        if row is None:
            return None
        mine = stats.get(year, {})
        average = row["average"]
        return {
            "season": year,
            **{key: row[key] for key in _RECORD_KEYS},
            "minutes": row["minutes"],
            "goals": int(mine.get("goals") or 0),
            "assists": int(mine.get("assists") or 0),
            "goals_per_90": _ratio(mine.get("goals_timed") or 0, row["minutes"], 90),
            "assists_per_90": _ratio(
                mine.get("assists_timed") or 0, row["minutes"], 90
            ),
            "average_rating": (
                round(float(average), 2) if average is not None else None
            ),
            "win_pct": round(row["wins"] * 100 / row["matches"]),
        }

    return {
        "season": season,
        "previous_season": season - 1,
        "this": side(season),
        "last": side(season - 1),
    }


def _goals_by_method(user, sport_id, season) -> list:
    """The player's goals by how they were scored, the most common first."""
    filters = {
        f"match_entry__{key}": value
        for key, value in _entry_filters(user, sport_id).items()
    }
    if season is not None:
        filters["match_entry__date__year"] = season
    labels = dict(MatchGoal.Method.choices)
    return [
        {
            "method": row["method"],
            "label": str(labels.get(row["method"], row["method"])),
            "goals": row["goals"],
        }
        for row in (
            MatchGoal.objects.filter(**filters)
            .order_by()
            .values("method")
            .annotate(goals=Count("id"))
            .order_by("-goals", "method")
        )
    ]


def insights(user, sport_id, season):
    """The unlocked payload. ``season`` is a year (int) or None for "all"."""
    sport_id = resolve_sport_id(user, sport_id)
    previous_season = season - 1 if season is not None else None
    years = [season, previous_season] if season is not None else None
    current = _season_q(season)

    # 1. Totals, with the previous season's count in the same query.
    entries = played(user, sport_id, years)
    aggregates = {
        "matches": Count("id", **_with(current)),
        "minutes_total": Coalesce(Sum("minutes_played", **_with(current)), 0),
        "matches_with_minutes": Count(
            "id", **_with(current, Q(minutes_played__isnull=False))
        ),
        "rating_average": Avg("self_rating", **_with(current)),
    }
    if previous_season is not None:
        aggregates["previous_matches"] = Count(
            "id", filter=Q(date__year=previous_season)
        )
    totals = entries.aggregate(**aggregates)
    matches = totals["matches"]
    minutes_total = totals["minutes_total"]
    with_minutes = totals["matches_with_minutes"]
    previous_matches = totals.get("previous_matches") or 0

    # 2. The sport's active fields, in their own order.
    fields = (
        list(
            SportMatchStatField.objects
            .filter(sport_id=sport_id, is_active=True)
            .order_by("order", "name")
        )
        if sport_id else []
    )
    field_ids = [field.id for field in fields]

    sums, best = {}, {}
    if field_ids:
        stat_scope = {
            f"match_entry__{key}": value
            for key, value in _entry_filters(user, sport_id).items()
        }
        stat_rows = MatchEntryStat.objects.filter(
            **stat_scope, stat_field_id__in=field_ids
        )
        if years:
            stat_rows = stat_rows.filter(match_entry__date__year__in=years)
        stat_current = _season_q(season, "match_entry__")

        # 3. Per-stat sums: the season, the season over matches WITH minutes,
        #    and the previous season — one grouped query.
        sum_aggregates = {
            "total": Sum("value", **_with(stat_current)),
            "with_minutes": Sum(
                "value",
                **_with(stat_current, Q(match_entry__minutes_played__isnull=False)),
            ),
        }
        if previous_season is not None:
            sum_aggregates["previous_total"] = Sum(
                "value", filter=Q(match_entry__date__year=previous_season)
            )
        for row in (
            stat_rows.order_by().values("stat_field_id").annotate(**sum_aggregates)
        ):
            sums[row["stat_field_id"]] = row

        # 4. The best match per field: ONE window query over the season.
        best_rows = (
            (stat_rows.filter(stat_current) if stat_current is not None else stat_rows)
            .filter(value__gt=0)
            .annotate(
                _rank=Window(
                    expression=RowNumber(),
                    partition_by=[F("stat_field_id")],
                    order_by=[
                        F("value").desc(),
                        F("match_entry__date").desc(),
                        F("match_entry__created_at").desc(),
                    ],
                )
            )
            .filter(_rank=1)
            .values(
                "stat_field_id",
                "value",
                "match_entry_id",
                "match_entry__date",
                "match_entry__opponent_name",
            )
        )
        for row in best_rows:
            best[row["stat_field_id"]] = row

    season_entries = (
        entries.filter(current) if current is not None else entries
    )

    # 5. The last ten rated matches, oldest first.
    trend = list(
        season_entries
        .filter(self_rating__isnull=False)
        .order_by("-date", "-created_at")
        .values("id", "date", "self_rating")[:TREND_LENGTH]
    )
    trend.reverse()

    # 6. By month.
    by_month = (
        season_entries
        .annotate(month=TruncMonth("date"))
        .values("month")
        .annotate(
            matches=Count("id"),
            wins=Count("id", filter=Q(result=MatchEntry.Result.WIN)),
            draws=Count("id", filter=Q(result=MatchEntry.Result.DRAW)),
            losses=Count("id", filter=Q(result=MatchEntry.Result.LOSS)),
            minutes=Coalesce(Sum("minutes_played"), 0),
        )
        .order_by("month")
    )

    # 7. By match type.
    by_type = {
        row["match_type"]: row
        for row in (
            season_entries
            .values("match_type")
            .annotate(
                matches=Count("id"),
                wins=Count("id", filter=Q(result=MatchEntry.Result.WIN)),
                draws=Count("id", filter=Q(result=MatchEntry.Result.DRAW)),
                losses=Count("id", filter=Q(result=MatchEntry.Result.LOSS)),
            )
            .order_by("match_type")
        )
    }

    per_stat = []
    for field in fields:
        row = sums.get(field.id, {})
        total = row.get("total") or Decimal(0)
        is_integer = field.value_type == SportMatchStatField.ValueType.INTEGER
        top = best.get(field.id)
        per_stat.append({
            "field_id": str(field.id),
            "name": field.name,
            "name_singular": field.name_singular,
            "short_label": field.short_label,
            "unit": field.unit,
            "value_type": field.value_type,
            "total": _number(total, field.value_type),
            "per_match": _ratio(total, matches),
            "per_90": (
                _ratio(row.get("with_minutes") or 0, minutes_total, 90)
                if is_integer and with_minutes else None
            ),
            "best": (
                {
                    "value": _number(top["value"], field.value_type),
                    "match_id": str(top["match_entry_id"]),
                    "date": top["match_entry__date"].isoformat(),
                    "opponent_name": top["match_entry__opponent_name"],
                }
                if top else None
            ),
        })

    average = totals["rating_average"]
    previous = None
    if previous_season is not None and previous_matches:
        previous = {
            "season": previous_season,
            "matches": previous_matches,
            "per_stat": [
                {
                    "field_id": str(field.id),
                    "per_match": _ratio(
                        sums.get(field.id, {}).get("previous_total") or 0,
                        previous_matches,
                    ),
                }
                for field in fields
            ],
        }

    return {
        "locked": False,
        "sport_id": sport_id,
        "season": season if season is not None else "all",
        "matches": matches,
        "minutes_total": minutes_total,
        "matches_with_minutes": with_minutes,
        "per_stat": per_stat,
        "rating": {
            "average": round(float(average), 1) if average is not None else None,
            "trend": [
                {
                    "match_id": str(row["id"]),
                    "date": row["date"].isoformat(),
                    "rating": row["self_rating"],
                }
                for row in trend
            ],
        },
        "by_month": [
            {
                "month": row["month"].strftime("%Y-%m"),
                "matches": row["matches"],
                "wins": row["wins"],
                "draws": row["draws"],
                "losses": row["losses"],
                "minutes": row["minutes"],
            }
            for row in by_month
        ],
        "by_match_type": [
            {
                "match_type": match_type,
                "label": str(_MATCH_TYPE_LABELS[match_type]),
                "matches": by_type[match_type]["matches"],
                "wins": by_type[match_type]["wins"],
                "draws": by_type[match_type]["draws"],
                "losses": by_type[match_type]["losses"],
            }
            for match_type in _MATCH_TYPE_ORDER
            if match_type in by_type
        ],
        "by_format": _grouped(
            season_entries, "match_format", MatchEntry.MatchFormat.choices
        ),
        # Only matches that say where they were played.
        "by_venue_type": _grouped(
            season_entries, "venue_type", MatchEntry.VenueType.choices
        ),
        "head_to_head": _head_to_head(season_entries),
        "season_compare": _season_compare(user, sport_id, season),
        "goals_by_method": _goals_by_method(user, sport_id, season),
        "previous": previous,
    }
