"""
The one refusal type for training: a stable code the client switches on and a
human sentence it can show (the scouting shape).

The codes are a contract with the frontend. Add one; never rename one.

    switch_to_personal 403, players_only 403, invalid 400, not_found 404,
    routine_limit 400, custom_limit 400, forbidden 403, throttled 429,
    program_active 409 (+ ``active_program {id, name}``)

plus ``plan_required`` / ``plan_limit`` (403) from billing
(``plan_error_response``). ``forbidden`` and ``throttled`` come from the views'
``handle_exception``.

``not_found`` is ONE answer for every miss of a thing — someone else's, never
there, unpublished, deleted — and never says which.
"""


class TrainingError(Exception):
    """
    ``field`` names the request field the sentence is about, when there is
    one (``items[2].reps``), so a form can put it under the right input. It
    rides in the standard ``errors`` body; the code is what the client
    branches on. ``extra`` adds keys to ``data`` beside the code
    (``program_active`` carries ``active_program``).
    """

    def __init__(self, code, message, status_code=400, field=None, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field
        self.extra = dict(extra or {})


SWITCH_TO_PERSONAL_MESSAGE = "Switch to your personal account to train."
PLAYERS_ONLY_MESSAGE = "Training is for players."
EXERCISE_NOT_FOUND_MESSAGE = "This exercise wasn't found."
ROUTINE_NOT_FOUND_MESSAGE = "This routine wasn't found."
SESSION_NOT_FOUND_MESSAGE = "This session wasn't found."
PROGRAM_NOT_FOUND_MESSAGE = "This program wasn't found."
PROGRAM_ACTIVE_MESSAGE = "You're following {name}. Switch to this program?"
SUMMARY_NOT_FOUND_MESSAGE = "Training summary not found"
ROUTINE_LIMIT_MESSAGE = "You can have up to {n} routines."
CUSTOM_LIMIT_MESSAGE = "You can have up to {n} custom exercises."
BAD_CURSOR = "This list changed. Refresh and try again."


def invalid(message, field=None):
    return TrainingError("invalid", message, field=field)


def switch_to_personal():
    return TrainingError("switch_to_personal", SWITCH_TO_PERSONAL_MESSAGE, status_code=403)


def players_only():
    return TrainingError("players_only", PLAYERS_ONLY_MESSAGE, status_code=403)


def not_found(message=EXERCISE_NOT_FOUND_MESSAGE):
    return TrainingError("not_found", message, status_code=404)


def routine_limit(n):
    return TrainingError("routine_limit", ROUTINE_LIMIT_MESSAGE.format(n=n))


def custom_limit(n):
    return TrainingError("custom_limit", CUSTOM_LIMIT_MESSAGE.format(n=n))


def program_active(program):
    """409: another program is active; ``switch: true`` leaves it for this one."""
    return TrainingError(
        "program_active", PROGRAM_ACTIVE_MESSAGE.format(name=program.name), status_code=409,
        extra={"active_program": {"id": str(program.id), "name": program.name}},
    )
