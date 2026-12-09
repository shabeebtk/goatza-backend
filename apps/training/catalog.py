"""
The training catalogs that live in CODE: data the client renders (labels,
units, ranges) and the rules every set and target is held to.

Nothing outside this module compares one of these by its label. A key is the
contract with the frontend: add one, never rename one.

What lives in the DATABASE instead (categories, equipment, goals, the library)
is admin data and is seeded by ``seed_training_catalog``.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# ---------------------------------------------------------------------------
# simple lists: (key, label)
# ---------------------------------------------------------------------------

LEVELS = (
    ("beginner", "Beginner"),
    ("intermediate", "Intermediate"),
    ("advanced", "Advanced"),
)

SPACES = (
    ("home", "Home"),
    ("outdoor", "Garden or park"),
    ("pitch", "Pitch or turf"),
    ("gym", "Gym"),
)

SEASON_PHASES = (
    ("pre_season", "Pre-season"),
    ("in_season", "In season"),
    ("off_season", "Off season"),
)

SESSION_MINUTES = (15, 30, 45, 60, 90)

FREE = "free"
PRO = "pro"
ACCESS = (
    (FREE, "Free"),
    (PRO, "Pro"),
)

# (key, label, pro)
CARD_DESIGNS = (
    ("classic", "Classic", False),
    ("pitch", "Pitch", True),
    ("bold", "Bold", True),
    ("minimal", "Minimal", True),
)

LEVEL_KEYS = frozenset(key for key, _ in LEVELS)
SPACE_KEYS = frozenset(key for key, _ in SPACES)
SEASON_PHASE_KEYS = frozenset(key for key, _ in SEASON_PHASES)
ACCESS_KEYS = frozenset(key for key, _ in ACCESS)
CARD_DESIGN_KEYS = tuple(key for key, _, _ in CARD_DESIGNS)
FREE_CARD_DESIGNS = tuple(key for key, _, pro in CARD_DESIGNS if not pro)

# ---------------------------------------------------------------------------
# the code's own ceilings (not plans: Plans rule 5)
# ---------------------------------------------------------------------------

ROUTINES_CEILING = 200
CUSTOM_EXERCISES_CEILING = 200
ROUTINE_ITEMS_MAX = 30
SESSION_EXERCISES_MAX = 30
SETS_PER_EXERCISE_MAX = 30
SESSION_SETS_MAX = 300
STEPS_MAX = 8
CUES_MAX = 5
MISTAKES_MAX = 5
FOCUS_MAX = 6
YOUTUBE_SEGMENT_MAX_SECONDS = 180

# ---------------------------------------------------------------------------
# FIELDS: the set values a measure can use
# ---------------------------------------------------------------------------

INT = "int"
DECIMAL = "decimal"


def _field(key, label, unit, kind, minimum, maximum, decimals=0):
    return {
        "key": key, "label": label, "unit": unit, "type": kind,
        "decimals": decimals,
        "min": Decimal(str(minimum)) if kind == DECIMAL else minimum,
        "max": Decimal(str(maximum)) if kind == DECIMAL else maximum,
    }


FIELDS = {
    row["key"]: row for row in (
        _field("reps", "Reps", "", INT, 1, 1000),
        _field("weight_kg", "Weight", "kg", DECIMAL, "0", "999.99", 2),
        _field("seconds", "Time", "s", DECIMAL, "0.01", "43200", 2),
        _field("count", "Count", "", INT, 0, 10000),
        _field("distance_m", "Distance", "m", INT, 1, 100000),
        _field("made", "Made", "", INT, 0, 1000),
        _field("attempts", "Attempts", "", INT, 1, 1000),
        _field("rounds", "Rounds", "", INT, 1, 1000),
    )
}

FIELD_KEYS = tuple(FIELDS)

# The routine-target / exercise-default fields (a subset of FIELDS).
TARGET_FIELDS = ("reps", "seconds", "count", "distance_m", "attempts", "weight_kg")

# ---------------------------------------------------------------------------
# MEASURES
# ---------------------------------------------------------------------------

MAX = "max"
MIN = "min"

# A bucket spec on a PB metric: the set field that keeps bests apart, and how
# a value becomes the bucket's integer.
BUCKET_WHOLE_SECONDS = "seconds"
BUCKET_DISTANCE = "distance_m"
BUCKET_ATTEMPTS = "attempts"

# The PB value of best_set is computed, not stored in one field.
VOLUME_FIELD = "volume_kg"


def _metric(key, label, field, best, bucket=None, bucket_label=None):
    return {
        "key": key, "label": label, "field": field, "best": best,
        "bucket": bucket,
        # The label when there is a bucket: "Most in {bucket}s". A metric
        # whose bucket can be 0 ("no time limit") uses `label` for 0.
        "bucket_label": bucket_label,
    }


def _measure(key, label, fields, primary, pb_metrics, optional=(),
             targets=(), checks=()):
    return {
        "key": key, "label": label,
        "fields": tuple(fields),
        "optional_fields": tuple(optional),
        # (field, required)
        "targets": tuple(targets),
        "primary": primary,
        "pb_metrics": tuple(pb_metrics),
        "checks": tuple(checks),
    }


MEASURES = {
    row["key"]: row for row in (
        _measure(
            "reps", "Reps", ["reps"], "reps",
            [_metric("most_reps", "Most reps", "reps", MAX)],
            targets=[("reps", True)],
        ),
        _measure(
            "weight_reps", "Weight × reps", ["weight_kg", "reps"], "weight_kg",
            [
                _metric("heaviest", "Heaviest", "weight_kg", MAX),
                _metric("best_set", "Best set", VOLUME_FIELD, MAX),
            ],
            targets=[("reps", True), ("weight_kg", False)],
        ),
        _measure(
            "time", "Time", ["seconds"], "seconds",
            [_metric("longest", "Longest", "seconds", MAX)],
            targets=[("seconds", True)],
        ),
        _measure(
            "count", "Count", ["count"], "count",
            [_metric("most_count", "Best", "count", MAX)],
            targets=[("count", False)],
        ),
        _measure(
            "count_in_time", "Count in time", ["seconds", "count"], "count",
            [_metric(
                "most_in_time", "Most in time", "count", MAX,
                bucket=BUCKET_WHOLE_SECONDS, bucket_label="Most in {bucket}s",
            )],
            targets=[("seconds", True)],
        ),
        _measure(
            "time_to_complete", "Time to complete", ["seconds"], "seconds",
            [_metric("fastest", "Fastest", "seconds", MIN)],
        ),
        _measure(
            "distance", "Distance", ["distance_m"], "distance_m",
            [_metric("farthest", "Farthest", "distance_m", MAX)],
            targets=[("distance_m", True)],
        ),
        _measure(
            "distance_time", "Distance + time", ["distance_m", "seconds"],
            "seconds",
            [_metric(
                "fastest_over", "Fastest", "seconds", MIN,
                bucket=BUCKET_DISTANCE, bucket_label="Fastest {bucket} m",
            )],
            targets=[("distance_m", True)],
        ),
        _measure(
            "made_attempts", "Made / attempts", ["made", "attempts"], "made",
            [_metric(
                "most_made", "Most made", "made", MAX,
                bucket=BUCKET_ATTEMPTS, bucket_label="Most made of {bucket}",
            )],
            targets=[("attempts", True)],
            checks=["made_le_attempts"],
        ),
        _measure(
            "rounds", "Rounds", ["rounds"], "rounds",
            [_metric(
                "most_rounds", "Most rounds", "rounds", MAX,
                bucket=BUCKET_WHOLE_SECONDS,
                bucket_label="Most rounds in {bucket}s",
            )],
            optional=["seconds"],
            targets=[("seconds", False)],
        ),
    )
}

MEASURE_KEYS = tuple(MEASURES)

# What a custom exercise's defaults fall back to when the player gave none,
# for the targets a measure REQUIRES (a routine item needs them).
FALLBACK_TARGETS = {
    "reps": 10,
    "seconds": Decimal("30"),
    "distance_m": 20,
    "attempts": 10,
}


class CatalogError(ValueError):
    """A value a measure does not accept. ``field`` names the input."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


