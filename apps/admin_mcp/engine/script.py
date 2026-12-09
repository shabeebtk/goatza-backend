"""
run_script: Python with Django loaded, inside ONE ``transaction.atomic``.

- PREVIEW (commit=false): runs fully, then ``set_rollback(True)``. Nothing is
  saved, ``transaction.on_commit`` callbacks never fire, and every outbound
  side effect is swapped for the recorder (engine/recorder.py): the run's
  effects list what WOULD have gone out, plus the on_commit callbacks that were
  queued (their qualified names).
- COMMIT: commits, and everything behaves exactly like the app.

Either way the guards (engine/guards.py) see every statement and the
statement timeout applies. The script cannot manage the transaction: calling
``transaction.commit / rollback / set_autocommit`` raises a clear error.

THE DEADLINE. After ADMIN_MCP_SCRIPT_TIMEOUT seconds a timer raises
``TimeoutError`` INSIDE the script's thread (``PyThreadState_SetAsyncExc``)
and the run rolls back with status "timeout". It lands at the next Python
bytecode, so a script blocked in one long C call (a query, a sleep) is stopped
when that call returns; the statement timeout bounds the query case. A script
that catches the TimeoutError and carries on is rolled back anyway.

Runs in the CALLING thread: the tool layer gives every script a thread of its
own, so a slow one never blocks the event loop or another request.
"""

import builtins
import contextvars
import csv
import ctypes
import functools
import inspect
import io
import json
import logging
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from django.apps import apps as django_apps
from django.db import connection, transaction
from django.db.models import Avg, Count, Exists, F, Max, Min, OuterRef, Q, Subquery, Sum
from django.utils import timezone

from apps.admin_mcp import conf
from apps.admin_mcp.engine.actors import actor_for_org, actor_for_user
from apps.admin_mcp.engine.guards import Blocked, Guard, guarded, load_rules, set_statement_timeout
from apps.admin_mcp.engine.jsonsafe import NotJsonSafe, cut, to_jsonable
from apps.admin_mcp.engine.recorder import (
    Recorder,
    ScriptTransactionError,
    previewing,
    script_running,
)

logger = logging.getLogger(__name__)

SCRIPT_FILENAME = "<script>"
MAX_OUTPUT = 50_000
MAX_TRACEBACK = 4_000

PREVIEW_NOTE = (
    "Preview only: nothing was saved and nothing was sent. Show the person "
    "what would change; call again with commit=true only after they agree."
)
COMMIT_NOTE = "Committed."
ROLLED_BACK_NOTE = "Rolled back: nothing was saved."


class ScriptTimeout(TimeoutError):
    pass


# ---------------------------------------------------------------------------
# Per-run context, for helpers (stage 2's `media`) that need to know whether
# this is a preview and to clean up after a rollback.
# ---------------------------------------------------------------------------

_context = contextvars.ContextVar("admin_mcp_script_context", default=None)


@dataclass
class ScriptContext:
    preview: bool
    recorder: Recorder | None = None
    user: object = None
    rollback_callbacks: list = field(default_factory=list)

    def on_rollback(self, fn):
        """Run `fn` if this run does not commit (an error, a timeout, a
        refusal — or a preview). Used to delete objects copied to storage
        before the transaction was known to stick."""
        self.rollback_callbacks.append(fn)


def current_context():
    return _context.get()


@contextmanager
def script_context(ctx: ScriptContext):
    token = _context.set(ctx)
    try:
        yield ctx
    finally:
        _context.reset(token)


# ---------------------------------------------------------------------------
# Pieces
# ---------------------------------------------------------------------------


class Deadline:
    """Raises ScriptTimeout in thread `thread_id` after `seconds`, unless
    disarmed first. ``fired`` stays True once it went off."""

    def __init__(self, seconds, thread_id):
        self.seconds = seconds
        self.fired = False
        self._tid = thread_id
        self._lock = threading.Lock()
        self._done = False
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True

    def start(self):
        self._timer.start()

    def _fire(self):
        if not self._lock.acquire(timeout=5):
            return
        try:
            if self._done:
                return
            self.fired = True
            ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(self._tid), ctypes.py_object(ScriptTimeout)
            )
        finally:
            self._lock.release()

    def disarm(self):
        self._timer.cancel()
        with self._lock:
            if self._done:
                return
            self._done = True
            if self.fired:
                # Clear an exception that was set but has not been raised yet,
                # so it cannot land in the engine's own code. The run is still
                # treated as timed out (`fired`).
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self._tid), None)


