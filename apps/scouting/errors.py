"""
The one refusal type for scouting: a stable code the client switches on and a
human sentence it can show (the squads / orgpages shape).

The codes are a contract with the frontend. Add one; never rename one.

    not_found, forbidden, switch_to_personal, not_a_scout, invalid,
    list_limit, cannot_delete_default, already_on_list, watchlist_full,
    throttled

plus ``plan_required`` / ``plan_limit`` from billing (``plan_error_response``).

``not_found`` for a player is ONE answer for every miss — no such username,
not a player, deactivated, deletion requested, the owner themselves, a block
either way — and never says which. ``forbidden`` and ``throttled`` come from
the views' error mixin.
"""


class ScoutingError(Exception):
    """
    ``field`` names the request field the sentence is about, when there is
    one, so a form can put it under the right input. It rides in the standard
    ``errors`` body; the code is what the client branches on.
    """

    def __init__(self, code, message, status_code=400, field=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field


SWITCH_TO_PERSONAL_MESSAGE = "Switch to your personal account to do this."
NOT_A_SCOUT_MESSAGE = "Scouting tools are for coaches and scouts."
PLAYER_NOT_FOUND_MESSAGE = "Player not found"
LIST_NOT_FOUND_MESSAGE = "This list wasn't found."
ENTRY_NOT_FOUND_MESSAGE = "This player isn't on your watchlists."
LIST_LIMIT_MESSAGE = "You can have up to {limit} lists."
CANNOT_DELETE_DEFAULT_MESSAGE = (
    "Your first list can't be deleted. You can rename it."
)
ALREADY_ON_LIST_MESSAGE = "This player is already on that list."
WATCHLIST_FULL_MESSAGE = "You can watch up to {limit} players."
REORDER_MESSAGE = "The lists changed. Refresh and try again."
COMPARE_MESSAGE = "Choose 2 or 3 players from your watchlists to compare."


def invalid(message, field):
    return ScoutingError("invalid", message, field=field)


def switch_to_personal():
    return ScoutingError(
        "switch_to_personal", SWITCH_TO_PERSONAL_MESSAGE, status_code=403
    )


def not_a_scout():
    return ScoutingError("not_a_scout", NOT_A_SCOUT_MESSAGE, status_code=403)


def player_not_found():
    return ScoutingError(
        "not_found", PLAYER_NOT_FOUND_MESSAGE, status_code=404, field="username"
    )


def list_not_found():
    return ScoutingError(
        "not_found", LIST_NOT_FOUND_MESSAGE, status_code=404, field="list_id"
    )


def entry_not_found():
    return ScoutingError("not_found", ENTRY_NOT_FOUND_MESSAGE, status_code=404)


def list_limit(limit):
    return ScoutingError("list_limit", LIST_LIMIT_MESSAGE.format(limit=limit))


def cannot_delete_default():
    return ScoutingError("cannot_delete_default", CANNOT_DELETE_DEFAULT_MESSAGE)


def already_on_list():
    return ScoutingError(
        "already_on_list", ALREADY_ON_LIST_MESSAGE, status_code=409,
        field="list_id",
    )


def watchlist_full(limit):
    # "1,000" at the code's ceiling; while plans don't decide the feature the
    # number is the catalog default instead (effective_limit, never a constant).
    return ScoutingError(
        "watchlist_full", WATCHLIST_FULL_MESSAGE.format(limit=f"{limit:,}"),
        field="username",
    )
