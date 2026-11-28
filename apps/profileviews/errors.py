"""
The one refusal type for profile views: a stable code the client switches on
and a sentence it can show. The codes are a contract with the frontend: add
one, never rename one.

    switch_to_personal, invalid_days, invalid_cursor, invalid, forbidden,
    throttled

Recording a view never refuses anything except a throttle: it answers
``{recorded: false}`` and never says why.
"""

SWITCH_TO_PERSONAL_MESSAGE = "Switch to your personal account to do this."
INVALID_DAYS_MESSAGE = "Choose 7, 30 or 90 days."
INVALID_CURSOR_MESSAGE = "This list changed. Refresh and try again."
INVALID_PRIVATE_BROWSING_MESSAGE = "Private browsing must be true or false."


class ProfileViewError(Exception):
    def __init__(self, code, message, status_code=400, field=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field


def switch_to_personal():
    return ProfileViewError(
        "switch_to_personal", SWITCH_TO_PERSONAL_MESSAGE, status_code=403
    )


def invalid_days():
    return ProfileViewError("invalid_days", INVALID_DAYS_MESSAGE, field="days")


def invalid_cursor():
    return ProfileViewError(
        "invalid_cursor", INVALID_CURSOR_MESSAGE, field="cursor"
    )
