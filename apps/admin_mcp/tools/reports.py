"""
Reports: saved read-only queries (SavedReport), the daily summary, and CSV
export links.

Every read here honours the block list: a report's SQL runs through
run_query (its own guard), the SavedReport rows are read under the guards
(guarded_reads), and the daily summary computes each metric under them,
leaving out the ones whose tables are hidden.
"""

import re
from datetime import date as dt_date
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import DatabaseError
from django.db.models import Count, Q, Sum
from django.utils import timezone
from uuid6 import uuid7

from apps.admin_mcp import conf
from apps.admin_mcp.engine import recorder
from apps.admin_mcp.engine.guards import Blocked, Guard, guarded, guarded_reads, load_rules
from apps.admin_mcp.engine.jsonsafe import cut, to_jsonable
from apps.admin_mcp.engine.query import QueryError, normalize_sql, run_query
from apps.admin_mcp.engine.script import run_in_engine
from apps.admin_mcp.models import SavedReport
from apps.admin_mcp.tools.base import ToolError, ToolOutcome, tool

IST = ZoneInfo("Asia/Kolkata")
PARAM = re.compile(r"%\(([A-Za-z_][A-Za-z0-9_]*)\)s")
SLUG = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
PREVIEW_ROWS = 10
EXPORT_MAX_ROWS = 50_000
EXPORT_VALID_MINUTES = 60


def param_names(sql) -> list:
    return list(dict.fromkeys(PARAM.findall(sql or "")))


def _query_error(e):
    if isinstance(e, QueryError):
        return ToolError(str(e))
    message = str(e).strip()
    if "statement timeout" in message:
        return ToolError(f"The query ran past {conf.statement_timeout()} seconds and was cancelled.")
    return ToolError(f"{type(e).__name__}: {cut(message, 2000)}")


def _run(sql, params, limit):
    try:
        return run_query(sql, params or None, limit)
    except (QueryError, DatabaseError) as e:
        raise _query_error(e) from None


def _report(name) -> SavedReport:
    # Under the guards, read-only: with SavedReport hidden this is refused.
    # (The report's own SQL runs later through run_query, under its guard.)
    with guarded_reads():
        report = SavedReport.objects.filter(name=str(name or "").strip().lower()).first()
    if report is None:
        raise ToolError(f'No saved report "{name}". list_reports shows them.')
    return report


def _check_params(sql, params):
    if params is not None and not isinstance(params, dict):
        raise ToolError("params must be an object: {\"name\": value}.")
    missing = [name for name in param_names(sql) if name not in (params or {})]
    if missing:
        raise ToolError("Missing params: " + ", ".join(missing) + ".")


# ---------------------------------------------------------------------------
# Saved reports
# ---------------------------------------------------------------------------


@tool(
    name="list_reports",
    title="List saved reports",
    description="The saved reports (name, title, description, the params each takes). run_report runs one.",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
    read_only=True,
)
def list_reports(call):
    with guarded_reads():
        saved = list(SavedReport.objects.order_by("name"))
    reports = [
        {
            "name": r.name,
            "title": r.title,
            "description": r.description,
            "params": param_names(r.sql),
            "updated_at": r.updated_at,
        }
        for r in saved
    ]
    return ToolOutcome(payload=to_jsonable({"reports": reports}))


@tool(
    name="run_report",
    title="Run a saved report",
    description=(
        "Run a saved report by name. `params` gives a value for each "
        "%(name)s it uses (list_reports names them). Read only."
    ),
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "params": {"type": "object", "default": {}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    read_only=True,
)
def run_report(call):
    report = _report(call.args["name"])
    params = call.args.get("params") or {}
    _check_params(report.sql, params)
    result = _run(report.sql, params, call.args.get("limit", 200))
    return ToolOutcome(payload={"report": report.name, "title": report.title, **result})


@tool(
    name="save_report",
    title="Save a report",
    description=(
        "Preview first. Show the person what changed. Call again with "
        "commit=true only after they agree.\n\n"
        "Save (or update, by name) a read-only query to run again with "
        "run_report or export_csv. `name`: lowercase letters, digits, - and _. "
        "`sql`: one SELECT / WITH, parameters as %(name)s. The preview runs "
        "it once (with `params`, else NULL for each) and shows the first 10 rows."
    ),
    schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 80},
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "sql": {"type": "string", "minLength": 1},
            "description": {"type": "string", "default": ""},
            "params": {"type": "object", "description": "Values for the test run."},
            "commit": {"type": "boolean", "default": False},
        },
        "required": ["name", "title", "sql"],
        "additionalProperties": False,
    },
    read_only=False,
    dedicated_thread=True,
)
def save_report(call):
    recorder.install()
    name = call.args["name"].strip().lower()
    if not SLUG.match(name):
        raise ToolError("name must be lowercase letters and digits, joined by - or _.")
    try:
        sql = normalize_sql(call.args["sql"])
    except QueryError as e:
        raise ToolError(str(e)) from None
    params = dict(call.args.get("params") or {})
    if not isinstance(call.args.get("params", {}), dict):
        raise ToolError("params must be an object.")
    for missing in param_names(sql):
        params.setdefault(missing, None)
    test = _run(sql, params, PREVIEW_ROWS)
    commit = bool(call.args.get("commit", False))

    def body(ctx):
        report = SavedReport.objects.filter(name=name).first()
        created = report is None
        if created:
            report = SavedReport(name=name, created_by=call.user)
        report.title = call.args["title"].strip()
        report.description = (call.args.get("description") or "").strip()
        report.sql = sql
        report.save()
        return {"name": report.name, "created": created}

    run = run_in_engine(body, commit=commit, user=call.user)
    payload = {
        "mode": run["mode"],
        "status": run["status"],
        "report": run.get("result"),
        "params": param_names(sql),
        "test_run": test,
        "note": run.get("note"),
    }
    if run.get("error"):
        payload["error"] = run["error"]
    return ToolOutcome(
        payload=payload, status=run["status"], mode="commit" if commit else "preview",
        effects=run.get("effects") or {},
    )


# ---------------------------------------------------------------------------
# The daily summary
# ---------------------------------------------------------------------------


def ist_bounds(end_date: dt_date, days: int):
    """(start, end, previous_start) as aware datetimes: the IST days ending
    on ``end_date`` (inclusive), and the same span before."""
    end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=IST)
    start = end - timedelta(days=days)
    return start, end, start - timedelta(days=days)


def _between(field, start, end):
    return Q(**{f"{field}__gte": start, f"{field}__lt": end})


def _pair(qs, field, now_span, before_span):
    """ONE aggregate: (this period, the period before)."""
    result = qs.aggregate(
        current=Count("pk", filter=_between(field, *now_span)),
        previous=Count("pk", filter=_between(field, *before_span)),
    )
    return result["current"] or 0, result["previous"] or 0


def _metric(key, label, value, previous):
    delta = None if previous is None or value is None else value - previous
    return {"key": key, "label": label, "value": value, "previous": previous, "delta": delta}


HIDDEN_METRICS_NOTE = "A block rule hides the tables behind these metrics, so they are left out."


def build_daily_summary(end_date: dt_date, days: int, *, rules=None) -> dict:
    """
    Every metric as one aggregate query (a few share one), ≤ 30 in all.

    Each metric's query runs under the guards (the engine's own Guard and
    block list, read-only): one that names a hidden table is refused before
    it reaches Postgres, and its keys go in ``hidden`` instead of
    ``metrics``. A read_only rule changes nothing: reads are allowed.
    """
    from apps.accounts.models import User
    from apps.badges.models import ChallengeEntry
    from apps.billing.models import Payment, Subscription
    from apps.credits.models import CreditPurchase
    from apps.enquiries.models import Enquiry
    from apps.highlights.models import Highlight
    from apps.media.models import MediaJob
    from apps.moderation.models import OPEN_REPORT_STATUSES, Report
    from apps.organization.models import Organization
    from apps.posts.models import Post
    from apps.recruitments.models import Recruitment, RecruitmentApplication
    from apps.support.models import ProblemReport, ProblemStatus
    from apps.training.models import TrainingSession

    rules = rules if rules is not None else load_rules()
    start, end, previous_start = ist_bounds(end_date, days)
    now_span, before_span = (start, end), (previous_start, start)
    metrics, hidden = [], []

    def measure(keys, compute):
        """``compute()`` → the metrics for ``keys``, under the guards."""
        try:
            with guarded(Guard(rules, read_only=True)):
                found = compute()
        except Blocked:
            hidden.extend(keys)
            return
        metrics.extend(found)

    def counted(key, label, qs, field):
        def compute():
            # The outer filter lets the date index narrow the scan to both periods.
            scoped = qs.filter(_between(field, previous_start, end))
            current, previous = _pair(scoped, field, now_span, before_span)
            return [_metric(key, label, current, previous)]

        measure([key], compute)

    counted("new_players", "New players", User.objects.filter(role=User.Role.PLAYER), "created_at")

    def new_orgs():
        by_type = (
            Organization.objects.filter(_between("created_at", previous_start, end))
            .values("type")
            .annotate(
                current=Count("pk", filter=_between("created_at", *now_span)),
                previous=Count("pk", filter=_between("created_at", *before_span)),
            )
        )
        found = {row["type"]: row for row in by_type}
        return [
            _metric(
                f"new_orgs_{org_type}", f"New {type_label.lower()} pages",
                found.get(org_type, {}).get("current", 0), found.get(org_type, {}).get("previous", 0),
            )
            for org_type, type_label in Organization.Type.choices
        ]

    measure([f"new_orgs_{org_type}" for org_type, _ in Organization.Type.choices], new_orgs)

    counted("new_posts", "New posts", Post.objects.filter(is_deleted=False), "created_at")
    counted("new_highlights", "New highlights", Highlight.objects.filter(is_deleted=False), "created_at")
    counted("trials_published", "Trials published", Recruitment.objects.filter(is_deleted=False), "published_at")
    counted("applications", "Applications", RecruitmentApplication.objects.all(), "applied_at")
    counted("enquiries", "Enquiries", Enquiry.objects.all(), "created_at")
    counted("training_sessions", "Training sessions logged", TrainingSession.objects.filter(is_deleted=False), "created_at")

    def challenges():
        entries = ChallengeEntry.objects.aggregate(
            joined=Count("pk", filter=_between("joined_at", *now_span)),
            joined_before=Count("pk", filter=_between("joined_at", *before_span)),
            completed=Count("pk", filter=_between("completed_at", *now_span)),
            completed_before=Count("pk", filter=_between("completed_at", *before_span)),
        )
        return [
            _metric("challenges_joined", "Challenges joined", entries["joined"], entries["joined_before"]),
            _metric("challenges_completed", "Challenges completed", entries["completed"], entries["completed_before"]),
        ]

    measure(["challenges_joined", "challenges_completed"], challenges)

    def pro():
        # "Started" = created in the period and authorised at some point (a row
        # still `created` or `expired` never was). Membership plans only: a
        # credits autopay is not Pro.
        never_started = ("created", "expired")
        subs = Subscription.objects.filter(plan__kind="membership").aggregate(
            started=Count("pk", filter=_between("created_at", *now_span) & ~Q(status__in=never_started)),
            started_before=Count("pk", filter=_between("created_at", *before_span) & ~Q(status__in=never_started)),
            cancelled=Count("pk", filter=_between("cancelled_at", *now_span)),
            cancelled_before=Count("pk", filter=_between("cancelled_at", *before_span)),
        )
        return [
            _metric("pro_started", "Pro subscriptions started", subs["started"], subs["started_before"]),
            _metric("pro_cancelled", "Pro subscriptions cancelled", subs["cancelled"], subs["cancelled_before"]),
        ]

    measure(["pro_started", "pro_cancelled"], pro)

    def credit_packs():
        paid = Q(status__in=["paid", "refunded"])
        # Aliases must not be a field's name ("amount"): Django then reads the
        # second Sum as a sum of the first.
        purchases = CreditPurchase.objects.filter(paid).aggregate(
            bought=Count("pk", filter=_between("paid_at", *now_span)),
            bought_before=Count("pk", filter=_between("paid_at", *before_span)),
            paise=Sum("amount", filter=_between("paid_at", *now_span)),
            paise_before=Sum("amount", filter=_between("paid_at", *before_span)),
        )
        return [
            _metric("credit_purchases", "Credit packs bought", purchases["bought"], purchases["bought_before"]),
            _metric(
                "credit_purchase_amount_inr", "Credit packs, ₹",
                round((purchases["paise"] or 0) / 100, 2), round((purchases["paise_before"] or 0) / 100, 2),
            ),
        ]

    measure(["credit_purchases", "credit_purchase_amount_inr"], credit_packs)

    counted("failed_payments", "Failed payments", Payment.objects.filter(status="failed"), "created_at")
    counted("failed_media_jobs", "Failed media jobs", MediaJob.objects.filter(status="failed"), "finished_at")

    # Snapshots, not period counts: what is open right now (no "before").
    measure(["open_moderation_reports"], lambda: [_metric(
        "open_moderation_reports", "Open moderation reports (now)",
        Report.objects.filter(status__in=OPEN_REPORT_STATUSES).count(), None,
    )])
    measure(["open_support_tickets"], lambda: [_metric(
        "open_support_tickets", "Open support reports (now)",
        ProblemReport.objects.filter(status__in=[ProblemStatus.NEW, ProblemStatus.TRIAGED]).count(), None,
    )])

    last = end - timedelta(days=1)
    summary = {
        "period": {"from": start.date().isoformat(), "to": last.date().isoformat(), "timezone": "Asia/Kolkata"},
        "previous_period": {
            "from": previous_start.date().isoformat(),
            "to": (start - timedelta(days=1)).date().isoformat(),
        },
        "metrics": metrics,
        "hidden": hidden,
    }
    if hidden:
        summary["hidden_note"] = HIDDEN_METRICS_NOTE
    return summary


@tool(
    name="daily_summary",
    title="Daily summary",
    description=(
        "The numbers for the IST day(s) ending on `date` (default: "
        "yesterday), each against the same span just before: new players, "
        "new pages by type, posts, highlights, trials published, "
        "applications, enquiries, training sessions, challenges, Pro "
        "subscriptions, credit packs, failed payments, failed media jobs, "
        "and what is open now in moderation and support. A metric whose "
        "table a block rule hides is left out and named in `hidden`."
    ),
    schema={
        "type": "object",
        "properties": {
            "date": {"type": ["string", "null"], "description": "YYYY-MM-DD (IST), the last day included."},
            "days": {"type": "integer", "minimum": 1, "maximum": 92, "default": 1},
        },
        "additionalProperties": False,
    },
    read_only=True,
)
def daily_summary(call):
    raw = call.args.get("date")
    if raw:
        try:
            end_date = dt_date.fromisoformat(str(raw))
        except ValueError:
            raise ToolError("date must be YYYY-MM-DD.") from None
    else:
        end_date = timezone.now().astimezone(IST).date() - timedelta(days=1)
    return ToolOutcome(payload=build_daily_summary(end_date, int(call.args.get("days", 1))))


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------


@tool(
    name="export_csv",
    title="Export a query as CSV",
    description=(
        "A download link for a CSV of a read-only query (`sql`) or a saved "
        "report (`report`), with `params`. Up to 50,000 rows. The link works "
        "for 60 minutes, for whoever has it, with no sign-in — share it only "
        "with the person who asked."
    ),
    schema={
        "type": "object",
        "properties": {
            "sql": {"type": ["string", "null"]},
            "report": {"type": ["string", "null"]},
            "params": {"type": "object", "default": {}},
        },
        "additionalProperties": False,
    },
    read_only=True,
)
def export_csv(call):
    from apps.admin_mcp.views.export import export_url

    sql_arg, report_name = call.args.get("sql"), call.args.get("report")
    if bool(sql_arg) == bool(report_name):
        raise ToolError("Give exactly one of sql or report.")
    params = call.args.get("params") or {}
    if report_name:
        report = _report(report_name)
        sql, stem = report.sql, report.name
    else:
        try:
            sql = normalize_sql(sql_arg)
        except QueryError as e:
            raise ToolError(str(e)) from None
        stem = "export"
    _check_params(sql, params)
    check = _run(sql, params, 1)  # it runs, and these are its columns

    today = timezone.now().astimezone(IST).date().isoformat()
    run_id = uuid7()
    expires = timezone.now() + timedelta(minutes=EXPORT_VALID_MINUTES)
    return ToolOutcome(
        payload=to_jsonable({
            "url": export_url(run_id),
            "expires_at": expires,
            "columns": check["columns"],
            "max_rows": EXPORT_MAX_ROWS,
            "note": "Anyone with this link can download the file until it expires.",
        }),
        effects={"export": {"sql": sql, "params": params, "filename": f"{stem}-{today}.csv"}},
        run_id=run_id,
    )
