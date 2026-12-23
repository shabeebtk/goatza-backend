"""
The player card's numbers (GET /matches/card/player) — the owner's own.

A trading-card image of the player's season, drawn by the frontend
(``/card/player``) in five looks. This module answers what goes on it: who
they are, the season's totals, a tier and a 0–100 rating, the one stat the
"Goatza Black" look leads with, and the season's milestones (hat-tricks,
player of the match, badges) the "Milestone" look celebrates.

THE SEASON IS READ ONCE, like the season card: the totals, the highlights and
the match milestones all come from the same rows, so nothing on the card can
disagree with anything else on it. The badges are one more query, whatever
their number.

A MINOR'S CARD CARRIES NO PHOTO, NO MEASUREMENTS AND NO AGE BAND — the rule
the profile share card keeps (``features/profile/utils/shareCard/cardData.ts``)
and for the same reason: a card is an image, it is re-hosted by every app it
is shared to, and it cannot be recalled. This payload is the owner's, but the
picture it becomes is for everyone, so the fields are emptied here, at the
source, and ``is_limited_view`` says so.
"""

import re
import unicodedata
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.serializers.public_profile_serializers import (
    age_group_badge,
    minor_photo_allowed,
)
from apps.badges.models import Badge, UserBadge
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.careers.models import CareerEntry
from apps.matches.rules import HAT_TRICK, PLAYER_OF_MATCH, highlights_of, keeps_clean_sheets
from apps.matches.selectors.report_selectors import (
    _highlight_counts,
    _match_row,
    _season_matches,
    _totals,
    player_block,
    primary_position,
)

# The looks, in the order the share sheet offers them.
PLAYER_CARD_DESIGNS = ("ultimate", "black", "milestone", "scout", "retro")
FREE_PLAYER_CARD_DESIGNS = ("ultimate",)

# ---------------------------------------------------------------------------
# The tier: how much of a season the player has logged, not how good it was.
# A card's colour is earned by turning up, so a new player's first five
# matches already change it. Lowest number of played matches for each.
# ---------------------------------------------------------------------------

STARTER_MATCHES = 1
BRONZE_MATCHES = 5
SILVER_MATCHES = 10
GOLD_MATCHES = 15
GREEN_MATCHES = 30

# Highest first: the first whose threshold the season reaches.
TIERS = (
    (GREEN_MATCHES, "green", "Goatza Green"),
    (GOLD_MATCHES, "gold", "Gold"),
    (SILVER_MATCHES, "silver", "Silver"),
    (BRONZE_MATCHES, "bronze", "Bronze"),
    (STARTER_MATCHES, "starter", "Starter"),
)

# The big number needs this many rated matches: one 5/5 game is not a 100
# player. Below it the card says "NEW".
RATED_MATCHES_FOR_NUMBER = 3
# Self-ratings are 1–5; × 20 puts them on the 0–100 scale a player card reads
# in (a 4.0 average is 80).
RATING_TO_NUMBER = 20

MAX_MILESTONES = 10

# What a position is called on the card. Anything else: see position_short.
POSITION_SHORT = {
    "forward": "FWD",
    "midfielder": "MID",
    "defender": "DEF",
    "goalkeeper": "GK",
}

MILESTONE_TITLES = {
    "hat_trick": "Hat-trick hero",
    "potm": "Player of the match",
}


# ---------------------------------------------------------------------------
# Small rules
# ---------------------------------------------------------------------------

def position_short(name):
    """
    "Forward" → "FWD" … "Goalkeeper" → "GK"; another one-word position → its
    first three letters ("Striker" → "STR"); a position of several words →
    their initials, up to three ("Left Wing" → "LW", "Wicket Keeper" → "WK",
    "All-Rounder" → "AR"), because the first three letters of "Left Wing"
    would print "LEF". None when there is no position.
    """
    text = (name or "").strip()
    if not text:
        return None
    known = POSITION_SHORT.get(text.lower())
    if known:
        return known
    words = [word for word in re.split(r"[\s\-/]+", text) if word]
    if len(words) > 1:
        letters = [next((ch for ch in word if ch.isalnum()), "") for word in words]
        short = "".join(letters)[:3]
    else:
        short = "".join(ch for ch in text if ch.isalnum())[:3]
    return short.upper() or None


