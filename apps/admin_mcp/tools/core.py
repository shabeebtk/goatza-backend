"""
The stage 1 tools: guide, list_models, describe_model, run_query, run_script,
list_runs, get_run.

Hidden block-list targets never appear: list_models leaves them out,
describe_model refuses them, and run_query / run_script are refused by the
guards the moment a statement touches one of their tables. list_runs and
get_run read the audit log under the same guards (read-only), so a rule that
hides it is honoured there too.
"""

import ast
import json
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from django.apps import apps as django_apps
from django.db import DatabaseError, connection
from django.db import models as dj_models

from apps.admin_mcp import conf
from apps.admin_mcp.engine import recorder
from apps.admin_mcp.engine.guards import guarded_reads, load_rules
from apps.admin_mcp.engine.jsonsafe import cut, to_jsonable
from apps.admin_mcp.engine.query import DEFAULT_LIMIT, MAX_LIMIT, QueryError, run_query
from apps.admin_mcp.engine.script import execute_script
from apps.admin_mcp.models import Run
from apps.admin_mcp.tools.base import REGISTRY, ToolError, ToolOutcome, tool

IST = ZoneInfo("Asia/Kolkata")
GUIDE_PATH = Path(__file__).resolve().parent.parent / "GUIDE.md"
OWN_APP = "admin_mcp"
MAX_CHOICES = 60


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_project_app(app_config) -> bool:
    return app_config.name.startswith("apps.")


def _ordered_app_configs():
    configs = [c for c in django_apps.get_app_configs() if c.label != OWN_APP]
    project = sorted((c for c in configs if _is_project_app(c)), key=lambda c: c.label)
    others = sorted((c for c in configs if not _is_project_app(c)), key=lambda c: c.label)
    return project + others


def _own_docstring(model):
    """The model's own docstring, or None when Django made one up
    ("Model(id, field, …)") because the class has none."""
    doc = (model.__doc__ or "").strip()
    if not doc or doc.startswith(f"{model.__name__}("):
        return None
    return doc


def _first_line(text):
    if not text:
        return None
    return text.strip().splitlines()[0].strip()


def _approx_counts() -> dict:
    """table (lower-cased) → approximate row count from pg_class.reltuples, in
    ONE query. None where Postgres has never analysed the table."""
    if connection.vendor != "postgresql":
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, c.reltuples::bigint
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              AND n.nspname = ANY (current_schemas(false))
            """
        )
        return {name.lower(): (count if count >= 0 else None) for name, count in cursor.fetchall()}


def _find_model(name, rules):
    """"app_label.Model" (any case), or a bare model name when exactly one
    model has it. Hidden models and the connector's own are not found."""
    text = (name or "").strip()
    if not text:
        raise ToolError('Name a model as "app_label.Model" (list_models shows them).')
    model = None
    if "." in text:
        try:
            model = django_apps.get_model(text)
        except (LookupError, ValueError):
            model = None
    else:
        matches = [m for m in django_apps.get_models() if m.__name__.lower() == text.lower()]
        matches = [m for m in matches if m._meta.app_label != OWN_APP and not rules.is_hidden_model(m)]
        if len(matches) > 1:
            labels = ", ".join(sorted(m._meta.label for m in matches))
            raise ToolError(f'"{text}" is ambiguous: {labels}. Use "app_label.Model".')
        model = matches[0] if matches else None
    if model is None or model._meta.app_label == OWN_APP:
        raise ToolError(f'No model "{text}". Use "app_label.Model" (list_models shows them).')
    if rules.is_hidden_model(model):
        raise ToolError(f"{model._meta.label} is hidden by the block list.")
    return model


def _default_of(field):
    if not field.has_default():
        return None
    default = field.default
    if callable(default):
        module = getattr(default, "__module__", "") or ""
        qualname = getattr(default, "__qualname__", None) or getattr(default, "__name__", repr(default))
        return f"<callable {module}.{qualname}>" if module else f"<callable {qualname}>"
    try:
        return to_jsonable(default)
    except ValueError:
        return repr(default)


