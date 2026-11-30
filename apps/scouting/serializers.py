"""
The scouting payloads. AN ALLOW-LIST: every key is written out. These go only
to the owner of the list — never to the player, never to anyone else.

ONE entry shape for every read (a list page, an add, an edit, a move, compare,
the report). The player block never carries a birthdate or an age: the age
group is ``age_group_badge`` ("U17", "Senior"), computed here.

CONSTANT QUERIES PER PAGE. The caller hands in entries with
``player__profile`` joined (``visible_entries``); this module adds one grouped
query for the primary sports and one for the primary positions of the whole
page, however many entries it has.
"""

from apps.accounts.serializers.public_profile_serializers import age_group_badge
from apps.sports.models import UserSport, UserSportPosition


def _iso(value):
    return value.isoformat() if value else None


def _primary_sports(player_ids):
    """``{user_id: (sport_id, sport_name)}`` — one query."""
    rows = (
        UserSport.objects
        .filter(user_id__in=player_ids, is_primary=True)
        .values_list("user_id", "sport_id", "sport__name")
    )
    return {user_id: (sport_id, name) for user_id, sport_id, name in rows}


def _primary_positions(player_ids):
    """``{(user_id, sport_id): position_name}`` — one query."""
    rows = (
        UserSportPosition.objects
        .filter(user_id__in=player_ids, is_primary=True)
        .values_list("user_id", "sport_id", "position__name")
    )
    return {(user_id, sport_id): name for user_id, sport_id, name in rows}


def _player_payload(player, sports, positions):
    profile = getattr(player, "profile", None)
    sport_id, sport_name = sports.get(player.id, (None, None))
    return {
        "id": str(player.id),
        "username": player.username,
        "name": (getattr(profile, "name", "") or player.username or ""),
        "profile_photo": getattr(profile, "profile_photo", "") or "",
        "headline": getattr(profile, "headline", "") or "",
        "role": player.role,
        "city": getattr(profile, "city", "") or "",
        "primary_sport": sport_name,
        # The primary position IN the primary sport, or null.
        "primary_position": positions.get((player.id, sport_id)) if sport_id else None,
        # The badge, never a birthdate or an age.
        "age_group": age_group_badge(getattr(profile, "birthdate", None)),
        "is_pro": player.is_pro,
    }


def entry_payloads(entries):
    """Every entry's payload, in the order given. Two queries in all."""
    entries = list(entries)
    if not entries:
        return []

    player_ids = {entry.player_id for entry in entries}
    sports = _primary_sports(player_ids)
    positions = _primary_positions(player_ids)

    return [
        {
            "id": str(entry.id),
            "list_id": str(entry.watchlist_id),
            "added_at": _iso(entry.added_at),
            "updated_at": _iso(entry.updated_at),
            "rating": entry.rating,
            "stage": entry.stage,
            "tags": list(entry.tags or []),
            "note": entry.note,
            "player": _player_payload(entry.player, sports, positions),
        }
        for entry in entries
    ]


def entry_payload(entry):
    return entry_payloads([entry])[0]


def list_payload(watchlist, count):
    return {
        "id": str(watchlist.id),
        "name": watchlist.name,
        "is_default": watchlist.is_default,
        "order": watchlist.order,
        "count": count,
    }