def measure(key):
    """The measure, or CatalogError on ``measure``."""
    try:
        return MEASURES[key]
    except (KeyError, TypeError):
        raise CatalogError("measure", "Choose a valid measure.")


def _clean_value(field_key, raw):
    spec = FIELDS[field_key]
    label = spec["label"]

    if isinstance(raw, bool):
        raise CatalogError(field_key, f"{label} must be a number.")

    if spec["type"] == INT:
        if isinstance(raw, int):
            value = raw
        else:
            try:
                number = Decimal(str(raw).strip())
            except (InvalidOperation, ValueError):
                raise CatalogError(field_key, f"{label} must be a whole number.")
            if not number.is_finite() or number != number.to_integral_value():
                raise CatalogError(field_key, f"{label} must be a whole number.")
            value = int(number)
    else:
        try:
            value = Decimal(str(raw).strip())
        except (InvalidOperation, ValueError):
            raise CatalogError(field_key, f"{label} must be a number.")
        if not value.is_finite():
            raise CatalogError(field_key, f"{label} must be a number.")
        if value != value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP):
            raise CatalogError(
                field_key, f"{label} can have at most 2 decimal places."
            )
        value = value.quantize(Decimal("0.01"))

    if value < spec["min"] or value > spec["max"]:
        raise CatalogError(
            field_key,
            f"{label} must be between {_plain(spec['min'])} and "
            f"{_plain(spec['max'])}.",
        )
    return value