class Output:
    """`print` for the script: captured, capped at MAX_OUTPUT characters."""

    def __init__(self, limit=MAX_OUTPUT):
        self._parts = []
        self._size = 0
        self._limit = limit
        self._dropped = 0

    def print(self, *args, sep=" ", end="\n", file=None, flush=False):
        text = (sep if sep is not None else " ").join(str(a) for a in args)
        text += end if end is not None else "\n"
        room = self._limit - self._size
        if room <= 0:
            self._dropped += len(text)
            return
        if len(text) > room:
            self._dropped += len(text) - room
            text = text[:room]
        self._parts.append(text)
        self._size += len(text)

    def text(self):
        out = "".join(self._parts)
        if self._dropped:
            out += f"\n… [output cut: {self._dropped} more characters]"
        return out


def model_by_label(label):
    """M("app_label.Model") → the model class."""
    try:
        return django_apps.get_model(str(label))
    except (LookupError, ValueError):
        raise LookupError(f'No model "{label}". Use "app_label.Model" (list_models shows them).') from None


def parse_data(data):
    """The tool's `data`: JSON → its value; CSV text (a header line and at
    least one row) → a list of dicts; anything else as given."""
    if data is None or not isinstance(data, str):
        return data
    text = data.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except ValueError:
        pass
    if "\n" in text:
        return [dict(row) for row in csv.DictReader(io.StringIO(text))]
    return data


def describe_callback(func) -> str:
    """A readable name for an on_commit callback. An ``enqueue`` closure is
    named by the task it dispatches."""
    while isinstance(func, functools.partial):
        func = func.func
    qualname = getattr(func, "__qualname__", None) or type(func).__qualname__
    module = getattr(func, "__module__", "") or ""
    if qualname == "enqueue.<locals>._run":
        try:
            task = inspect.getclosurevars(func).nonlocals.get("task")
            return f"enqueue → {getattr(task, 'name', None) or task!r}"
        except (TypeError, ValueError):
            pass
    return f"{module}.{qualname}" if module else qualname


def script_traceback(exc, code) -> str:
    """The traceback with the script's own frames only."""
    lines = (code or "").splitlines()
    out = ["Traceback (the script's lines):"]
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.filename != SCRIPT_FILENAME:
            continue
        out.append(f"  line {frame.lineno}, in {frame.name}")
        if frame.lineno and 0 < frame.lineno <= len(lines):
            out.append("    " + lines[frame.lineno - 1].strip())
    out.append(f"{type(exc).__name__}: {exc}")
    return cut("\n".join(out), MAX_TRACEBACK)


def build_globals(*, data, preview, output, extra=None):
    g = {
        "__name__": "__admin_script__",
        "__builtins__": builtins,
        "M": model_by_label,
        "timezone": timezone,
        "Q": Q, "F": F, "Count": Count, "Sum": Sum, "Avg": Avg, "Max": Max, "Min": Min,
        "Exists": Exists, "OuterRef": OuterRef, "Subquery": Subquery,
        "datetime": datetime, "timedelta": timedelta, "Decimal": Decimal, "json": json,
        "data": data,
        "print": output.print,
        "result": None,
        "actor_for_user": actor_for_user,
        "actor_for_org": actor_for_org,
        "is_preview": preview,
    }
    for name, value in (extra or {}).items():
        g[name] = value
    return g


