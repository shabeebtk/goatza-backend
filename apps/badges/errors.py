"""
The one refusal type for badges: a stable code the client switches on and a
human sentence it can show (the training shape).

    switch_to_personal 403, players_only 403 (training's require_player),
    invalid 400, not_found 404, throttled 429

The codes are a contract with the frontend. Add one; never rename one.

``not_found`` on the profile read is ONE answer for every refusal and never
says which. A challenge's ``not_found`` is one answer too: no such slug,
unpublished, outside the player's sports, over (to join), or ended and never
joined (to read).
"""


class BadgesError(Exception):
    """``field`` names the request field the sentence is about, when there is one."""

    def __init__(self, code, message, status_code=400, field=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field


BADGES_NOT_FOUND_MESSAGE = "Badges not found"
CHALLENGE_NOT_FOUND_MESSAGE = "This challenge isn't available."
CHALLENGE_COMPLETED_MESSAGE = "You've completed this challenge."
MAX_SEEN_KEYS = 100


def invalid(message, field=None):
    return BadgesError("invalid", message, field=field)


def not_found(message=BADGES_NOT_FOUND_MESSAGE):
    return BadgesError("not_found", message, status_code=404)


def challenge_not_found():
    return not_found(CHALLENGE_NOT_FOUND_MESSAGE)