def _is_letter_or_number(char) -> bool:
    return unicodedata.category(char)[0] in ("L", "N")


def _graphemes(word) -> list:
    """
    A word split into what a reader sees as single characters: a letter keeps
    its combining marks (a Malayalam vowel sign, a virama) and a ZWJ joins the
    next character on. Close to Intl.Segmenter, which the frontend uses, for
    every name a club is likely to have.
    """
    parts = []
    for char in word:
        joins = bool(parts) and (
            unicodedata.category(char).startswith("M")
            or char == "\u200d"
            or parts[-1].endswith("\u200d")
        )
        if joins:
            parts[-1] += char
        else:
            parts.append(char)
    return parts


def _first_letter(word) -> str:
    return next((part for part in _graphemes(word) if _is_letter_or_number(part[0])), "")


_AGE_GROUP = re.compile(r"u-?[0-9]+", re.IGNORECASE)


def crest_initials(name) -> str:
    """
    A club's initials as its crest shows them: up to three, upper case, the
    first letter of each word, leaving out words that start with a digit and
    age groups ("U19", "u-17"). One word gives its first two letters.
    "Kozhikode Football Academy" → "KFA", "Calicut FC U19" → "CF",
    "Malappuram" → "MA", "" → "".

    THE BACKEND TWIN of ``crestInitials`` in the frontend's
    ``features/matchDiary/components/TeamCrest/crest.ts``: the card's crest and
    every crest in the app must read the same, so the two change together.
    """
    words = (name or "").split()
    if not words:
        return ""
    # A word with no letter in it (an emoji, a dash) has no initial to give.
    lettered = [word for word in words if _first_letter(word)]
    kept = [
        word for word in lettered
        if unicodedata.category(word[0])[0] != "N" and not _AGE_GROUP.fullmatch(word)
    ]
    # "1860 U19" has nothing left: the first word's own characters beat a
    # blank shield.
    source = kept or lettered[:1]
    if not source:
        return ""
    if len(source) == 1:
        letters = [part for part in _graphemes(source[0]) if _is_letter_or_number(part[0])]
        return "".join(letters[:2]).upper()
    initials = [letter for letter in map(_first_letter, source) if letter]
    return "".join(initials[:3]).upper()


def tier_of(matches: int):
    """``(key, label)`` for this many played matches, or ``(None, None)`` for none."""
    for threshold, key, label in TIERS:
        if matches >= threshold:
            return key, label
    return None, None


# ---------------------------------------------------------------------------
# The pieces
# ---------------------------------------------------------------------------

