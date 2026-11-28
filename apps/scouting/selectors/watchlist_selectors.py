"""
Every scouting read — the owner's own, and nobody else's.

READING IS NEVER GATED. A Free account (a downgraded one included) reads every
list, note, rating, tag and stage it has, with every filter and sort. Only
compare and the report are Pro (the views call ``require_pro``).

Every read goes through ``visible_entries`` (read-time hiding; see
``visibility.py``), so counts here are VISIBLE entries. The limit counts every
entry, hidden ones included — the write side does that count itself.
"""

import base64
import binascii
import json
from collections import Counter
from datetime import datetime

from django.db.models import BooleanField, Count, F, Q, Value
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, Lower
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.serializers.public_profile_serializers import (
    PublicUserProfileSerializer,
)
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.careers.models import CareerEntry
from apps.highlights.selectors.highlight_selectors import (
    visible_highlight_counts_for,
)
from apps.scouting.errors import COMPARE_MESSAGE, invalid, list_not_found
from apps.scouting.models import TAG_MAX_LEN, Watchlist, WatchlistEntry
from apps.scouting.selectors.visibility import visible_entries
from apps.scouting.serializers import entry_payloads, list_payload
from apps.scouting.services.access import (
    account_of,
    ensure_default_list,
    has_pro_tools,
)
from utils.validations import is_valid_uuid

PAGE_SIZE = 20
REPORT_MAX = 200
OVERVIEW_TAGS_MAX = 30
Q_MAX = 100
SORTS = ("added", "rating", "name")
DEFAULT_SORT = "added"
COMPARE_MIN = 2
COMPARE_MAX = 3
BAD_CURSOR = "This list changed. Refresh and try again."

# Case-insensitive "this tag is on the entry" over the JSON list. Tags are
# de-duplicated per entry case-insensitively on write, but two entries can
# spell one tag differently, and the filter should find both.
_HAS_TAG_SQL = (
    'EXISTS (SELECT 1 FROM jsonb_array_elements_text('
    '"scouting_watchlist_entries"."tags") AS t(v) WHERE lower(t.v) = lower(%s))'
)


def owner_list(owner, list_id):
    """One of the owner's lists, or 404. Another person's id reads as missing."""
    watchlist = (
        Watchlist.objects.filter(id=list_id, owner=owner).first()
        if is_valid_uuid(str(list_id)) else None
    )
    if watchlist is None:
        raise list_not_found()
    return watchlist


# ---------------------------------------------------------------------
# GET overview
# ---------------------------------------------------------------------

def _visible_counts(owner):
    """``{watchlist_id: visible entries}`` — one grouped query."""
    rows = (
        visible_entries(owner)
        .order_by()
        .values("watchlist_id")
        .annotate(n=Count("id"))
    )
    return {row["watchlist_id"]: row["n"] for row in rows}


def owner_tags(owner):
    """
    The owner's distinct tags, most used first (ties alphabetical), at most
    30. Case-insensitive: the newest entry's spelling is the one shown.
    """
    counts = Counter()
    spelling = {}
    rows = visible_entries(owner).order_by("-added_at", "-id").values_list(
        "tags", flat=True
    )
    for tags in rows:
        for tag in tags or []:
            if not isinstance(tag, str):
                continue
            key = tag.lower()
            counts[key] += 1
            spelling.setdefault(key, tag)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [spelling[key] for key, _ in ranked[:OVERVIEW_TAGS_MAX]]


def overview(owner):
    ensure_default_list(owner)
    account = account_of(owner)
    counts = _visible_counts(owner)
    lists = Watchlist.objects.filter(owner=owner).order_by("order", "created_at", "id")

    return {
        "lists": [list_payload(row, counts.get(row.id, 0)) for row in lists],
        # Visible entries across every list: the same unit as the limit (one
        # player on two lists is two), so the meter and the add agree.
        "total_players": sum(counts.values()),
        # No ceiling here: on a plan with no limit this is null.
        "limit": entitlements.effective_limit(
            account, FeatureKey.PERSON_WATCHLIST_PLAYERS
        ),
        "pro": has_pro_tools(owner),
        "stages": [
            {"key": key, "label": str(label)}
            for key, label in WatchlistEntry.Stage.choices
        ],
        "tags": owner_tags(owner),
    }


def list_with_count(owner, watchlist):
    count = visible_entries(owner).filter(watchlist=watchlist).count()
    return list_payload(watchlist, count)


def lists_with_counts(owner, rows):
    """Several lists' payloads with one grouped count."""
    counts = _visible_counts(owner)
    return [list_payload(row, counts.get(row.id, 0)) for row in rows]


# ---------------------------------------------------------------------
# GET lists/<id>/entries
# ---------------------------------------------------------------------