# Factories for more script globals, called once per run with the run's
# ScriptContext: name → callable(ctx) → value. Stage 2's `media` registers
# here (apps/admin_mcp/engine/media.py).
GLOBAL_FACTORIES = {}


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def run_in_engine(body, *, commit=False, user=None, timeout=None, rules=None,
                  output=None, code=None) -> dict:
    """
    Run ``body(ctx)`` inside the engine — ONE ``transaction.atomic`` with the
    guards, the statement timeout, the deadline, and in a preview the recorder
    and a rollback — and report it. ``run_script`` and every write tool
    (post_trials, import_training_library, save_report) go through here, so
    they preview and commit the same way.

    ``ctx`` is the run's ScriptContext (preview flag, recorder, user,
    on_rollback). ``body``'s return value becomes ``result`` (JSON-safe).
    ``output`` (an Output) is captured text; ``code`` (a script's source)
    turns an exception into a traceback of the script's own lines.

    Returns ``{mode, status, output, result, effects, duration_ms, note}``
    plus ``error`` (and ``traceback``) when it did not succeed.
    """
    started = time.monotonic()
    mode = "commit" if commit else "preview"

    def finish(status, *, result=None, effects=None, error=None, tb=None):
        payload = {
            "mode": mode,
            "status": status,
            "output": output.text() if output is not None else "",
            "result": result,
            "effects": effects or {},
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        if error:
            payload["error"] = error
        if tb:
            payload["traceback"] = tb
        if status != "ok":
            payload["note"] = ROLLED_BACK_NOTE
        else:
            payload["note"] = COMMIT_NOTE if commit else PREVIEW_NOTE
        return payload

    guard = Guard(rules if rules is not None else load_rules())
    recorder = None if commit else Recorder()
    ctx = ScriptContext(preview=not commit, recorder=recorder, user=user)
    deadline = Deadline(timeout or conf.script_timeout(), threading.get_ident())

    status, error, tb, result, queued = "ok", None, None, None, []
    committed = threading.Event()
    # Inside an outer transaction (a test, or a caller's atomic) this run is a
    # savepoint: "committed" then means the block exited cleanly, because the
    # commit hooks wait for the outer transaction.
    nested = connection.in_atomic_block
    body_ok = False

    def did_commit():
        return commit and (committed.is_set() or (nested and body_ok))

    try:
        with ExitStack() as stack:
            if recorder is not None:
                stack.enter_context(previewing(recorder))
            stack.enter_context(script_context(ctx))
            with transaction.atomic():
                set_statement_timeout(conf.statement_timeout())
                # Runs first among the commit hooks, so it says whether the
                # COMMIT itself happened even if a later hook raises.
                transaction.on_commit(committed.set, robust=True)
                before = len(connection.run_on_commit)
                with guarded(guard):
                    with script_running():
                        deadline.start()
                        try:
                            value = body(ctx)
                        finally:
                            deadline.disarm()
                if deadline.fired:
                    raise ScriptTimeout()
                if guard.blocked:
                    raise Blocked(guard.blocked[0])
                result = to_jsonable(value)
                queued = [describe_callback(func) for _, func, _ in connection.run_on_commit[before:]]
                if not commit:
                    transaction.set_rollback(True)
            body_ok = True
    except Exception as e:  # noqa: BLE001 — every failure is reported, none escapes
        if deadline.fired:
            status, error = "timeout", (
                f"The run went past {deadline.seconds} seconds and was stopped."
            )
        elif isinstance(e, Blocked) or guard.blocked:
            status, error = "blocked", str(e) if isinstance(e, Blocked) else guard.blocked[0]
        elif did_commit():
            status, error = "error", (
                f"It was COMMITTED, but an on_commit callback then failed: "
                f"{type(e).__name__}: {e}"
            )
        elif isinstance(e, (ScriptTransactionError, NotJsonSafe, EngineRefusal)):
            status, error = "error", str(e)
        elif code is not None:
            status, error, tb = "error", f"{type(e).__name__}: {e}", script_traceback(e, code)
        else:
            logger.exception("admin_mcp | an engine run failed")
            status, error = "error", f"{type(e).__name__}: {e}"
    finally:
        deadline.disarm()

    if not did_commit():
        for callback in ctx.rollback_callbacks:
            try:
                callback()
            except Exception:
                logger.exception("admin_mcp | a rollback cleanup failed")

    effects = {"rows_written": guard.effects()}
    if queued:
        effects["on_commit"] = queued
    if recorder is not None:
        effects.update(recorder.as_dict())
    if status != "ok" and not did_commit():
        result = None
    return finish(status, result=result, effects=effects, error=error, tb=tb)


class EngineRefusal(Exception):
    """A refusal a helper or tool raises inside the engine; its message is
    reported as is (no traceback)."""


def execute_script(code, *, data=None, commit=False, user=None, timeout=None, rules=None) -> dict:
    started = time.monotonic()
    try:
        code_obj = compile(code or "", SCRIPT_FILENAME, "exec")
    except SyntaxError as e:
        return {
            "mode": "commit" if commit else "preview",
            "status": "error",
            "output": "",
            "result": None,
            "effects": {},
            "duration_ms": int((time.monotonic() - started) * 1000),
            "error": f"SyntaxError: {e.msg} (line {e.lineno})",
            "note": ROLLED_BACK_NOTE,
        }

    output = Output()
    parsed = parse_data(data)

    def body(ctx):
        extra = {name: factory(ctx) for name, factory in GLOBAL_FACTORIES.items()}
        g = build_globals(data=parsed, preview=ctx.preview, output=output, extra=extra)
        exec(code_obj, g)
        return g.get("result")

    return run_in_engine(
        body, commit=commit, user=user, timeout=timeout, rules=rules,
        output=output, code=code,
    )