def _field_info(field) -> dict:
    info = {"name": field.name, "type": type(field).__name__}
    column = getattr(field, "column", None)
    if column and column != field.name:
        info["column"] = column
    if getattr(field, "primary_key", False):
        info["primary_key"] = True
    info["null"] = bool(getattr(field, "null", False))
    info["blank"] = bool(getattr(field, "blank", False))
    if getattr(field, "unique", False) and not getattr(field, "primary_key", False):
        info["unique"] = True
    if getattr(field, "db_index", False):
        info["db_index"] = True
    if field.has_default():
        info["default"] = _default_of(field)
    if getattr(field, "max_length", None):
        info["max_length"] = field.max_length
    if getattr(field, "choices", None):
        flat = list(field.flatchoices)
        info["choices"] = [[to_jsonable(value), str(label)] for value, label in flat[:MAX_CHOICES]]
        if len(flat) > MAX_CHOICES:
            info["choices_cut"] = len(flat) - MAX_CHOICES
    if getattr(field, "auto_now", False):
        info["auto_now"] = True
    if getattr(field, "auto_now_add", False):
        info["auto_now_add"] = True
    if not getattr(field, "editable", True):
        info["editable"] = False
    if field.is_relation and field.related_model is not None:
        info["to"] = field.related_model._meta.label
        remote = field.remote_field
        if getattr(remote, "related_name", None):
            info["related_name"] = remote.related_name
        on_delete = getattr(remote, "on_delete", None)
        if on_delete is not None:
            info["on_delete"] = getattr(on_delete, "__name__", str(on_delete))
        if field.many_to_many:
            through = getattr(remote, "through", None)
            if through is not None and not through._meta.auto_created:
                info["through"] = through._meta.label
    help_text = str(getattr(field, "help_text", "") or "")
    if help_text:
        info["help_text"] = help_text
    return info


def _reverse_relations(model, rules) -> list:
    out = []
    for rel in model._meta.get_fields(include_hidden=False):
        if not (rel.auto_created and not rel.concrete and rel.is_relation):
            continue
        related = rel.related_model
        if related is None or related._meta.app_label == OWN_APP or rules.is_hidden_model(related):
            continue
        kind = "one_to_one" if rel.one_to_one else "many_to_many" if rel.many_to_many else "one_to_many"
        entry = {
            "accessor": rel.get_accessor_name(),
            "from": related._meta.label,
            "via_field": rel.field.name,
            "kind": kind,
        }
        on_delete = getattr(rel, "on_delete", None)
        if on_delete is not None:
            entry["on_delete"] = getattr(on_delete, "__name__", str(on_delete))
        out.append(entry)
    return out


def _constraints(model) -> list:
    out = []
    for constraint in model._meta.constraints:
        entry = {"name": constraint.name, "type": type(constraint).__name__}
        fields = getattr(constraint, "fields", None)
        if fields:
            entry["fields"] = list(fields)
        expressions = getattr(constraint, "expressions", None)
        if expressions:
            entry["expressions"] = [str(e) for e in expressions]
        condition = getattr(constraint, "condition", None)
        if condition is not None:
            entry["condition"] = str(condition)
        check = getattr(constraint, "check", None)
        if check is not None and not callable(check):
            entry["check"] = str(check)
        out.append(entry)
    for group in model._meta.unique_together or ():
        out.append({"name": None, "type": "unique_together", "fields": list(group)})
    return out


def _indexes(model) -> list:
    out = []
    for index in model._meta.indexes:
        entry = {"name": index.name, "type": type(index).__name__}
        if index.fields:
            entry["fields"] = list(index.fields)
        if index.expressions:
            entry["expressions"] = [str(e) for e in index.expressions]
        if index.condition is not None:
            entry["condition"] = str(index.condition)
        if getattr(index, "include", None):
            entry["include"] = list(index.include)
        out.append(entry)
    return out


