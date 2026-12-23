"""
The season report, its CSV, and the two share cards' numbers — the owner's own.

``season_report`` is what the printable page draws and ``export_rows`` the file
behind "Download CSV"; both are behind ``person.match_report`` (the view asks).
``match_card`` and ``season_card`` are what the frontend's image routes draw;
every player has those, and ``designs`` says which looks their plan includes.

THE REPORT READS ITS MATCHES ONCE. It prints every match of the season anyway,
so the totals are added up from the same rows it lists: one page, one set of
numbers, nothing that can disagree. A season is at most a few hundred rows.
"""

from decimal import Decimal

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.matches.models import MatchEntry, SportMatchStatField
from apps.matches.rules import (
    ASSISTS_STAT,
    CAPTAIN,
    CLEAN_SHEET,
    GOALS_STAT,
    HAT_TRICK,
    PENALTY_WIN,
    PLAYER_OF_MATCH,
    highlights_of,
    score_display,
    stat_total,
    team_display,
)
from apps.matches.selectors.match_selectors import with_entry_joins
from apps.sports.models import UserSportPosition

BEST_MATCHES = 5

# The share cards' looks, the same four as the training card's.
CARD_DESIGNS = ("classic", "pitch", "bold", "minimal")
FREE_CARD_DESIGNS = ("classic",)

Result = MatchEntry.Result

_HIGHLIGHT_COUNTS = {
    "hat_tricks": HAT_TRICK,
    "clean_sheets": CLEAN_SHEET,
    "player_of_match": PLAYER_OF_MATCH,
    "captain": CAPTAIN,
    "penalty_wins": PENALTY_WIN,
}


# ---------------------------------------------------------------------------
# Shared pieces
# ---------------------------------------------------------------------------

def _season_matches(user, season=None, sport_id=None) -> list:
    """The player's played matches, oldest first, with everything joined."""
    rows = MatchEntry.objects.filter(
        user=user, status=MatchEntry.Status.PLAYED, is_deleted=False
    )
    if season is not None:
        rows = rows.filter(date__year=season)
    if sport_id:
        rows = rows.filter(sport_id=sport_id)
    return list(with_entry_joins(rows).order_by("date", "created_at"))


def primary_position(user, sport_id=None):
    """Their primary position (in that sport when given) as a row, else None."""
    rows = UserSportPosition.objects.filter(user=user).select_related("position")
    if sport_id:
        rows = rows.filter(sport_id=sport_id)
    row = rows.order_by("-is_primary").first()
    return row.position if row is not None else None


# "Not given", which is not the same as "they have no position" (None).
_LOOK_UP = object()


def player_block(user, sport_id=None, position=_LOOK_UP) -> dict:
    """
    Who the card is of. ``position`` is what ``primary_position`` answered
    when the caller already asked it (the player card needs the row itself,
    and None is a real answer); else it is looked up here.
    """
    profile = getattr(user, "profile", None)
    if position is _LOOK_UP:
        position = primary_position(user, sport_id)
    return {
        "name": profile.name if profile else (user.username or ""),
        "username": user.username,
        "photo_url": (profile.profile_photo or None) if profile else None,
        "position": position.name if position is not None else None,
    }


def _best_order(entry):
    """Goals + assists, then the rating, then the newest."""
    return (
        stat_total(entry, GOALS_STAT) + stat_total(entry, ASSISTS_STAT),
        entry.self_rating or 0,
        entry.date,
        entry.created_at,
    )


def _match_row(entry) -> dict:
    return {
        "match_id": str(entry.id),
        "date": entry.date.isoformat(),
        "team": team_display(entry),
        "opponent_name": entry.opponent_name,
        "competition_name": entry.competition_name,
        "match_type": entry.match_type,
        "match_type_label": entry.get_match_type_display(),
        "score_display": score_display(entry),
        "result": entry.result,
        "minutes_played": entry.minutes_played,
        "goals": stat_total(entry, GOALS_STAT),
        "assists": stat_total(entry, ASSISTS_STAT),
        "self_rating": entry.self_rating,
        "highlights": highlights_of(entry),
    }


