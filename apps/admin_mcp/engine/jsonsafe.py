"""
Turning query rows and script results into JSON a chat can read.

UUID → str; Decimal → str (exact, never a float that rounds money); datetime →
ISO 8601 WITH its offset (a naive one is taken as UTC, which is what Postgres
`timestamp` columns hold here); date/time → ISO; timedelta → seconds; sets and
tuples → lists; model instances → "<app.Model pk>". Bytes are refused, with the
way round it.
"""

import datetime as dt
import decimal
import math
import uuid
from collections.abc import Mapping

from django.db import models


class NotJsonSafe(ValueError):
    pass


BYTES_MESSAGE = (
    "Binary values can't be returned. Select encode(column, 'base64') or "
    "length(column) instead."
)


def to_jsonable(value, *, _depth=0):
    if _depth > 50:
        raise NotJsonSafe("The value is nested too deeply to return.")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.isoformat()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise NotJsonSafe(BYTES_MESSAGE)
    if isinstance(value, models.Model):
        return f"<{value._meta.label} {value.pk}>"
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v, _depth=_depth + 1) for v in value]
    if isinstance(value, models.QuerySet):
        raise NotJsonSafe("A queryset can't be returned as is: use list(qs.values(...)).")
    # Ranges, inet, enums and anything else with a sensible str().
    return str(value)


def cut(text, limit: int) -> str:
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [cut: {len(text) - limit} more characters]"


def cut_strings(value, limit: int = 2000, *, _depth=0):
    """A copy of `value` (JSON) with every string longer than `limit` cut."""
    if _depth > 30:
        return "…"
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, dict):
        return {str(k): cut_strings(v, limit, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [cut_strings(v, limit, _depth=_depth + 1) for v in value]
    return value
