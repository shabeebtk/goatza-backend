"""
Which players a scout may put on a list, and which entries a read shows.

ONE RULE, both halves. A player is VISIBLE to an owner when they are an active
user with role=player, no deletion requested, not the owner, and not blocked
either way with the owner. Adding needs a visible player (every miss is the
same 404, ``player_not_found``).

READ-TIME HIDING. Every read drops an entry whose player is inactive, has
requested deletion, or is in a block with the owner NOW — judged at the
moment of the read, in SQL, so a block landing mid-scroll takes effect on the
next page. A hidden entry still EXISTS: it still counts toward the
watchlist limit (``WatchlistService.add`` counts every entry of the owner),
and it comes back on its own if the block is lifted or the account returns.
The account purge removes the rows for good.
"""

from django.db.models import Exists, OuterRef, Q

from apps.accounts.models import User
from apps.moderation.models import Block
from apps.scouting.models import WatchlistEntry


def block_with_owner(owner_id, player_ref):
    """``Exists`` a block either way between the owner and ``player_ref``."""
    return Exists(
        Block.objects.filter(
            Q(blocker_user_id=owner_id, blocked_user_id=OuterRef(player_ref))
            | Q(blocked_user_id=owner_id, blocker_user_id=OuterRef(player_ref))
        )
    )


def visible_players(owner):
    return (
        User.objects
        .filter(
            is_active=True,
            role=User.Role.PLAYER,
            deletion_requested_at__isnull=True,
        )
        .exclude(id=owner.id)
        .filter(~block_with_owner(owner.id, "pk"))
    )


def find_visible_player(owner, username):
    """The visible player with this username (profile joined), or None."""
    if not isinstance(username, str):
        return None
    username = username.strip().lower()
    if not username:
        return None
    return (
        visible_players(owner)
        .select_related("profile")
        .filter(username=username)
        .first()
    )


def visible_entries(owner):
    """
    The owner's entries a read may show, the player's profile joined. Hidden
    entries are left out here and nowhere else; they still count toward the
    limit (see the module docstring).
    """
    return (
        WatchlistEntry.objects
        .filter(
            owner=owner,
            player__is_active=True,
            player__deletion_requested_at__isnull=True,
        )
        .filter(~block_with_owner(owner.id, "player_id"))
        .select_related("player__profile")
    )