def _public_names(path: Path) -> dict:
    """Public top-level functions and classes (with their public methods) of
    one service module, read with ast — nothing is imported."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}
    functions, classes = [], {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            functions.append(node.name)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            classes[node.name] = [
                item.name for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not item.name.startswith("_")
            ]
    out = {}
    doc = _first_line(ast.get_docstring(tree))
    if doc:
        out["about"] = doc
    if functions:
        out["functions"] = functions
    if classes:
        out["classes"] = classes
    return out


def _service_modules(app_config) -> list:
    if not _is_project_app(app_config):
        return []
    root = Path(app_config.path) / "services"
    if not root.is_dir():
        return []
    modules = []
    for path in sorted(root.rglob("*.py")):
        if "tests" in path.parts or path.name == "__init__.py":
            continue
        names = _public_names(path)
        if not names.get("functions") and not names.get("classes"):
            continue
        dotted = ".".join(path.relative_to(Path(app_config.path)).with_suffix("").parts)
        modules.append({"module": f"{app_config.name}.{dotted}", **names})
    return modules


# ---------------------------------------------------------------------------
# guide
# ---------------------------------------------------------------------------


def _guide_footer(user, rules) -> str:
    now = datetime.now(IST)
    lines = ["", "---", "", "## Right now", ""]
    lines.append(f"- Environment: **{conf.env_upper()}**")
    lines.append(f"- Today: {now:%A %d %B %Y}, {now:%H:%M} IST")
    if user is not None:
        who = user.username or user.email or str(user.pk)
        lines.append(f"- Signed in as: {who}")
    lines.append("")
    lines.append("### Block list")
    staff_rules = [r for r in rules.listing if not r["builtin"]]
    builtin = [r for r in rules.listing if r["builtin"]]
    if staff_rules:
        for rule in staff_rules:
            note = f" — {rule['note']}" if rule["note"] else ""
            lines.append(f"- `{rule['target']}`: {rule['mode']}{note}")
    else:
        lines.append("- No staff rules (Django admin → Admin connector → Block rules).")
    lines.append(
        "- Always: " + ", ".join(f"`{r['target']}` {r['mode']}" for r in builtin)
    )
    lines.append("")
    lines.append("### Tools")
    for spec in REGISTRY.values():
        kind = "read" if spec.read_only else "write, previews by default"
        lines.append(f"- `{spec.name}` — {spec.title} ({kind})")
    return "\n".join(lines)


@tool(
    name="guide",
    title="Read the guide",
    description=(
        "How this Goatza admin connector works: the data model, the rules for "
        "writes, the script helpers, and what's blocked. Call it once at the "
        "start of a chat, before any other tool."
    ),
    schema={"type": "object", "properties": {}, "additionalProperties": False},
    read_only=True,
)
def guide(call):
    try:
        text = GUIDE_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        text = "# Goatza admin connector\n\n(The guide file is missing on this server.)"
    return ToolOutcome(text=text + "\n" + _guide_footer(call.user, load_rules()))


# ---------------------------------------------------------------------------
# list_models / describe_model
# ---------------------------------------------------------------------------


@tool(
    name="list_models",
    title="List models",
    description=(
        "Every installed app and its models: label, verbose name, table, an "
        "APPROXIMATE row count (Postgres statistics; null = never analysed) "
        "and the docstring's first line. Goatza's own apps come first. Pass "
        "`app` (an app label such as \"recruitments\") for one app."
    ),
    schema={
        "type": "object",
        "properties": {
            "app": {"type": "string", "description": 'An app label, e.g. "squads". Omit for all.'},
        },
        "additionalProperties": False,
    },
    read_only=True,
)
def list_models(call):
    rules = load_rules()
    wanted = (call.args.get("app") or "").strip().lower() or None
    counts = _approx_counts()
    apps_out = []
    for app_config in _ordered_app_configs():
        if wanted and app_config.label.lower() != wanted:
            continue
        models_out = []
        for model in app_config.get_models():
            if rules.is_hidden_model(model):
                continue
            table = model._meta.db_table
            models_out.append({
                "model": model._meta.label,
                "verbose_name": str(model._meta.verbose_name),
                "table": table,
                "rows_approx": counts.get(table.lower()),
                "doc": _first_line(_own_docstring(model)),
            })
        if models_out:
            apps_out.append({
                "app": app_config.label,
                "project": _is_project_app(app_config),
                "models": models_out,
            })
    if wanted and not apps_out:
        raise ToolError(f'No app "{wanted}" with visible models. Call list_models without `app` to see them all.')
    return ToolOutcome(payload={"apps": apps_out})


@tool(
    name="describe_model",
    title="Describe a model",
    description=(
        "One model in full: fields (type, null/blank, default, max_length, "
        "choices, relation targets, related_name, on_delete), reverse "
        "relations, constraints, indexes, its docstring, and the service "
        "modules of its app with their public functions — call those from "
        "run_script instead of saving rows by hand."
    ),
    schema={
        "type": "object",
        "properties": {
            "model": {"type": "string", "description": '"app_label.Model", e.g. "recruitments.Recruitment".'},
        },
        "required": ["model"],
        "additionalProperties": False,
    },
    read_only=True,
)
def describe_model(call):
    rules = load_rules()
    model = _find_model(call.args.get("model"), rules)
    opts = model._meta
    fields = [
        _field_info(f) for f in opts.get_fields(include_hidden=False)
        if f.concrete or (f.many_to_many and not f.auto_created)
    ]
    app_config = django_apps.get_app_config(opts.app_label)
    payload = {
        "model": opts.label,
        "verbose_name": str(opts.verbose_name),
        "table": opts.db_table,
        "doc": _own_docstring(model),
        "ordering": list(opts.ordering or []),
        "fields": fields,
        "reverse_relations": _reverse_relations(model, rules),
        "constraints": _constraints(model),
        "indexes": _indexes(model),
        "services": _service_modules(app_config),
    }
    managers = [m.name for m in opts.managers]
    if managers and managers != ["objects"]:
        payload["managers"] = managers
        payload["default_manager"] = opts.default_manager.name
    return ToolOutcome(payload=payload)


# ---------------------------------------------------------------------------
# run_query
# ---------------------------------------------------------------------------


def _format_rows(result) -> str:
    head = json.dumps(
        {k: result[k] for k in ("columns", "row_count", "truncated")}, ensure_ascii=False
    )[:-1]
    if not result["rows"]:
        return head + ', "rows": []}'
    rows = ",\n".join(" " + json.dumps(row, ensure_ascii=False) for row in result["rows"])
    return head + ', "rows": [\n' + rows + "\n]}"


@tool(
    name="run_query",
    title="Run a read-only SQL query",
    description=(
        "ONE read-only PostgreSQL SELECT (or WITH … SELECT). Runs in a "
        "read-only transaction with a statement timeout; writes, schema "
        "changes and hidden tables are refused. Parameters: %(name)s with an "
        "object, or %s with a list (then write a literal % as %%). `limit` "
        f"defaults to {DEFAULT_LIMIT}, at most {MAX_LIMIT}; `truncated` says "
        "there was more. Use describe_model for table and column names."
    ),
    schema={
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "One SELECT / WITH statement."},
            "params": {
                "description": "Values for %(name)s (an object) or %s (a list).",
                "anyOf": [{"type": "object"}, {"type": "array"}],
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT},
        },
        "required": ["sql"],
        "additionalProperties": False,
    },
    read_only=True,
)
def run_query_tool(call):
    try:
        result = run_query(
            call.args.get("sql"), call.args.get("params"), call.args.get("limit", DEFAULT_LIMIT)
        )
    except QueryError as e:
        raise ToolError(str(e)) from None
    except DatabaseError as e:
        message = str(e).strip()
        if "statement timeout" in message:
            return ToolOutcome(
                text=f"The query ran past {conf.statement_timeout()} seconds and was cancelled.",
                status="timeout",
            )
        raise ToolError(f"{type(e).__name__}: {cut(message, 2000)}") from None
    return ToolOutcome(text=_format_rows(result))


# ---------------------------------------------------------------------------
# run_script
# ---------------------------------------------------------------------------


@tool(
    name="run_script",
    title="Run a Python script",
    description=(
        "Preview first. Show the person what changed. Call again with "
        "commit=true only after they agree.\n\n"
        "Runs Python with Django loaded inside ONE transaction. commit=false "
        "(the default) runs it fully and rolls everything back: nothing is "
        "saved and nothing is sent (emails, pushes, jobs, storage, payments "
        "are recorded in `effects` instead). commit=true runs it for real. "
        "Helpers: M(\"app.Model\"), Q/F/Count/Sum/Avg/Max/Min/Exists/OuterRef/"
        "Subquery, timezone, datetime, timedelta, Decimal, json, `data` (the "
        "`data` argument: JSON → its value, CSV → list of dicts), print(), "
        "`result = …` (returned), actor_for_user(...), actor_for_org(...), "
        "is_preview. Prefer the app's services (describe_model lists them) to "
        "raw saves. Never call transaction.commit/rollback."
    ),
    schema={
        "type": "object",
        "properties": {
            "code": {"type": "string", "minLength": 1, "maxLength": 100_000, "description": "The Python to run."},
            "data": {"description": "Optional input: any JSON value, or CSV text with a header row."},
            "commit": {"type": "boolean", "default": False, "description": "false = preview (default); true = save."},
            "note": {"type": "string", "maxLength": 500, "description": "One line on what this run is for (kept in the audit log)."},
        },
        "required": ["code"],
        "additionalProperties": False,
    },
    read_only=False,
    dedicated_thread=True,
)
def run_script(call):
    recorder.install()
    commit = bool(call.args.get("commit", False))
    payload = execute_script(
        call.args["code"], data=call.args.get("data"), commit=commit, user=call.user
    )
    return ToolOutcome(
        payload=payload,
        status=payload["status"],
        mode="commit" if commit else "preview",
        effects=payload.get("effects") or {},
        code=call.args["code"],
    )


# ---------------------------------------------------------------------------
# list_runs / get_run
# ---------------------------------------------------------------------------


def _who(user):
    if user is None:
        return None
    return user.username or user.email or str(user.pk)


@tool(
    name="list_runs",
    title="List recent runs",
    description=(
        "The audit log, newest first: every tool call by anyone, with its "
        "mode (read / preview / commit) and status. Filter by `tool` or "
        "`status`. get_run shows one in full."
    ),
    schema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "tool": {"type": "string"},
            "status": {"type": "string", "enum": [s for s, _ in Run.Status.choices]},
        },
        "additionalProperties": False,
    },
    read_only=True,
)
def list_runs(call):
    qs = Run.objects.select_related("user").order_by("-created_at")
    if call.args.get("tool"):
        qs = qs.filter(tool=call.args["tool"])
    if call.args.get("status"):
        qs = qs.filter(status=call.args["status"])
    with guarded_reads():
        found = list(qs[: int(call.args.get("limit", 20))])
    runs = []
    for run in found:
        runs.append({
            "id": str(run.pk),
            "created_at": to_jsonable(run.created_at),
            "tool": run.tool,
            "mode": run.mode,
            "status": run.status,
            "user": _who(run.user),
            "client": run.client_name or None,
            "env": run.env_label,
            "duration_ms": run.duration_ms,
            "note": (run.args or {}).get("note") or None,
        })
    return ToolOutcome(payload={"runs": runs})


@tool(
    name="get_run",
    title="Show one run",
    description="One audit-log row in full: arguments, script, output and effects.",
    schema={
        "type": "object",
        "properties": {"id": {"type": "string", "description": "The run id from list_runs."}},
        "required": ["id"],
        "additionalProperties": False,
    },
    read_only=True,
)
def get_run(call):
    try:
        run_id = uuid.UUID(str(call.args["id"]).strip())
    except ValueError:
        raise ToolError("No run with that id.") from None
    with guarded_reads():
        run = Run.objects.select_related("user").filter(pk=run_id).first()
    if run is None:
        raise ToolError("No run with that id.")
    return ToolOutcome(payload={
        "id": str(run.pk),
        "created_at": to_jsonable(run.created_at),
        "tool": run.tool,
        "mode": run.mode,
        "status": run.status,
        "user": _who(run.user),
        "client": run.client_name or None,
        "env": run.env_label,
        "duration_ms": run.duration_ms,
        "args": run.args,
        "code": run.code or None,
        "effects": run.effects,
        "output": run.output,
    })
