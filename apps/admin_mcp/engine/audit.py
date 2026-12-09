"""
The audit log: one Run row per tool call, written AFTER the call and outside
any script's transaction, for reads, previews, commits and refusals alike.
"""

import logging

from apps.admin_mcp import conf
from apps.admin_mcp.engine.jsonsafe import cut, cut_strings, to_jsonable
from apps.admin_mcp.models import Run

logger = logging.getLogger(__name__)

MAX_ARG_STRING = 2_000
MAX_OUTPUT = 50_000


def record_run(*, tool, user, client_name="", mode, status, args=None, code="",
               output="", effects=None, duration_ms=0, run_id=None):
    """Write the Run row. Never raises: a failed audit write is logged at
    ERROR (Sentry sees it) and the tool's answer still goes back."""
    try:
        try:
            safe_args = cut_strings(to_jsonable(args or {}), MAX_ARG_STRING)
        except ValueError:
            safe_args = {"note": "arguments could not be stored"}
        try:
            safe_effects = to_jsonable(effects or {})
        except ValueError:
            safe_effects = {"note": "effects could not be stored"}
        run = Run(
            tool=str(tool)[:60],
            user=user if getattr(user, "pk", None) else None,
            client_name=(client_name or "")[:200],
            env_label=conf.env_label(),
            mode=mode,
            status=status,
            args=safe_args,
            code=code or "",
            output=cut(output, MAX_OUTPUT),
            effects=safe_effects,
            duration_ms=max(0, int(duration_ms or 0)),
        )
        if run_id is not None:
            run.id = run_id
        run.save(force_insert=True)
        return run
    except Exception:
        logger.exception("admin_mcp | could not write the audit row | tool=%s", tool)
        return None
