"""
find_place and place_location: a venue or a city looked up in Google Places,
for a trial's or a session's `location`.

Posters print a venue and a city, never coordinates, and a trial's location
needs coordinates ("location: Latitude and Longitude are required"). The
app's own trial form gets them from Google Places — autocomplete, then
details for the ONE result picked, in one session — and these two tools make
the same two calls through ``places_service``, so its validation, the daily
budget and the usage counting all apply. The AI must never invent
coordinates; this is where it gets them.

Read tools: audited like every tool (one Run row a call), outside the engine,
untouched by block rules — nothing here reads the database. Every
places_service failure becomes a tool error with a sentence; nothing raises.
"""

import logging
import uuid

from django.conf import settings

from apps.admin_mcp.tools.base import ToolOutcome, error_outcome, tool
from apps.places.services import places_service
from apps.places.services.places_service import (
    SKU_AUTOCOMPLETE,
    SKU_DETAILS,
    PlacesNotFound,
    PlacesUnavailable,
    PlacesUpstreamError,
    PlacesValidationError,
)
from services.location.location_service import LocationService

logger = logging.getLogger(__name__)

MAX_RESULTS = 5

NO_COORDINATES = "Google has no coordinates for this place; pick another result."
UNAVAILABLE = (
    "Place search isn't available right now ({reason}). Ask the person for "
    "the exact venue, or try later."
)
NOT_FOUND = (
    "Google doesn't know that place any more. Run find_place again and pick "
    "a result from its answer."
)
NO_RESULTS_NOTE = (
    "No matches. Try the venue with its city (\"<venue>, <city>\"), a nearby "
    "landmark, or ask the person."
)

# places_service names its fields after the HTTP query string; the tools'
# arguments are named differently.
ARGUMENT_FOR_FIELD = {"q": "query", "lat": "near", "lng": "near"}


def _unavailable_reason(sku) -> str:
    """Why places_service answered "search unavailable": it gives one answer
    for all three causes (on purpose, for the app's picker); the person
    talking to the AI is staff and is better served by the cause."""
    from utils.cache import cache_is_degraded

    if not getattr(settings, "GOOGLE_PLACES_API_KEY", None):
        return "it isn't configured on this server"
    if cache_is_degraded():
        return "today's usage can't be checked, so paid searches are paused"
    if sku == SKU_AUTOCOMPLETE:
        used, cap = places_service.autocomplete_usage(), places_service.caps()[SKU_AUTOCOMPLETE]
    else:
        used, cap = places_service.details_usage(), places_service.caps()[SKU_DETAILS]
    if used >= cap:
        return "today's search budget is used up"
    return "Google's quota is used up for now"


def _failure(error, sku) -> ToolOutcome:
    """A places_service exception → a tool error the person can read."""
    if isinstance(error, PlacesValidationError):
        argument = ARGUMENT_FOR_FIELD.get(error.field, error.field)
        message = f"{argument}: {error.message}"
        if error.field == "session":
            message += " Pass the session find_place returned with this result."
        return error_outcome(message)
    if isinstance(error, PlacesUnavailable):
        return error_outcome(UNAVAILABLE.format(reason=_unavailable_reason(sku)))
    if isinstance(error, PlacesNotFound):
        return error_outcome(NOT_FOUND)
    if isinstance(error, PlacesUpstreamError):
        reason = "Google didn't answer in time" if "timed out" in str(error) else "Google answered with an error"
        return error_outcome(UNAVAILABLE.format(reason=reason))
    logger.exception("admin_mcp | place lookup failed | sku=%s", sku)
    return error_outcome(UNAVAILABLE.format(reason=f"{type(error).__name__}"))


# ---------------------------------------------------------------------------
# find_place
# ---------------------------------------------------------------------------