def _rating(matches) -> dict:
    """
    The average of the RATED matches, one decimal (an unrated match is not a
    zero), and the card's number from it. The number comes from the average AS
    SHOWN, so "AVG 3.7" and "74" on the same card always agree.
    """
    ratings = [row.self_rating for row in matches if row.self_rating is not None]
    if not ratings:
        return {"average": None, "rated_matches": 0, "number": None}
    average = (Decimal(sum(ratings)) / len(ratings)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    number = None
    if len(ratings) >= RATED_MATCHES_FOR_NUMBER:
        number = int((average * RATING_TO_NUMBER).to_integral_value(rounding=ROUND_HALF_UP))
    return {"average": float(average), "rated_matches": len(ratings), "number": number}


def _counted(value, one, many) -> str:
    return one if value == 1 else many


def _headline(totals, highlights, counts_clean_sheets) -> dict:
    """
    The stat Goatza Black leads with: the highest of goals, assists and clean
    sheets (clean sheets only for a Goalkeeper or a Defender). A tie goes to
    the first of those three. All of them 0 → the matches played.
    """
    candidates = [
        ("goals", totals["goals"], "Goal", "Goals"),
        ("assists", totals["assists"], "Assist", "Assists"),
    ]
    if counts_clean_sheets:
        candidates.append(
            ("clean_sheets", highlights["clean_sheets"], "Clean sheet", "Clean sheets")
        )
    # max() keeps the FIRST of equal values, which is the tie rule.
    key, value, one, many = max(candidates, key=lambda row: row[1])
    if value <= 0:
        key, value, one, many = "matches", totals["matches"], "Match", "Matches"
    return {"key": key, "value": value, "label": _counted(value, one, many)}


def _current_club(user, sport_id=None):
    """
    ``{name, initials}`` of the player's current club, or None.

    Current = a career entry with no end date (``is_current`` implies one, a
    DB check). Of those: the card's sport first when it names one, then a
    VERIFIED one over a claim, then the one marked current, then the most
    recently started — the profile's own order (current first, then newest),
    with verification ahead of it. Not verified-only, as the profile share card
    is: that card prints "Verified by the club on Goatza" and this one doesn't,
    and the match cards already print the player's own team.
    """
    rows = list(
        CareerEntry.objects
        .filter(user=user, end_date__isnull=True)
        .exclude(organization_name="")
        .values("organization_name", "verification_status", "is_current", "start_date", "sport_id")
    )
    if not rows:
        return None
    verified = CareerEntry.VerificationStatus.VERIFIED
    best = max(
        rows,
        key=lambda row: (
            bool(sport_id) and str(row["sport_id"]) == str(sport_id),
            row["verification_status"] == verified,
            row["is_current"],
            row["start_date"] or date.min,
        ),
    )
    name = best["organization_name"].strip()
    return {"name": name, "initials": crest_initials(name)}


def _cv_public(user) -> bool:
    """
    Would a visitor reach their public Sports CV? The CV's own gate
    (``cv.selectors.get_cv_user``) as one query: a player, not a minor, a
    public profile, and the CV not switched off (a missing settings row is the
    default: on). The card's QR points at the CV only then.
    """
    # Imported here: the public profile selectors import half the apps, and
    # the matches app is one they may come to need.
    from core.selectors.public_profile_selectors import public_users_queryset

    if user.role != User.Role.PLAYER or user.is_minor:
        return False
    return (
        public_users_queryset()
        .filter(pk=user.pk)
        .exclude(cv_settings__is_enabled=False)
        .exists()
    )


def _player(user, sport_id, position) -> dict:
    profile = getattr(user, "profile", None)
    limited = bool(user.is_minor)
    block = player_block(user, sport_id, position)
    if limited and not minor_photo_allowed(user):
        block["photo_url"] = None

    birthdate = getattr(profile, "birthdate", None)
    height = getattr(profile, "height_cm", None)
    weight = getattr(profile, "weight_kg", None)
    country = (getattr(profile, "country_code", "") or "").strip().upper()
    return {
        **block,
        "position_short": position_short(block["position"]),
        # Whether a clean sheet counts for them (rules.keeps_clean_sheets):
        # the headline and Ultimate's stat block both ask.
        "keeps_clean_sheets": keeps_clean_sheets(position),
        "age_group": None if limited else age_group_badge(birthdate),
        "birth_year": None if limited or birthdate is None else birthdate.year,
        "height_cm": None if limited else height,
        "weight_kg": None if limited or weight is None else float(weight),
        "city": (getattr(profile, "city", "") or "").strip() or None,
        "country_code": country or None,
        "club": _current_club(user, sport_id),
        "cv_public": _cv_public(user),
        "is_limited_view": limited,
    }


def _badge_rows(user) -> list:
    """
    The player's earned badges, ONE query: the same set the badges page
    counts (``badges_for``: active badges covering any of their sports, or
    every sport), with the badge joined for the milestones.
    """
    from apps.sports.models import UserSport

    through = Badge.sports.through
    any_sport = through.objects.filter(badge_id=OuterRef("badge_id"))
    their_sport = any_sport.filter(
        sport_id__in=UserSport.objects.filter(user=user).values("sport_id")
    )
    return list(
        UserBadge.objects
        .filter(user=user, badge__is_active=True)
        .filter(~Exists(any_sport) | Exists(their_sport))
        .select_related("badge")
    )


def _zone(user):
    """The player's own time zone (TrainingSettings, the streak's), else the server's."""
    from apps.training.models import TrainingSettings

    name = (
        TrainingSettings.objects.filter(user=user)
        .values_list("timezone", flat=True)
        .first()
    )
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.get_current_timezone()


def _milestones(matches, badges, season, zone) -> list:
    """
    This season's moments, newest first, at most ``MAX_MILESTONES``: every
    hat-trick and every player-of-the-match game, and every badge whose latest
    tier came this year (in the player's own time zone). One match with both
    lists the hat-trick first.
    """
    found = []
    for row in matches:
        keys = highlights_of(row)
        for kind, key, rank in (("hat_trick", HAT_TRICK, 1), ("potm", PLAYER_OF_MATCH, 0)):
            if key not in keys:
                continue
            found.append(((row.date, row.created_at, rank), {
                "id": f"match:{row.id}:{kind}",
                "kind": kind,
                "title": MILESTONE_TITLES[kind],
                "date": row.date.isoformat(),
                "match": _match_row(row),
                "badge": None,
            }))

    for row in badges:
        moment = timezone.localtime(row.upgraded_at, zone)
        if moment.year != season:
            continue
        found.append(((moment.date(), row.upgraded_at, 0), {
            "id": f"badge:{row.id}",
            "kind": "badge",
            "title": row.badge.name,
            "date": moment.date().isoformat(),
            "match": None,
            "badge": {"name": row.badge.name, "tier": row.tier, "icon": row.badge.icon},
        }))

    found.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in found[:MAX_MILESTONES]]