def _plain(number):
    if isinstance(number, Decimal):
        text = format(number.normalize(), "f")
        return text
    return f"{number:,}" if number >= 10000 else str(number)


def _present(values, key):
    return values.get(key) is not None and values.get(key) != ""


def validate_set(measure_key, values) -> dict:
    """
    One completed set → ``{field: value}`` with exactly the measure's fields
    (required ones present, optional ones when given), ints as int and
    decimals as Decimal with 2 places. Raises CatalogError naming the field.
    """
    spec = measure(measure_key)
    values = values or {}
    allowed = set(spec["fields"]) | set(spec["optional_fields"])

    for key in FIELD_KEYS:
        if key not in allowed and _present(values, key):
            raise CatalogError(
                key, f"{FIELDS[key]['label']} isn't logged for this drill."
            )

    cleaned = {}
    for key in spec["fields"]:
        if not _present(values, key):
            raise CatalogError(key, f"{FIELDS[key]['label']} is required.")
        cleaned[key] = _clean_value(key, values[key])
    for key in spec["optional_fields"]:
        if _present(values, key):
            cleaned[key] = _clean_value(key, values[key])

    if "made_le_attempts" in spec["checks"] and cleaned["made"] > cleaned["attempts"]:
        raise CatalogError("made", "Made can't be more than attempts.")

    return cleaned


def validate_targets(measure_key, values, *, partial=False) -> dict:
    """
    A routine item's (or an exercise's default) targets → ``{field: value}``
    with only the measure's target fields. A required target must be there
    unless ``partial``. Raises CatalogError naming the field.
    """
    spec = measure(measure_key)
    values = values or {}
    targets = dict(spec["targets"])

    for key in TARGET_FIELDS:
        if key not in targets and _present(values, key):
            raise CatalogError(
                key, f"{FIELDS[key]['label']} isn't a target for this drill."
            )

    cleaned = {}
    for key, required in spec["targets"]:
        if _present(values, key):
            cleaned[key] = _clean_value(key, values[key])
        elif required and not partial:
            raise CatalogError(key, f"{FIELDS[key]['label']} is required.")
    return cleaned


def required_targets(measure_key):
    return tuple(key for key, required in measure(measure_key)["targets"] if required)


# ---------------------------------------------------------------------------
# personal bests
# ---------------------------------------------------------------------------

def _get(row, key):
    if isinstance(row, dict):
        return row.get(key)
    return getattr(row, key, None)


def pb_value(metric, set_row):
    """
    The value a set scores on ``metric`` (Decimal), or None when it does not
    score: a field missing, or 0 on a "max" metric (a best of nothing).
    ``set_row`` is a dict or a SessionSet.
    """
    if metric["field"] == VOLUME_FIELD:
        weight, reps = _get(set_row, "weight_kg"), _get(set_row, "reps")
        if weight is None or reps is None:
            return None
        value = (Decimal(str(weight)) * reps).quantize(Decimal("0.01"))
    else:
        raw = _get(set_row, metric["field"])
        if raw is None:
            return None
        value = Decimal(str(raw))

    if metric["best"] == MAX and value <= 0:
        return None
    return value


def bucket_of(metric, set_row) -> int:
    """
    The bucket a set's value is compared within: whole seconds (rounded half
    up), metres or attempts; 0 for a metric without one, or a rounds set with
    no time.
    """
    spec = metric.get("bucket")
    if not spec:
        return 0
    raw = _get(set_row, spec)
    if raw is None:
        return 0
    if spec == BUCKET_WHOLE_SECONDS:
        return int(Decimal(str(raw)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int(raw)


def metric_label(metric, bucket=0) -> str:
    if metric.get("bucket_label") and bucket:
        return metric["bucket_label"].format(bucket=bucket)
    return metric["label"]


def find_metric(measure_key, metric_key):
    for metric in MEASURES.get(measure_key, {}).get("pb_metrics", ()):
        if metric["key"] == metric_key:
            return metric
    return None


def number(value):
    """A Decimal → a JSON number (int when whole): 62.5, 12.43, 48."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    return value