def _totals(matches) -> dict:
    ratings = [row.self_rating for row in matches if row.self_rating is not None]
    return {
        "matches": len(matches),
        "wins": sum(row.result == Result.WIN for row in matches),
        "draws": sum(row.result == Result.DRAW for row in matches),
        "losses": sum(row.result == Result.LOSS for row in matches),
        "minutes": sum(row.minutes_played or 0 for row in matches),
        "goals": sum(stat_total(row, GOALS_STAT) for row in matches),
        "assists": sum(stat_total(row, ASSISTS_STAT) for row in matches),
        "goals_for": sum(row.team_score or 0 for row in matches),
        "goals_against": sum(row.opponent_score or 0 for row in matches),
        # A match logged before scores existed adds 0 above; this is how many
        # of the matches those two totals speak for (rules.scored_q, in Python).
        "scored_matches": sum(
            row.team_score is not None and row.opponent_score is not None
            for row in matches
        ),
        "average_rating": (
            round(sum(ratings) / len(ratings), 2) if ratings else None
        ),
    }


def _highlight_counts(matches) -> dict:
    found = [key for row in matches for key in highlights_of(row)]
    return {name: found.count(key) for name, key in _HIGHLIGHT_COUNTS.items()}


def _stat_lines(matches) -> list:
    """
    Every stat logged this season with its total and per-90, in the catalog's
    order. Per 90 by the insights' rule: whole-number stats only, over the
    matches WITH minutes.
    """
    fields, totals, timed = {}, {}, {}
    minutes = sum(row.minutes_played or 0 for row in matches)

    for row in matches:
        for stat in row.stats.all():
            field = stat.stat_field
            fields[field.id] = field
            totals[field.id] = totals.get(field.id, Decimal(0)) + stat.value
            if row.minutes_played:
                timed[field.id] = timed.get(field.id, Decimal(0)) + stat.value

    lines = []
    for field in sorted(fields.values(), key=lambda row: (row.order, row.name)):
        whole = field.value_type == SportMatchStatField.ValueType.INTEGER
        total = totals[field.id]
        lines.append({
            "field_id": str(field.id),
            "name": field.name,
            "name_singular": field.name_singular,
            "unit": field.unit,
            "value_type": field.value_type,
            "total": int(total) if whole else float(total),
            "per_90": (
                round(float(timed.get(field.id, 0)) * 90 / minutes, 2)
                if whole and minutes else None
            ),
        })
    return lines


def _by_month(matches) -> list:
    months = {}
    for row in matches:
        months.setdefault(row.date.strftime("%Y-%m"), []).append(row)
    return [{"month": month, **_totals(rows)} for month, rows in sorted(months.items())]


# ---------------------------------------------------------------------------
# GET /matches/report
# ---------------------------------------------------------------------------

def season_report(user, season, sport_id=None) -> dict:
    matches = _season_matches(user, season, sport_id)

    teams = []
    for row in matches:
        name = team_display(row)
        if name and name not in teams:
            teams.append(name)

    best = sorted(matches, key=_best_order, reverse=True)[:BEST_MATCHES]

    return {
        "season": season,
        "player": player_block(user, sport_id),
        "teams": teams,
        "totals": _totals(matches),
        "stats": _stat_lines(matches),
        "highlights": _highlight_counts(matches),
        "best_matches": [_match_row(row) for row in best],
        "by_month": _by_month(matches),
        "matches": [_match_row(row) for row in matches],
    }


def seasons_played(user) -> list:
    """The years with a played match, newest first: the report's picker."""
    return [
        day.year
        for day in MatchEntry.objects.filter(
            user=user, status=MatchEntry.Status.PLAYED, is_deleted=False
        ).dates("date", "year", order="DESC")
    ]


# ---------------------------------------------------------------------------
# GET /matches/export.csv
# ---------------------------------------------------------------------------

def _yes(value) -> str:
    return "Yes" if value else ""


