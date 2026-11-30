"""
The refusals of boosts. Each is a ``BillingError`` (a stable ``code``, a
sentence, an HTTP status), so billing's view mixin maps them; spending's
``InsufficientCredits`` (``not_enough_credits``) passes through as it is.

The codes are a contract with the frontend. Add one; never rename one:

  boosts_closed 403    forbidden 403        not_eligible 400
  already_boosted 409  no_location 400      invalid 400
  invalid_days 400     not_found 404        not_active 409
  not_enough_credits 400 (apps.credits)     throttled 429
"""

from apps.billing.errors import BillingError

BOOSTS_CLOSED_MESSAGE = "Boosts aren't available yet."
FORBIDDEN_MESSAGE = "Only an owner can boost for the club."
ALREADY_BOOSTED_MESSAGE = "This is already boosted."
NO_LOCATION_MESSAGE = "Add a location first, so we know who's nearby."
INVALID_DAYS_MESSAGE = "Choose 3, 7 or 14 days."
NOT_FOUND_MESSAGE = "This boost wasn't found."
NOT_ACTIVE_MESSAGE = "This boost has already ended."


def boosts_closed():
    return BillingError("boosts_closed", BOOSTS_CLOSED_MESSAGE, 403)


def forbidden():
    return BillingError("forbidden", FORBIDDEN_MESSAGE, 403)


def not_eligible(reason):
    return BillingError("not_eligible", reason, 400)


def already_boosted():
    return BillingError("already_boosted", ALREADY_BOOSTED_MESSAGE, 409)


def no_location():
    return BillingError("no_location", NO_LOCATION_MESSAGE, 400)


def invalid(message):
    return BillingError("invalid", message, 400)


def invalid_days():
    return BillingError("invalid_days", INVALID_DAYS_MESSAGE, 400)


def not_found():
    return BillingError("not_found", NOT_FOUND_MESSAGE, 404)


def not_active():
    return BillingError("not_active", NOT_ACTIVE_MESSAGE, 409)