def _encode_cursor(sort, values):
    raw = json.dumps([sort, *values])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(value, sort):
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError, binascii.Error):
        raise invalid(BAD_CURSOR, "cursor")
    if not isinstance(data, list) or len(data) < 3 or data[0] != sort:
        raise invalid(BAD_CURSOR, "cursor")
    return data[1:]


def _cursor_moment(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise invalid(BAD_CURSOR, "cursor")
    if moment.tzinfo is None:
        raise invalid(BAD_CURSOR, "cursor")
    return moment


def _cursor_id(value):
    if not is_valid_uuid(str(value)):
        raise invalid(BAD_CURSOR, "cursor")
    return value


def _parse_sort(params):
    sort = (params.get("sort") or "").strip() or DEFAULT_SORT
    if sort not in SORTS:
        raise invalid("Choose a valid sort.", "sort")
    return sort


def _filtered(owner, watchlist, params):
    rows = visible_entries(owner).filter(watchlist=watchlist)

    stage = (params.get("stage") or "").strip()
    if stage:
        if stage not in WatchlistEntry.Stage.values:
            raise invalid("Choose a valid stage.", "stage")
        rows = rows.filter(stage=stage)

    tag = (params.get("tag") or "").strip()
    if tag:
        if len(tag) > TAG_MAX_LEN:
            raise invalid("Choose a valid tag.", "tag")
        rows = rows.annotate(
            _has_tag=RawSQL(_HAS_TAG_SQL, (tag,), output_field=BooleanField())
        ).filter(_has_tag=True)

    min_rating = (params.get("min_rating") or "").strip()
    if min_rating:
        if min_rating not in ("1", "2", "3", "4", "5"):
            raise invalid("Choose a rating from 1 to 5.", "min_rating")
        rows = rows.filter(rating__gte=int(min_rating))

    q = (params.get("q") or "").strip()[:Q_MAX]
    if q:
        rows = rows.filter(
            Q(player__profile__name__icontains=q)
            | Q(player__username__icontains=q)
        )

    return rows


def _sorted(rows, sort):
    if sort == "rating":
        return rows.order_by(
            F("rating").desc(nulls_last=True), "-added_at", "-id"
        )
    if sort == "name":
        return rows.annotate(
            _name=Lower(Coalesce("player__profile__name", Value("")))
        ).order_by("_name", "id")
    return rows.order_by("-added_at", "-id")


def _after(rows, sort, cursor):
    """Keyset: the rows strictly after the cursor's row, in this sort."""
    values = _decode_cursor(cursor, sort)

    if sort == "name":
        name, entry_id = values[0], _cursor_id(values[1])
        if not isinstance(name, str):
            raise invalid(BAD_CURSOR, "cursor")
        return rows.filter(Q(_name__gt=name) | Q(_name=name, id__gt=entry_id))

    if sort == "rating":
        if len(values) != 3:
            raise invalid(BAD_CURSOR, "cursor")
        rating, moment, entry_id = (
            values[0], _cursor_moment(values[1]), _cursor_id(values[2])
        )
        later = Q(added_at__lt=moment) | Q(added_at=moment, id__lt=entry_id)
        if rating is None:
            return rows.filter(Q(rating__isnull=True) & later)
        if not isinstance(rating, int) or isinstance(rating, bool):
            raise invalid(BAD_CURSOR, "cursor")
        return rows.filter(
            Q(rating__lt=rating)
            | Q(rating__isnull=True)
            | (Q(rating=rating) & later)
        )

    moment, entry_id = _cursor_moment(values[0]), _cursor_id(values[1])
    return rows.filter(
        Q(added_at__lt=moment) | Q(added_at=moment, id__lt=entry_id)
    )


def _cursor_for(entry, sort):
    if sort == "name":
        return _encode_cursor(sort, [entry._name, str(entry.id)])
    if sort == "rating":
        return _encode_cursor(
            sort, [entry.rating, entry.added_at.isoformat(), str(entry.id)]
        )
    return _encode_cursor(sort, [entry.added_at.isoformat(), str(entry.id)])


def entries_page(owner, watchlist, params):
    """
    ``{results, next_cursor}``: 20 a page, newest added first by default.
    The cursor is opaque and tied to its sort: a page never repeats or skips
    an entry when others are added while someone scrolls.
    """
    sort = _parse_sort(params)
    rows = _sorted(_filtered(owner, watchlist, params), sort)

    cursor = (params.get("cursor") or "").strip()
    if cursor:
        rows = _after(rows, sort, cursor)

    page = list(rows[: PAGE_SIZE + 1])
    has_more = len(page) > PAGE_SIZE
    page = page[:PAGE_SIZE]

    return {
        "results": entry_payloads(page),
        "next_cursor": _cursor_for(page[-1], sort) if has_more and page else None,
    }


# ---------------------------------------------------------------------
# GET lists/<id>/report (Pro)
# ---------------------------------------------------------------------

def report(owner, watchlist, params):
    """Every visible entry of the list in its current sort, at most 200."""
    sort = _parse_sort(params)
    rows = list(_sorted(_filtered(owner, watchlist, {}), sort)[:REPORT_MAX])
    profile = getattr(owner, "profile", None)

    return {
        "list": {"id": str(watchlist.id), "name": watchlist.name},
        "generated_at": timezone.now().isoformat(),
        "owner_name": getattr(profile, "name", "") or owner.username or "",
        "entries": entry_payloads(rows),
    }


# ---------------------------------------------------------------------
# GET players/<username> — the Watch button
# ---------------------------------------------------------------------

def on_lists(owner, player):
    rows = (
        WatchlistEntry.objects
        .filter(owner=owner, player=player)
        .select_related("watchlist")
        .order_by("watchlist__order", "watchlist__created_at", "watchlist__id")
    )
    return [
        {
            "list_id": str(entry.watchlist_id),
            "list_name": entry.watchlist.name,
            "entry_id": str(entry.id),
        }
        for entry in rows
    ]


# ---------------------------------------------------------------------
# GET compare?entry_ids=a,b[,c] (Pro)
# ---------------------------------------------------------------------

def _compare_ids(raw):
    ids = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not is_valid_uuid(part):
            raise invalid(COMPARE_MESSAGE, "entry_ids")
        if part not in ids:
            ids.append(part)
    if not COMPARE_MIN <= len(ids) <= COMPARE_MAX:
        raise invalid(COMPARE_MESSAGE, "entry_ids")
    return ids


def _profile_facts(players):
    """
    ``{user_id: {height_cm, weight_kg, attributes}}`` by THE PROFILE'S OWN
    RULE: ``PublicUserProfileSerializer`` decides, and nothing here widens it
    (for a minor all three are withheld). ``attributes`` is null when the
    player has no primary sport or the serializer withholds them.
    """
    serializer = PublicUserProfileSerializer()
    facts = {}
    for player in players:
        primary = serializer.get_primary_sport(player)
        withheld = serializer.get_is_limited_view(player)
        facts[player.id] = {
            "height_cm": serializer.get_height_cm(player),
            "weight_kg": serializer.get_weight_kg(player),
            "attributes": (
                None if primary is None or withheld else primary["attributes"]
            ),
        }
    return facts


def _verified_career_counts(player_ids):
    rows = (
        CareerEntry.objects
        .filter(user_id__in=player_ids, verification_status=CareerEntry.VerificationStatus.VERIFIED)
        .order_by()
        .values("user_id")
        .annotate(n=Count("id"))
    )
    return {row["user_id"]: row["n"] for row in rows}


def _match_summary_for(player, viewer):
    """The diary summary, ONLY when the showcase lets this viewer read it."""
    from apps.matches.selectors.summary_selectors import (
        get_showcase_user,
        match_summary,
    )
    from apps.matches.serializers.summary_serializers import (
        MatchSummarySerializer,
    )

    if get_showcase_user(player.username, viewer=viewer) is None:
        return None
    return MatchSummarySerializer(match_summary(player)).data


def compare(owner, actor, raw_ids):
    ids = _compare_ids(raw_ids)
    entries = {
        str(entry.id): entry
        for entry in visible_entries(owner).filter(id__in=ids)
    }
    if len(entries) != len(ids):
        # Another owner's entry, a hidden one, or one that is gone.
        raise invalid(COMPARE_MESSAGE, "entry_ids")
    ordered = [entries[entry_id] for entry_id in ids]

    player_ids = [entry.player_id for entry in ordered]
    players = list(
        User.objects
        .filter(id__in=player_ids)
        .select_related("profile")
        .prefetch_related(
            "sports__sport",
            "positions__position",
            "positions__sport",
            "attributes__attribute",
            "attributes__option",
        )
    )
    by_id = {player.id: player for player in players}
    facts = _profile_facts(players)
    highlights = visible_highlight_counts_for(player_ids, actor)
    careers = _verified_career_counts(player_ids)

    results = []
    for entry, payload in zip(ordered, entry_payloads(ordered)):
        player = by_id[entry.player_id]
        results.append({
            "entry": payload,
            **facts[player.id],
            "highlights_count": highlights.get(player.id, 0),
            "verified_career_count": careers.get(player.id, 0),
            "match_summary": _match_summary_for(player, owner),
        })
    return {"results": results}