def _badges_earned_in(badges, season, zone) -> int:
    """
    How many badges were FIRST earned in ``season``, in the player's own time
    zone. The card prints it under "MY {season} SEASON", so a badge from
    another year would claim that year's work for this one. A later tier is
    not a new badge: it counts in the year of its first (``earned_at``), and
    only the milestones read ``upgraded_at``.
    """
    return sum(
        1 for row in badges if timezone.localtime(row.earned_at, zone).year == season
    )


def player_card_designs(user) -> dict:
    """Which looks the plan includes. ``card_designs``' pattern; no look hides the mark."""
    allowed = entitlements.is_enabled(
        entitlements.account_for_user(user), FeatureKey.PERSON_PLAYER_CARD_DESIGNS
    )
    return {
        "allowed": list(PLAYER_CARD_DESIGNS if allowed else FREE_PLAYER_CARD_DESIGNS),
        "all": list(PLAYER_CARD_DESIGNS),
        # Every player card carries Goatza's mark: it IS the card's frame.
        "can_hide_mark": False,
    }


# ---------------------------------------------------------------------------
# GET /matches/card/player
# ---------------------------------------------------------------------------

def player_card(user, season, sport_id=None, milestone=None) -> dict:
    matches = _season_matches(user, season, sport_id)
    position = primary_position(user, sport_id)
    player = _player(user, sport_id, position)

    totals = _totals(matches)
    highlights = _highlight_counts(matches)
    badges = _badge_rows(user)
    zone = _zone(user)
    milestones = _milestones(matches, badges, season, zone)
    tier, tier_label = tier_of(totals["matches"])

    return {
        "season": season,
        "player": player,
        "totals": totals,
        "highlights": highlights,
        "badges_earned": _badges_earned_in(badges, season, zone),
        "rating": _rating(matches),
        "tier": tier,
        "tier_label": tier_label,
        "headline": _headline(totals, highlights, player["keeps_clean_sheets"]),
        "milestones": milestones,
        "milestone": next(
            (item for item in milestones if item["id"] == milestone),
            milestones[0] if milestones else None,
        ),
        "designs": player_card_designs(user),
    }
