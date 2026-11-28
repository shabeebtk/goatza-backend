"""
Every scouting write. The owner's User row is the first lock of each one
(``access.lock_owner``), and every plan check runs under it.

FREE vs PRO (``person.scout_tools``):

  * ADD to the default list: everyone, up to ``person.watchlist_players``
    (25 on Free, no plan limit on Pro) and never past the code's own ceiling
    of 1,000 (``watchlist_full``). Every entry of the owner counts, on every
    list, hidden ones included.
  * ADD to another list, EDIT, MOVE, and creating / renaming / deleting /
    reordering lists: Pro.
  * REMOVE: always, any list, any plan.

DOWNGRADE (Plans rule 4): nothing is deleted or hidden. A Free account still
reads everything it has and can remove anything; it can't add past 25, add to
a non-default list, edit, move, compare or print.
"""

from django.db import IntegrityError, transaction
from django.db.models import Max

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.scouting.errors import (
    REORDER_MESSAGE,
    already_on_list,
    cannot_delete_default,
    entry_not_found,
    invalid,
    list_limit,
    list_not_found,
    player_not_found,
    watchlist_full,
)
from apps.scouting.models import (
    LIST_NAME_MAX,
    NOTE_MAX,
    RATING_MAX,
    RATING_MIN,
    TAG_MAX_LEN,
    TAGS_MAX,
    Watchlist,
    WatchlistEntry,
)
from apps.scouting.selectors.visibility import find_visible_player, visible_entries
from apps.scouting.services.access import (
    account_of,
    ensure_default_list,
    lock_owner,
    require_pro,
    require_scout,
)
from utils.validations import is_valid_uuid

# The code's own ceilings. The plan's number applies under MAX_ENTRIES.
MAX_LISTS = 50
MAX_ENTRIES = 1000

NAME_TAKEN_MESSAGE = "You already have a list with this name."


# ---------------------------------------------------------------------
# Cleaning — one value each; raises ``invalid`` naming the field
# ---------------------------------------------------------------------

def clean_name(value):
    if not isinstance(value, str):
        raise invalid("Give the list a name.", "name")
    value = value.strip()
    if not 1 <= len(value) <= LIST_NAME_MAX:
        raise invalid(
            f"A list name is 1 to {LIST_NAME_MAX} characters.", "name"
        )
    return value