@tool(
    name="find_place",
    title="Find a place",
    description=(
        "Search Google Places for a venue (mode \"place\", the default) or a "
        "city (mode \"city\"), the way the app's trial form does: query like "
        "\"<venue>, <city>\" (at least 3 characters), optionally `near` "
        "{latitude, longitude} to prefer results within ~50 km. Answers "
        "{session, results: [{place_id, name, label, secondary}]} (at most "
        "5). When more than one result could be it, ask the person which. "
        "Then call place_location with that result's place_id and name and "
        "THIS session. Never invent coordinates."
    ),
    schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string", "minLength": 1, "maxLength": 100,
                "description": "What to search for, e.g. \"Ambedkar Stadium, Kochi\".",
            },
            "mode": {
                "type": "string", "enum": ["place", "city"], "default": "place",
                "description": "place: a venue, ground or address (default). city: a town or city.",
            },
            "near": {
                "type": ["object", "null"],
                "description": "Prefer results near this point (a bias, not a filter).",
                "properties": {
                    "latitude": {"type": "number", "minimum": -90, "maximum": 90},
                    "longitude": {"type": "number", "minimum": -180, "maximum": 180},
                },
                "required": ["latitude", "longitude"],
                "additionalProperties": False,
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    read_only=True,
    open_world=True,
)
def find_place(call):
    near = call.args.get("near") or {}
    # A fresh session per search, as the app's picker mints one per search:
    # autocomplete and the one details call after it bill as ONE session.
    session = str(uuid.uuid4())
    try:
        answer = places_service.autocomplete(
            q=call.args["query"],
            session=session,
            mode=call.args.get("mode") or places_service.MODE_PLACE,
            lat=near.get("latitude"),
            lng=near.get("longitude"),
        )
    except Exception as e:  # noqa: BLE001 — every failure is a sentence, none escapes
        return _failure(e, SKU_AUTOCOMPLETE)

    results = [
        {
            "place_id": row.get("place_id"),
            "name": row.get("name") or "",
            "label": row.get("label") or "",
            "secondary": row.get("secondary") or "",
        }
        for row in (answer.get("results") or [])[:MAX_RESULTS]
    ]
    payload = {"session": session, "results": results}
    if not results:
        payload["note"] = NO_RESULTS_NOTE
    return ToolOutcome(payload=payload)


# ---------------------------------------------------------------------------
# place_location
# ---------------------------------------------------------------------------


def location_from_details(place_id, name, details) -> dict:
    """The trial form's location payload — exactly the keys
    LocationService.normalize_data reads — from places_service.details'
    answer. ``type`` is "city" for a result Google types as one of the city
    picker's types (city_primary_types), else "place"."""
    city_types = set(places_service.city_primary_types())
    is_city = bool(city_types & set(details.get("types") or []))
    return {
        "provider": "google",
        "external_id": place_id,
        "name": name,
        "type": "city" if is_city else "place",
        "city": details.get("city") or "",
        "state": details.get("state") or "",
        "country": details.get("country") or "",
        "country_code": details.get("country_code") or "",
        "latitude": details.get("latitude"),
        "longitude": details.get("longitude"),
    }


@tool(
    name="place_location",
    title="Get a place's location",
    description=(
        "The `location` for a trial or a trial session, from one find_place "
        "result: pass its place_id and name, and the SAME session find_place "
        "returned (one search, one billed session). Answers {location: "
        "{provider, external_id, name, type, city, state, country, "
        "country_code, latitude, longitude}} — put it in post_trials' "
        "`location` (and each session's) exactly as it is."
    ),
    schema={
        "type": "object",
        "properties": {
            "place_id": {"type": "string", "minLength": 1, "maxLength": 300},
            "session": {"type": "string", "minLength": 1, "description": "The session find_place returned."},
            "name": {
                "type": "string", "minLength": 1, "maxLength": 255,
                "description": (
                    "The result's `name` from find_place. Google's place details "
                    "don't carry the name, so it comes from the search, as in the app."
                ),
            },
        },
        "required": ["place_id", "session", "name"],
        "additionalProperties": False,
    },
    read_only=True,
    open_world=True,
)
def place_location(call):
    place_id = call.args["place_id"].strip()
    name = call.args["name"].strip()
    if not place_id or not name:
        return error_outcome("place_id and name can't be blank: use a find_place result's.")
    try:
        details = places_service.details(place_id=place_id, session=call.args["session"])
    except Exception as e:  # noqa: BLE001 — every failure is a sentence, none escapes
        return _failure(e, SKU_DETAILS)

    if not LocationService.has_coords(details.get("latitude"), details.get("longitude")):
        return error_outcome(NO_COORDINATES)
    return ToolOutcome(payload={"location": location_from_details(place_id, name, details)})
