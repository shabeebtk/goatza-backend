"""
Small validators the training services share. Each returns the clean value or
raises ``invalid`` naming the request field, so a form can put the sentence
under the right input. Nothing is silently dropped.
"""

import re
from decimal import Decimal

from apps.training import catalog
from apps.training.errors import invalid
from apps.training.services.access import player_sports, primary_sport_id
from utils.validations import is_valid_uuid

ABSENT = object()


def body_of(payload) -> dict:
    return payload if isinstance(payload, dict) else {}


def clean_name(value, field="name", label="Name"):
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 80:
        raise invalid(f"{label} must be 2–80 characters.", field)
    return value.strip()


def clean_text(value, field, maximum, label):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise invalid(f"{label} must be text.", field)
    value = value.strip()
    if len(value) > maximum:
        raise invalid(f"{label} can be at most {maximum} characters.", field)
    return value


def clean_bool(value, field):
    if not isinstance(value, bool):
        raise invalid("Send true or false.", field)
    return value


def clean_int(value, field, minimum, maximum, label, allow_null=False):
    if value is None and allow_null:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise invalid(f"{label} must be a whole number.", field)
    if not minimum <= value <= maximum:
        raise invalid(f"{label} must be between {minimum} and {maximum}.", field)
    return value


def clean_text_list(value, field, maximum, item_max, label):
    if value is None:
        return []
    if not isinstance(value, list):
        raise invalid(f"{label} must be a list.", field)
    if len(value) > maximum:
        raise invalid(f"{label}: at most {maximum}.", field)
    cleaned = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise invalid(f"{label}: every item must be text.", field)
        if len(item.strip()) > item_max:
            raise invalid(f"{label}: each can be at most {item_max} characters.", field)
        cleaned.append(item.strip())
    return cleaned


def clean_keys(value, field, allowed, label):
    """A list of catalog keys, de-duplicated in order; an unknown one is invalid."""
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise invalid(f"{label} must be a list.", field)
    cleaned = []
    for item in value:
        if item not in allowed:
            raise invalid(f"Unknown {label.lower()}: {item}.", field)
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def clean_sport_ids(user, value, *, absent_default):
    """
    ``sport_ids``: each one of the player's own sports; [] = every sport.
    Absent → ``absent_default`` ("primary" = [their primary sport], or []).
    """
    sports = player_sports(user)
    own = {str(row.sport_id) for row in sports}
    if value is ABSENT or value is None:
        if absent_default == "primary":
            primary = primary_sport_id(sports)
            return [primary] if primary else []
        return []
    if not isinstance(value, list):
        raise invalid("sport_ids must be a list.", "sport_ids")
    cleaned = []
    for item in value:
        text = str(item)
        if not is_valid_uuid(text) or text not in own:
            raise invalid("Choose from your own sports.", "sport_ids")
        if text not in cleaned:
            cleaned.append(text)
    by_id = {str(row.sport_id): row.sport_id for row in sports}
    return [by_id[text] for text in cleaned]


def clean_targets(measure_key, values, prefix, *, partial):
    """validate_targets with the error under ``<prefix><field>``."""
    try:
        return catalog.validate_targets(measure_key, values, partial=partial)
    except catalog.CatalogError as exc:
        raise invalid(exc.message, f"{prefix}{exc.field}")


# ---------------------------------------------------------------------------
# YouTube links
# ---------------------------------------------------------------------------

_YOUTUBE_PATTERNS = (
    re.compile(r"^https?://(?:www\.|m\.)?youtube\.com/watch\?(?P<query>.+)$", re.I),
    re.compile(r"^https?://youtu\.be/(?P<id>[A-Za-z0-9_-]{11})(?:\?(?P<query>.*))?$", re.I),
    re.compile(r"^https?://(?:www\.|m\.)?youtube\.com/shorts/(?P<id>[A-Za-z0-9_-]{11})(?:\?(?P<query>.*))?$", re.I),
)
_T_RE = re.compile(r"^(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s?)?$")
YOUTUBE_MESSAGE = "Paste a youtube.com/watch, youtu.be or youtube.com/shorts link."


def _query_params(query):
    params = {}
    for part in (query or "").split("&"):
        key, _, value = part.partition("=")
        if key:
            params.setdefault(key, value)
    return params


def _start_seconds(raw):
    if not raw:
        return 0
    match = _T_RE.match(raw.strip())
    if not match or not any(match.groupdict().values()):
        return 0
    hours, minutes, seconds = (int(match.group(name) or 0) for name in ("h", "m", "s"))
    return hours * 3600 + minutes * 60 + seconds


def parse_youtube_url(value):
    """``(youtube_id, start_seconds)`` from a watch / youtu.be / shorts link."""
    if not isinstance(value, str):
        raise invalid(YOUTUBE_MESSAGE, "youtube_url")
    url = value.strip()
    for pattern in _YOUTUBE_PATTERNS:
        match = pattern.match(url)
        if not match:
            continue
        groups = match.groupdict()
        params = _query_params(groups.get("query"))
        youtube_id = groups.get("id") or params.get("v", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", youtube_id or ""):
            break
        return youtube_id, _start_seconds(params.get("t") or params.get("start"))
    raise invalid(YOUTUBE_MESSAGE, "youtube_url")


def as_decimal(value):
    return Decimal(str(value)) if value is not None else None