# (heading, entry → value). Every stat the player logged follows as a column.
EXPORT_COLUMNS = (
    ("Date", lambda row: row.date.isoformat()),
    ("Kick-off", lambda row: row.kickoff_time.strftime("%H:%M") if row.kickoff_time else ""),
    ("Sport", lambda row: row.sport.name),
    ("Team", team_display),
    ("Opponent", lambda row: row.opponent_name),
    ("Result", lambda row: "" if row.result == Result.NA else row.get_result_display()),
    ("Team score", lambda row: row.team_score),
    ("Opponent score", lambda row: row.opponent_score),
    ("Decided on penalties", lambda row: _yes(row.decided_on_penalties)),
    ("Team penalties", lambda row: row.team_penalties),
    ("Opponent penalties", lambda row: row.opponent_penalties),
    ("Match type", lambda row: row.get_match_type_display()),
    ("Competition", lambda row: row.competition_name),
    ("Format", lambda row: row.get_match_format_display()),
    ("Home / Away", lambda row: row.get_venue_type_display()),
    ("Venue", lambda row: row.venue),
    ("Position", lambda row: row.position.name if row.position else ""),
    ("Started / Came on", lambda row: row.get_appearance_display()),
    ("Minutes", lambda row: row.minutes_played),
    ("Captain", lambda row: _yes(row.is_captain)),
    ("Player of the match", lambda row: _yes(row.is_player_of_match)),
    ("Rating", lambda row: row.self_rating),
    ("Goal details", lambda row: "; ".join(
        f"{goal.get_method_display()} {goal.minute}'" if goal.minute
        else goal.get_method_display()
        for goal in row.goals.all()
    )),
    ("Video link", lambda row: row.video_url),
    ("Photos", lambda row: " ".join(photo.url for photo in row.photos.all())),
    ("Notes", lambda row: row.notes),
)


def _cell(value):
    """
    A cell a spreadsheet shows and never runs. CSV has no quote flag as .xlsx
    does, so text that would start a formula gets a leading apostrophe. Numbers
    are ours, not typed, and stay numbers.
    """
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def export_rows(user, season=None):
    """
    The header, then one row per played match, oldest first. A stat column is
    "Goals", or "Goals (Football)" when two of the player's sports share a name.
    """
    matches = _season_matches(user, season)

    fields = {
        stat.stat_field_id: (stat.stat_field, row.sport.name)
        for row in matches
        for stat in row.stats.all()
    }
    ordered = sorted(
        fields.values(), key=lambda pair: (pair[1], pair[0].order, pair[0].name)
    )
    names = [field.name for field, _ in ordered]

    yield [heading for heading, _ in EXPORT_COLUMNS] + [
        (f"{field.name} ({sport})" if names.count(field.name) > 1 else field.name)
        + (f" [{field.unit}]" if field.unit else "")
        for field, sport in ordered
    ]

    for row in matches:
        logged = {stat.stat_field_id: stat for stat in row.stats.all()}
        values = []
        for field, _ in ordered:
            stat = logged.get(field.id)
            if stat is None:
                values.append("")
            elif field.value_type == SportMatchStatField.ValueType.INTEGER:
                values.append(int(stat.value))
            else:
                values.append(float(stat.value))
        yield [_cell(read(row)) for _, read in EXPORT_COLUMNS] + values


# ---------------------------------------------------------------------------
# The share cards
# ---------------------------------------------------------------------------

def card_designs(user) -> dict:
    allowed = entitlements.is_enabled(
        entitlements.account_for_user(user), FeatureKey.PERSON_MATCH_CARD_DESIGNS
    )
    return {
        "allowed": list(CARD_DESIGNS if allowed else FREE_CARD_DESIGNS),
        "all": list(CARD_DESIGNS),
        # A free card always carries "Made with Goatza"; with the designs the
        # player may leave it off.
        "can_hide_mark": allowed,
    }


def match_card(user, entry) -> dict:
    """One PLAYED match (the view has checked) as its share card's numbers."""
    player = player_block(user, entry.sport_id)
    if entry.position is not None:
        player["position"] = entry.position.name
    return {
        **_match_row(entry),
        "match_format": entry.match_format,
        "match_format_label": entry.get_match_format_display(),
        "venue_type": entry.venue_type,
        "team_score": entry.team_score,
        "opponent_score": entry.opponent_score,
        "decided_on_penalties": entry.decided_on_penalties,
        "team_penalties": entry.team_penalties,
        "opponent_penalties": entry.opponent_penalties,
        "player": player,
        "designs": card_designs(user),
    }


def season_card(user, season, sport_id=None) -> dict:
    matches = _season_matches(user, season, sport_id)
    best = max(matches, key=_best_order, default=None)
    return {
        "season": season,
        "player": player_block(user, sport_id),
        "totals": _totals(matches),
        "highlights": _highlight_counts(matches),
        "best_match": _match_row(best) if best is not None else None,
        "designs": card_designs(user),
    }
