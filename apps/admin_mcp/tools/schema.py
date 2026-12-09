"""
A tool's JSON schema built FROM a DRF serializer, so the tool and the app's
own form can never disagree on the fields: post_trials takes exactly what
RecruitmentCreateSerializer takes.

The schema carries the SHAPE — types, choices, what is required, nesting —
and leaves the serializer's other rules (lengths, ranges, cross-field
checks) to the serializer itself. Those are then reported per item ("per
field"), so one bad trial in a batch never blocks the rest at the argument
check.
"""

from decimal import Decimal

from rest_framework import fields as drf
from rest_framework import serializers


def _jsonable_default(field):
    default = getattr(field, "default", drf.empty)
    if default is drf.empty or callable(default):
        return drf.empty
    if isinstance(default, Decimal):
        return str(default)
    if isinstance(default, (str, int, float, bool)) or default is None:
        return default
    return drf.empty


def field_schema(field) -> dict:
    if isinstance(field, serializers.ListSerializer):
        schema = {"type": "array", "items": serializer_schema(field.child)}
    elif isinstance(field, serializers.BaseSerializer):
        schema = serializer_schema(field)
    elif isinstance(field, drf.ListField):
        schema = {"type": "array", "items": field_schema(field.child)}
    elif isinstance(field, drf.ChoiceField):
        schema = {"type": "string", "enum": [str(key) for key in field.choices.keys()]}
    elif isinstance(field, drf.BooleanField):
        schema = {"type": "boolean"}
    elif isinstance(field, drf.IntegerField):
        schema = {"type": "integer"}
    elif isinstance(field, drf.FloatField):
        schema = {"type": "number"}
    elif isinstance(field, drf.DecimalField):
        schema = {"type": ["string", "number"], "description": "A decimal amount, e.g. \"500\" or \"499.50\"."}
    elif isinstance(field, drf.UUIDField):
        schema = {"type": "string", "format": "uuid"}
    elif isinstance(field, drf.DateTimeField):
        schema = {
            "type": "string", "format": "date-time",
            "description": "ISO 8601 with an offset, e.g. 2026-12-20T18:00:00+05:30.",
        }
    elif isinstance(field, drf.DateField):
        schema = {"type": "string", "format": "date", "description": "YYYY-MM-DD."}
    elif isinstance(field, drf.TimeField):
        schema = {"type": "string", "description": "HH:MM (24-hour), local to the trial."}
    elif isinstance(field, drf.URLField):
        schema = {"type": "string", "format": "uri"}
    elif isinstance(field, drf.EmailField):
        schema = {"type": "string", "format": "email"}
    elif isinstance(field, drf.CharField):
        schema = {"type": "string"}
    else:
        schema = {}

    if getattr(field, "allow_null", False) and "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        schema["type"] = [*kinds, "null"]
        if "enum" in schema:
            schema["enum"] = [*schema["enum"], None]
    default = _jsonable_default(field)
    if default is not drf.empty:
        schema["default"] = default
    help_text = getattr(field, "help_text", None)
    if help_text:
        schema["description"] = str(help_text)
    return schema


def serializer_schema(serializer) -> dict:
    """An object schema for a serializer instance (or class)."""
    if isinstance(serializer, type):
        serializer = serializer()
    properties, required = {}, []
    for name, field in serializer.fields.items():
        if field.read_only:
            continue
        properties[name] = field_schema(field)
        if field.required:
            required.append(name)
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema
