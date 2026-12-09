"""
GET /admin-mcp/export/<signed> — the CSV behind an export_csv link.

No login: the link IS the permission, for 60 minutes. It is signed
(django.core.signing, salt ``admin_mcp.export``) and carries only the id of
the export_csv Run; the SQL and parameters are read back from that Run row,
so the link can't be edited into another query. The query runs again, read
only, under today's block list, and only while the person who asked for it
may still use the connector. Expired, tampered, unknown, that person's
access gone, or a table the block list now hides: the same 404.
"""

import csv
import io
import logging
import re
import tempfile

from asgiref.sync import sync_to_async
from django.core import signing
from django.db import DatabaseError
from django.http import Http404, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.admin_mcp import conf
from apps.admin_mcp.engine.guards import Blocked
from apps.admin_mcp.engine.query import QueryError, stream_query
from apps.admin_mcp.models import Run
from apps.admin_mcp.permissions import can_use_admin_mcp

logger = logging.getLogger(__name__)

SALT = "admin_mcp.export"
MAX_AGE_SECONDS = 60 * 60
MAX_ROWS = 50_000
CHUNK = 64 * 1024
# Past this the CSV spills from memory to a temp file.
SPOOL_BYTES = 2 * 1024 * 1024

_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def sign_run(run_id) -> str:
    return signing.dumps({"run": str(run_id)}, salt=SALT)


def export_url(run_id) -> str:
    return f"{conf.issuer()}/admin-mcp/export/{sign_run(run_id)}"


def _run_for(token):
    try:
        data = signing.loads(token, salt=SALT, max_age=MAX_AGE_SECONDS)
    except signing.BadSignature:  # SignatureExpired is a BadSignature
        return None
    run_id = data.get("run") if isinstance(data, dict) else None
    if not run_id:
        return None
    try:
        run = Run.objects.select_related("user").filter(pk=run_id, tool="export_csv", status="ok").first()
    except (ValueError, TypeError):
        return None
    if run is None or not isinstance(run.effects, dict) or not isinstance(run.effects.get("export"), dict):
        return None
    if not can_use_admin_mcp(run.user):
        return None
    return run


def _cell(value):
    """CSV text; a cell starting = + - @ (or tab / CR) gets Excel's quote
    prefix, as utils/spreadsheets does, so nothing opens as a formula."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        import json

        value = json.dumps(value, ensure_ascii=False)
    text = str(value)
    if text and text[0] in "=+-@\t\r":
        return "'" + text
    return text


def filename_for(export) -> str:
    name = export.get("filename") or ""
    name = _FILENAME_SAFE.sub("-", name).strip("-.")
    return name or f"export-{timezone.localdate().isoformat()}.csv"


async def _chunks(handle):
    read = sync_to_async(handle.read, thread_sensitive=False)
    try:
        while True:
            chunk = await read(CHUNK)
            if not chunk:
                break
            yield chunk
    finally:
        handle.close()


@require_GET
def export_csv(request, token):
    if not conf.enabled():
        raise Http404()
    run = _run_for(token)
    if run is None:
        raise Http404()
    export = run.effects["export"]

    spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES, mode="w+b")
    text = io.TextIOWrapper(spool, encoding="utf-8", newline="")
    writer = csv.writer(text)
    try:
        count = stream_query(
            export.get("sql"),
            export.get("params") or None,
            max_rows=MAX_ROWS,
            on_columns=writer.writerow,
            on_row=lambda row: writer.writerow([_cell(v) for v in row]),
        )
    except (QueryError, DatabaseError, Blocked) as e:
        # Blocked: a table the query reads is hidden by today's block list
        # (a rule added since the link was made). Refused before Postgres
        # read anything, and answered like every other dead link.
        text.close()
        logger.warning("admin_mcp | export failed | run=%s | %s", run.pk, type(e).__name__)
        raise Http404() from None
    text.flush()
    text.detach()
    spool.seek(0)

    logger.info("admin_mcp | export | run=%s | rows=%s", run.pk, count)
    response = StreamingHttpResponse(_chunks(spool), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename_for(export)}"'
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex"
    return response