def clean_rating(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise invalid("Choose a rating from 1 to 5.", "rating")
    if not RATING_MIN <= value <= RATING_MAX:
        raise invalid("Choose a rating from 1 to 5.", "rating")
    return value


def clean_stage(value):
    if value not in WatchlistEntry.Stage.values:
        raise invalid("Choose a valid stage.", "stage")
    return value


def clean_tags(value):
    """
    Up to 5, each trimmed and 1–24 characters, de-duplicated
    case-insensitively with the first spelling kept.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise invalid("Tags must be a list.", "tags")

    tags, seen = [], set()
    for tag in value:
        if not isinstance(tag, str):
            raise invalid("Each tag must be text.", "tags")
        tag = tag.strip()
        if not 1 <= len(tag) <= TAG_MAX_LEN:
            raise invalid(f"A tag is 1 to {TAG_MAX_LEN} characters.", "tags")
        if tag.lower() in seen:
            continue
        seen.add(tag.lower())
        tags.append(tag)

    if len(tags) > TAGS_MAX:
        raise invalid(f"Use up to {TAGS_MAX} tags.", "tags")
    return tags


def clean_note(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise invalid("The note must be text.", "note")
    value = value.strip()
    if len(value) > NOTE_MAX:
        raise invalid(f"A note can be up to {NOTE_MAX} characters.", "note")
    return value


def _list_id(value):
    """None for "the default list", else a valid id or 404."""
    if value is None or value == "":
        return None
    if not is_valid_uuid(str(value)):
        raise list_not_found()
    return str(value)


def _owner_list(owner, list_id):
    watchlist = Watchlist.objects.filter(id=list_id, owner=owner).first()
    if watchlist is None:
        raise list_not_found()
    return watchlist


def _visible_entry(owner, entry_id):
    """One of the owner's VISIBLE entries, or 404 (a hidden one reads as gone)."""
    entry = (
        visible_entries(owner).filter(id=entry_id).first()
        if is_valid_uuid(str(entry_id)) else None
    )
    if entry is None:
        raise entry_not_found()
    return entry


def _name_taken(owner, name, exclude_id=None):
    rows = Watchlist.objects.filter(owner=owner, name__iexact=name)
    if exclude_id is not None:
        rows = rows.exclude(id=exclude_id)
    return rows.exists()


# ---------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------

class WatchlistService:

    @staticmethod
    def add(actor, payload):
        """
        ``(entry, created)``. Already on that list → the existing entry and
        False (the view answers 200). No ``list_id`` → the default list.
        """
        user = require_scout(actor)
        list_id = _list_id(payload.get("list_id"))
        username = payload.get("username")

        with transaction.atomic():
            owner = lock_owner(user)

            player = find_visible_player(owner, username)
            if player is None:
                raise player_not_found()

            if list_id is None:
                watchlist = ensure_default_list(owner)
            else:
                watchlist = _owner_list(owner, list_id)
                if not watchlist.is_default:
                    require_pro(owner)

            existing = (
                WatchlistEntry.objects
                .filter(watchlist=watchlist, player=player)
                .first()
            )
            if existing is not None:
                existing.player = player
                return existing, False

            # EVERY entry of the owner, on every list, hidden ones included:
            # a hidden entry still exists, so it still takes a place.
            account = account_of(owner)
            used = WatchlistEntry.objects.filter(owner=owner).count()
            refused = entitlements.check_limit(
                account, FeatureKey.PERSON_WATCHLIST_PLAYERS, used,
                ceiling=MAX_ENTRIES,
            )
            if refused == entitlements.CEILING:
                raise watchlist_full(
                    entitlements.effective_limit(
                        account, FeatureKey.PERSON_WATCHLIST_PLAYERS,
                        ceiling=MAX_ENTRIES,
                    )
                )

            entry = WatchlistEntry.objects.create(
                watchlist=watchlist, owner=owner, player=player
            )
        return entry, True

    @staticmethod
    def remove(actor, entry_id):
        """Always allowed, any list, any plan — a hidden entry included."""
        user = require_scout(actor)
        if not is_valid_uuid(str(entry_id)):
            raise entry_not_found()

        with transaction.atomic():
            owner = lock_owner(user)
            deleted, _ = WatchlistEntry.objects.filter(
                id=entry_id, owner=owner
            ).delete()
        if not deleted:
            raise entry_not_found()

    @staticmethod
    def edit(actor, entry_id, payload):
        """Partial: only what is sent changes. Pro."""
        user = require_scout(actor)

        changes = {}
        if "rating" in payload:
            changes["rating"] = clean_rating(payload.get("rating"))
        if "stage" in payload:
            changes["stage"] = clean_stage(payload.get("stage"))
        if "tags" in payload:
            changes["tags"] = clean_tags(payload.get("tags"))
        if "note" in payload:
            changes["note"] = clean_note(payload.get("note"))

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            entry = _visible_entry(owner, entry_id)

            fields = [
                name for name, value in changes.items()
                if getattr(entry, name) != value
            ]
            for name in fields:
                setattr(entry, name, changes[name])
            if fields:
                entry.save(update_fields=[*fields, "updated_at"])
        return entry

    @staticmethod
    def move(actor, entry_id, payload):
        """To another of the owner's lists. Pro. Already there → 409."""
        user = require_scout(actor)
        list_id = _list_id(payload.get("list_id"))
        if list_id is None:
            raise invalid("Choose a list.", "list_id")

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            entry = _visible_entry(owner, entry_id)
            target = _owner_list(owner, list_id)

            if target.id == entry.watchlist_id:
                return entry
            if WatchlistEntry.objects.filter(
                watchlist=target, player_id=entry.player_id
            ).exists():
                raise already_on_list()

            entry.watchlist = target
            entry.save(update_fields=["watchlist", "updated_at"])
        return entry


# ---------------------------------------------------------------------
# Lists (all Pro)
# ---------------------------------------------------------------------

class WatchlistListService:

    @staticmethod
    def create(actor, payload):
        user = require_scout(actor)
        name = clean_name(payload.get("name"))

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            ensure_default_list(owner)

            if Watchlist.objects.filter(owner=owner).count() >= MAX_LISTS:
                raise list_limit(MAX_LISTS)
            if _name_taken(owner, name):
                raise invalid(NAME_TAKEN_MESSAGE, "name")

            top = Watchlist.objects.filter(owner=owner).aggregate(
                top=Max("order")
            )["top"]
            try:
                with transaction.atomic():
                    return Watchlist.objects.create(
                        owner=owner, name=name, order=(top or 0) + 1
                    )
            except IntegrityError:
                raise invalid(NAME_TAKEN_MESSAGE, "name")

    @staticmethod
    def rename(actor, list_id, payload):
        """The default list can be renamed too."""
        user = require_scout(actor)
        name = clean_name(payload.get("name"))

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            watchlist = _owner_list(owner, list_id)

            if _name_taken(owner, name, exclude_id=watchlist.id):
                raise invalid(NAME_TAKEN_MESSAGE, "name")
            if watchlist.name != name:
                watchlist.name = name
                watchlist.save(update_fields=["name", "updated_at"])
        return watchlist

    @staticmethod
    def delete(actor, list_id):
        """Deletes the list AND its entries. Never the default list."""
        user = require_scout(actor)

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            watchlist = _owner_list(owner, list_id)
            if watchlist.is_default:
                raise cannot_delete_default()

            entries = WatchlistEntry.objects.filter(watchlist=watchlist).count()
            watchlist.delete()
        return entries

    @staticmethod
    def reorder(actor, payload):
        """``ids`` must be exactly the owner's list ids, each once."""
        user = require_scout(actor)
        ids = payload.get("ids")
        if not isinstance(ids, list) or not all(
            isinstance(value, str) and is_valid_uuid(value) for value in ids
        ):
            raise invalid(REORDER_MESSAGE, "ids")

        with transaction.atomic():
            owner = lock_owner(user)
            require_pro(owner)
            ensure_default_list(owner)

            rows = {
                str(row.id): row for row in Watchlist.objects.filter(owner=owner)
            }
            if len(ids) != len(set(ids)) or set(ids) != set(rows):
                raise invalid(REORDER_MESSAGE, "ids")

            changed = []
            for index, list_id in enumerate(ids):
                row = rows[list_id]
                if row.order != index:
                    row.order = index
                    changed.append(row)
            if changed:
                Watchlist.objects.bulk_update(changed, ["order"])

        return [rows[list_id] for list_id in ids]
