"""
The Match diary's shared rules: which stats are "Goals" and "Assists", who a
clean sheet belongs to, how a result follows from a score, and how an opponent's
name is compared. The service, the selectors, the badges and the report all ask
here, so "a hat-trick" is one definition and not five.

THE ONE PLACE FOOTBALL IS SPELLED. The diary is sport-agnostic everywhere else,
and this stays data-driven: a sport takes part in the goal rules (the required
score, the goals ≤ team score check, hat-tricks) when its stat catalog has a
field NAMED "Goals", and in the assist counts when it has "Assists". Nothing
here names a sport. A sport without a Goals stat (cricket, whose scores are
hundreds of runs and do not fit a 0–99 column) keeps the diary it always had:
the score is optional and the player picks the result.
"""

from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Lower, Trim

GOALS_STAT = "Goals"
ASSISTS_STAT = "Assists"
HAT_TRICK_GOALS = 3

MAX_SCORE = 99
MAX_PENALTIES = 30
# The code's own ceiling on photos, above any plan (Plans rule 5).
MAX_PHOTOS = 10

# SportPosition.group as seed_squad_configs writes it. A position with NO group
# (the seed never ran) is recognised by its own name instead.
CLEAN_SHEET_GROUPS = ("Goalkeepers", "Defenders")
CLEAN_SHEET_POSITIONS = ("Goalkeeper", "Defender")

HAT_TRICK = "hat_trick"
CLEAN_SHEET = "clean_sheet"
CAPTAIN = "captain"
PLAYER_OF_MATCH = "player_of_match"
PENALTY_WIN = "penalty_win"


def scored_in_goals(sport_id) -> bool:
    """Does this sport keep a Goals stat (retired or not)? Then a score is required."""
    from apps.matches.models import SportMatchStatField

    return SportMatchStatField.objects.filter(
        sport_id=sport_id, name__iexact=GOALS_STAT
    ).exists()


# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------

def result_of(team, opponent, on_penalties=False, team_pens=None, opponent_pens=None):
    """win / loss / draw from a complete score; the shootout decides a level one."""
    from apps.matches.models import MatchEntry

    if team == opponent and on_penalties:
        team, opponent = team_pens, opponent_pens
    if team > opponent:
        return MatchEntry.Result.WIN
    if team < opponent:
        return MatchEntry.Result.LOSS
    return MatchEntry.Result.DRAW


def score_display(entry):
    """"3–1", "1–1 (4–3 pens)", or None when the entry has no score."""
    if entry.team_score is None or entry.opponent_score is None:
        return None
    text = f"{entry.team_score}–{entry.opponent_score}"
    if entry.decided_on_penalties and entry.team_penalties is not None:
        text += f" ({entry.team_penalties}–{entry.opponent_penalties} pens)"
    return text


def team_display(entry) -> str:
    """The club of the linked career entry, else the typed team, else ""."""
    if entry.career_entry_id and entry.career_entry is not None:
        return entry.career_entry.organization_name
    return entry.team_name


# ---------------------------------------------------------------------------
# Highlights
# ---------------------------------------------------------------------------

def keeps_clean_sheets(position) -> bool:
    """A Goalkeeper or a Defender (by the position's group, else its name): a clean sheet is theirs."""
    if position is None:
        return False
    if position.group:
        return position.group in CLEAN_SHEET_GROUPS
    return position.name in CLEAN_SHEET_POSITIONS


def stat_total(entry, name) -> int:
    """One named stat of an entry, 0 when not logged. Reads the prefetched stats."""
    for stat in entry.stats.all():
        if stat.stat_field.name.lower() == name.lower():
            return int(stat.value)
    return 0


def highlights_of(entry) -> list:
    """The entry's highlight keys, the best first. Played matches only."""
    from apps.matches.models import MatchEntry

    if entry.status != MatchEntry.Status.PLAYED:
        return []
    found = []
    if stat_total(entry, GOALS_STAT) >= HAT_TRICK_GOALS:
        found.append(HAT_TRICK)
    if entry.is_player_of_match:
        found.append(PLAYER_OF_MATCH)
    if entry.opponent_score == 0 and keeps_clean_sheets(entry.position):
        found.append(CLEAN_SHEET)
    if entry.is_captain:
        found.append(CAPTAIN)
    if entry.decided_on_penalties and entry.result == MatchEntry.Result.WIN:
        found.append(PENALTY_WIN)
    return found


# The same two rules in SQL, for the counts. They change together with the
# functions above.

def clean_sheet_q() -> Q:
    return Q(opponent_score=0) & (
        Q(position__group__in=CLEAN_SHEET_GROUPS)
        | Q(position__group="", position__name__in=CLEAN_SHEET_POSITIONS)
    )


def scored_q() -> Q:
    """A match that HAS a score: one logged before scores existed has none."""
    return Q(team_score__isnull=False, opponent_score__isnull=False)


def hat_trick_exists():
    """Exists() over a MatchEntry queryset: 3 or more in the Goals stat."""
    from apps.matches.models import MatchEntryStat

    return Exists(
        MatchEntryStat.objects.filter(
            match_entry=OuterRef("pk"),
            stat_field__name__iexact=GOALS_STAT,
            value__gte=HAT_TRICK_GOALS,
        )
    )


# ---------------------------------------------------------------------------
# Opponents
# ---------------------------------------------------------------------------

def opponent_key(name) -> str:
    """How two typed opponent names are compared: trimmed, case-insensitive."""
    return (name or "").strip().lower()


def opponent_key_expression():
    """``opponent_key`` in SQL."""
    return Lower(Trim(F("opponent_name")))
