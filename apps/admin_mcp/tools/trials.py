"""
post_trials: put open trials on Goatza as one of Goatza's own organizations
(ADMIN_MCP_TRIALS_ORGS), from a poster, a message or a list.

Every trial goes through the app's own create path —
RecruitmentCreateSerializer, then RecruitmentService.create_recruitment, as
the org's owner member — inside ONE engine run (run_in_engine): preview runs
it all and rolls it back; commit saves every valid trial. Each trial has its
own savepoint, so an invalid one is skipped and reported and never blocks the
others; the media it had copied is deleted with it.

A location needs coordinates, and a poster never prints them: the schema
points the AI at find_place → place_location, and a trial refused for a
place without coordinates comes back with a `hint` saying so.
"""

import re
from datetime import time as dt_time
from types import SimpleNamespace

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Min, Q
from rest_framework import serializers as drf_serializers

from apps.admin_mcp.engine import media as media_module
from apps.admin_mcp.engine import recorder
from apps.admin_mcp.engine.actors import ActorError, actor_for_org
from apps.admin_mcp.engine.guards import hides_model, load_rules
from apps.admin_mcp.engine.script import describe_callback, run_in_engine
from apps.admin_mcp.tools.base import ToolError, ToolOutcome, tool
from apps.admin_mcp.tools.schema import serializer_schema

MAX_TRIALS = 20
MAX_MEDIA = 10

PREVIEW_URL_NOTE = (
    "A preview's links point at rows that were rolled back: the real links "
    "come back from commit=true."
)

LOCATION_HELP = (
    "Needs latitude and longitude: get it with find_place → place_location "
    "and pass its `location` as is. Never invent coordinates."
)
LOCATION_HINT = "Look the venue up with find_place → place_location."
# What LocationService.validate says about a place with no usable
# coordinates: missing, or out of range (made up).
COORDINATE_ERRORS = ("Latitude and Longitude are required", "Invalid latitude/longitude values")
_LOCATION_KEY = re.compile(r"(?:^|\.)location(?:$|[.\[])")

# What the duplicate check reads. With any of them hidden it is skipped.
DUPLICATE_CHECK_MODELS = ("recruitments.Recruitment", "recruitments.TrialSession", "organization.Organization")


# ---------------------------------------------------------------------------
# The schema
# ---------------------------------------------------------------------------


def trial_input_schema() -> dict:
    from apps.recruitments.serializers.recruitment_serializers import RecruitmentCreateSerializer

    schema = serializer_schema(RecruitmentCreateSerializer)
    props = schema["properties"]
    props["status"]["description"] = "active (published, the default) or draft."
    props["apply_method"].pop("default", None)
    props["apply_method"]["description"] = (
        "Left out: external when external_apply_url is given, else contact. "
        "goatza (apply in the app) only when the person asks for it."
    )
    props["external_apply_url"]["description"] = "The apply / Google Form link (apply_method external)."
    props["contacts"]["description"] = (
        "Phone numbers (a WhatsApp number is a phone contact) and emails. "
        "apply_method contact needs at least one."
    )
    props["sessions"]["description"] = (
        "The trial dates, each with date (YYYY-MM-DD), optional start_time / "
        "end_time (HH:MM), venue_name and location (from place_location). An "
        "open trial needs at least one."
    )
    props["location"]["description"] = "The trial's venue. " + LOCATION_HELP
    props["sessions"]["items"]["properties"]["location"]["description"] = (
        "This date's venue (left out: the trial's). " + LOCATION_HELP
    )
    props["age_categories"]["description"] = (
        "e.g. {title: \"U15\", min_birth_year: 2011, max_birth_year: 2012}."
    )
    props["media"] = {
        "type": "array",
        "maxItems": MAX_MEDIA,
        "description": (
            "Up to 10 photos and 1 video, in order (the first is the cover): "
            "{inbox_id} (full id or short_id) or {image_url: \"https://…\"}. "
            "Videos only through the inbox."
        ),
        "items": {
            "type": "object",
            "properties": {
                "inbox_id": {"type": "string"},
                "image_url": {"type": "string"},
            },
            "additionalProperties": False,
        },
    }
    props["source"] = {
        "type": "object",
        "description": "Where the trial was found; added as the description's last line.",
        "properties": {"name": {"type": "string", "minLength": 1}, "url": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    }
    return schema


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------


def _allowed_orgs():
    return list(getattr(settings, "ADMIN_MCP_TRIALS_ORGS", []) or [])


def resolve_org(handle):
    allowed = _allowed_orgs()
    if not allowed:
        raise ToolError("Trials can only be posted as: (none set — ADMIN_MCP_TRIALS_ORGS is empty).")
    wanted = str(handle or allowed[0]).strip().lower().lstrip("@")
    if wanted not in allowed:
        raise ToolError("Trials can only be posted as: " + ", ".join("@" + h for h in allowed) + ".")
    return wanted


def trial_url(recruitment_id) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/r/{recruitment_id}"


def flatten_errors(detail, prefix="") -> dict:
    """DRF's nested errors → {"field.sub[0].x": [messages]}."""
    out = {}

    def walk(value, path):
        if isinstance(value, dict):
            for key, inner in value.items():
                name = "non_field_errors" if key == "non_field_errors" and not path else key
                walk(inner, f"{path}.{name}" if path else str(name))
        elif isinstance(value, list):
            if value and all(not isinstance(v, (dict, list)) for v in value):
                out.setdefault(path or "non_field_errors", []).extend(str(v) for v in value)
            else:
                for index, inner in enumerate(value):
                    if inner:
                        walk(inner, f"{path}[{index}]")
        else:
            out.setdefault(path or "non_field_errors", []).append(str(value))

    walk(detail, prefix)
    return out


def apply_defaults(raw: dict) -> dict:
    """The serializer's input: the trial minus media/source, with the
    tool's defaults filled in ONLY where a field is missing."""
    data = {k: v for k, v in raw.items() if k not in ("media", "source")}
    if "apply_method" not in data:
        data["apply_method"] = "external" if data.get("external_apply_url") else "contact"
    source = raw.get("source")
    if isinstance(source, dict) and str(source.get("name") or "").strip():
        line = f"Source: {source['name'].strip()}"
        if str(source.get("url") or "").strip():
            line += f" · {source['url'].strip()}"
        description = str(data.get("description") or "").rstrip()
        data["description"] = f"{description}\n\n{line}" if description else line
    return data


_SPACES = re.compile(r"\s+")


def _normal_title(title) -> str:
    return _SPACES.sub(" ", re.sub(r"[^\w\s]", " ", str(title or "").lower())).strip()


def _first_live_session(sessions):
    live = [s for s in sessions or [] if not s.get("is_cancelled")]
    if not live:
        return None
    return min(live, key=lambda s: (s["date"], s.get("start_time") or dt_time.min))


def _city_of(validated):
    location = validated.get("location") or {}
    if location.get("city"):
        return location["city"]
    first = _first_live_session(validated.get("sessions"))
    if first:
        return (first.get("location") or {}).get("city") or ""
    return ""


def duplicate_warnings(validated, source_url, *, exclude_id=None) -> list:
    """Live, non-deleted trials from ANY org that look like this one."""
    from apps.recruitments.models import Recruitment

    live = Recruitment.objects.filter(
        status=Recruitment.Status.ACTIVE, is_deleted=False, deleted_at__isnull=True,
    )
    if exclude_id is not None:
        live = live.exclude(pk=exclude_id)
    warnings = []
    seen = set()

    title = _normal_title(validated.get("title"))
    first = _first_live_session(validated.get("sessions"))
    city = _city_of(validated).strip().lower()
    if title and first and city:
        candidates = (
            live.annotate(first_date=Min("sessions__date", filter=Q(sessions__is_cancelled=False)))
            .filter(first_date=first["date"])
            .select_related("organization")
            .only("id", "title", "city", "organization__username")[:50]
        )
        for other in candidates:
            if _normal_title(other.title) != title:
                continue
            other_cities = {(other.city or "").strip().lower()} | {
                (c or "").strip().lower()
                for c in other.sessions.filter(is_cancelled=False).values_list("city", flat=True)
            }
            if city in other_cities and other.pk not in seen:
                seen.add(other.pk)
                warnings.append(
                    f"Possible duplicate: \"{other.title}\" by @{other.organization.username}, same "
                    f"title, first date and city — {trial_url(other.pk)}"
                )
    if source_url:
        for other in live.filter(description__icontains=source_url).select_related("organization")[:5]:
            if other.pk not in seen:
                seen.add(other.pk)
                warnings.append(
                    f"Possible duplicate: \"{other.title}\" by @{other.organization.username} has the "
                    f"same source link — {trial_url(other.pk)}"
                )
    return warnings


def duplicate_check(validated, source_url, rules) -> list:
    """duplicate_warnings, unless a block rule hides a table it reads: then
    it is skipped (never run and refused) and the trial says so."""
    from django.apps import apps as django_apps

    hidden = [label for label in DUPLICATE_CHECK_MODELS if hides_model(rules, django_apps.get_model(label))]
    if hidden:
        return [f"Duplicate check skipped: a block rule hides {', '.join(hidden)}."]
    return duplicate_warnings(validated, source_url)


def location_hint(errors) -> str | None:
    """LOCATION_HINT when a location error says the place has no usable
    coordinates — under "location", "sessions[0].location" or any key below
    them."""
    for key, messages in (errors or {}).items():
        if not _LOCATION_KEY.search(key):
            continue
        if any(phrase in str(message) for message in messages for phrase in COORDINATE_ERRORS):
            return LOCATION_HINT
    return None


def _time(value):
    return value.strftime("%H:%M") if value else None


def _local(dt, zone_name):
    if dt is None:
        return None
    from zoneinfo import ZoneInfo

    try:
        return dt.astimezone(ZoneInfo(zone_name)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return dt.isoformat()


def describe_trial(recruitment, org_handle) -> dict:
    zone_name = recruitment.timezone or "Asia/Kolkata"
    sessions = [
        {
            "date": s.date.isoformat(),
            "start_time": _time(s.start_time),
            "end_time": _time(s.end_time),
            "venue": s.venue_name or None,
            "city": s.city or None,
            "cancelled": s.is_cancelled or None,
        }
        for s in recruitment.sessions.order_by("date", "start_time", "display_order")
    ]
    categories = [
        {
            "title": c.title,
            "birth_years": [c.min_birth_year, c.max_birth_year],
            "gender": c.gender or None,
        }
        for c in recruitment.age_categories.order_by("display_order", "title")
    ]
    contacts = [
        {"name": c.name or None, "type": c.contact_type, "value": c.value}
        for c in recruitment.contacts.all()
    ]
    if recruitment.is_paid and recruitment.fee_amount is not None:
        fee = f"{recruitment.fee_currency or 'INR'} {recruitment.fee_amount}"
    else:
        fee = "Free"
    apply = {"method": recruitment.apply_method}
    if recruitment.external_apply_url:
        apply["url"] = recruitment.external_apply_url
    return {
        "title": recruitment.title,
        "org": "@" + org_handle,
        "status": recruitment.status,
        "visibility": recruitment.visibility,
        "dates": {
            "timezone": zone_name,
            "application_deadline": _local(recruitment.application_deadline, zone_name),
            "first_date": _local(recruitment.event_date, zone_name),
            "last_date": _local(recruitment.trial_end_date, zone_name),
        },
        "sessions": sessions,
        "age_categories": categories,
        "fee": fee,
        "apply": apply,
        "contacts": contacts,
        "media_count": recruitment.media.count(),
        "url": trial_url(recruitment.pk),
    }


# ---------------------------------------------------------------------------
# One trial
# ---------------------------------------------------------------------------


def _with_hint(report) -> dict:
    hint = location_hint(report["errors"])
    if hint:
        report["hint"] = hint
    return report


def post_one(ctx, index, raw, *, actor, org_handle, request, rules):
    """Validate and create one trial inside its own savepoint. Returns the
    per-trial report; never raises for the trial's own problems."""
    from apps.billing.errors import PlanError
    from apps.recruitments.serializers.recruitment_serializers import RecruitmentCreateSerializer
    from apps.recruitments.services.recruitment_service import RecruitmentService

    report = {"index": index, "ok": False, "errors": {}, "warnings": [], "preview": None, "url": None}
    data = apply_defaults(raw)
    source_url = str((raw.get("source") or {}).get("url") or "").strip()

    serializer = RecruitmentCreateSerializer(data=data, context={"request": request})
    if not serializer.is_valid():
        report["errors"] = flatten_errors(serializer.errors)
        return _with_hint(report)

    report["warnings"] = duplicate_check(dict(serializer.validated_data), source_url, rules)

    cleanups_before = len(ctx.rollback_callbacks)
    hooks_before = len(connection.run_on_commit)
    try:
        with transaction.atomic():
            media_items = raw.get("media") or []
            payload, used = media_module.prepare_recruitment_media(media_items, actor=actor)
            if payload:
                data = {**data, "media": payload}
                serializer = RecruitmentCreateSerializer(data=data, context={"request": request})
                serializer.is_valid(raise_exception=True)
            recruitment = RecruitmentService.create_recruitment(
                actor=actor, validated_data=dict(serializer.validated_data)
            )
            media_module.finish_recruitment_media(used, recruitment)
            report["preview"] = describe_trial(recruitment, org_handle)
            side_effects = [describe_callback(func) for _, func, _ in connection.run_on_commit[hooks_before:]]
    except (media_module.MediaError, ActorError) as e:
        report["errors"] = {"media": [str(e)]}
    except drf_serializers.ValidationError as e:
        report["errors"] = flatten_errors(e.detail)
    except PlanError as e:
        report["errors"] = {"non_field_errors": [e.message]}
    else:
        report["ok"] = True
        report["url"] = report["preview"]["url"]
        if side_effects:
            report["preview"]["on_commit"] = side_effects
        if not ctx.preview:
            report["id"] = str(recruitment.pk)
        return report

    # This trial failed: its savepoint is gone; delete what it copied now,
    # and don't leave the cleanups for the run (which may still commit).
    mine = ctx.rollback_callbacks[cleanups_before:]
    del ctx.rollback_callbacks[cleanups_before:]
    for cleanup in mine:
        try:
            cleanup()
        except Exception:  # noqa: BLE001 — logged by the storage layer; the report stands
            pass
    return _with_hint(report)


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def _schema():
    return {
        "type": "object",
        "properties": {
            "trials": {
                "type": "array", "minItems": 1, "maxItems": MAX_TRIALS,
                "items": trial_input_schema(),
            },
            "org": {
                "type": ["string", "null"],
                "description": "The handle to post as, one of ADMIN_MCP_TRIALS_ORGS (default: the first).",
            },
            "commit": {"type": "boolean", "default": False, "description": "false = preview (default); true = save."},
        },
        "required": ["trials"],
        "additionalProperties": False,
    }


@tool(
    name="post_trials",
    title="Post open trials",
    description=(
        "Preview first. Show the person what changed. Call again with "
        "commit=true only after they agree.\n\n"
        "Posts trials as one of Goatza's own organizations (`org`, default the "
        "first allowed), through the app's own create form and service: each "
        "trial takes exactly the fields of the trial form (sport_id, "
        "recruitment_type \"open_trial\", sessions, age_categories, positions, "
        "contacts, fee, apply method…), plus media [{inbox_id} | {image_url}] "
        "and source {name, url}. Defaults, only when a field is missing: "
        "status active (published), the app's visibility, apply_method "
        "external with a link else contact. Each trial reports ok, errors per "
        "field, duplicate warnings, a preview and its link; an invalid trial "
        "is skipped and never blocks the others. Look up sport and position "
        "ids with run_query first, and every venue with find_place → "
        "place_location (a location needs real coordinates)."
    ),
    schema=_schema(),
    read_only=False,
    dedicated_thread=True,
)
def post_trials(call):
    recorder.install()
    commit = bool(call.args.get("commit", False))
    handle = resolve_org(call.args.get("org"))
    trials = call.args.get("trials") or []
    try:
        actor = actor_for_org(handle)
    except ActorError as e:
        raise ToolError(str(e)) from None
    request = SimpleNamespace(
        actor=actor, user=actor.organization_member.user if actor.organization_member else None
    )
    # One read of the block list for the run's guards and the duplicate check.
    rules = load_rules()

    def body(ctx):
        return [
            post_one(ctx, index, raw, actor=actor, org_handle=handle, request=request, rules=rules)
            for index, raw in enumerate(trials)
        ]

    run = run_in_engine(body, commit=commit, user=call.user, rules=rules)
    results = run.get("result") or []
    payload = {
        "mode": run["mode"],
        "status": run["status"],
        "org": "@" + handle,
        "saved" if commit else "would_save": sum(1 for r in results if r.get("ok")),
        "skipped": sum(1 for r in results if not r.get("ok")),
        "trials": results,
        "effects": run.get("effects") or {},
        "note": run.get("note"),
    }
    if not commit:
        payload["links_note"] = PREVIEW_URL_NOTE
    if run.get("error"):
        payload["error"] = run["error"]
    return ToolOutcome(
        payload=payload,
        status=run["status"],
        mode="commit" if commit else "preview",
        effects=run.get("effects") or {},
    )
