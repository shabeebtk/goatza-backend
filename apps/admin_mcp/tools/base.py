"""
The tool registry and the one way a tool runs.

Every call, whatever the tool:

1. runs its Django work in a worker thread — a pooled one for read tools
   (``sync_to_async(thread_sensitive=False)``), a thread of its own for write
   tools, so a slow script never blocks the event loop or another request;
2. closes old DB connections around the call;
3. re-checks the caller is still allowed, validates the arguments against the
   tool's JSON schema, runs the handler;
4. answers with "[ENV]" as the first line, then the content;
5. writes ONE Run row afterwards (engine/audit.py), refusals included.
"""

import asyncio
import functools
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from asgiref.sync import sync_to_async
from django.db import close_old_connections, connections

from apps.admin_mcp import conf
from apps.admin_mcp.engine.audit import record_run
from apps.admin_mcp.engine.guards import Blocked
from apps.admin_mcp.permissions import can_use_admin_mcp

logger = logging.getLogger(__name__)


class ToolError(Exception):
    """A refusal or failure the person should read as is."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict
    read_only: bool
    handler: Callable
    # Write tools get a thread of their own (scripts can run for a while and
    # are stopped from inside their thread).
    dedicated_thread: bool = False
    # A read tool that asks a service outside Goatza (find_place asks Google):
    # MCP's openWorldHint.
    open_world: bool = False


@dataclass
class Caller:
    user_id: str
    client_name: str = ""
    token_id: str = ""


@dataclass
class Call:
    user: Any
    client_name: str
    args: dict


@dataclass
class ToolOutcome:
    payload: Any = None
    text: str | None = None
    # MCP content blocks that follow the first text block (images, more text).
    blocks: list = field(default_factory=list)
    status: str = "ok"
    mode: str = "read"
    effects: dict = field(default_factory=dict)
    code: str = ""
    # The Run row's id, chosen by the tool when it must name its own audit row
    # (export_csv signs it into the download link).
    run_id: Any = None

    @property
    def is_error(self):
        return self.status != "ok"


REGISTRY: dict = {}


def register(spec: ToolSpec):
    REGISTRY[spec.name] = spec
    return spec


def tool(*, name, title, description, schema, read_only, dedicated_thread=False, open_world=False):
    def decorator(fn):
        register(ToolSpec(
            name=name, title=title, description=description,
            input_schema=schema, read_only=read_only, handler=fn,
            dedicated_thread=dedicated_thread, open_world=open_world,
        ))
        return fn

    return decorator


def ordered_specs():
    return list(REGISTRY.values())


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def validate_args(schema, args) -> list:
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(schema)
    messages = []
    for error in sorted(validator.iter_errors(args), key=lambda e: list(e.path)):
        where = ".".join(str(p) for p in error.path) or "arguments"
        messages.append(f"{where}: {error.message}")
    return messages[:10]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def env_line() -> str:
    return f"[{conf.env_upper()}]"


def render_text(outcome: ToolOutcome) -> str:
    if outcome.text is not None:
        body = outcome.text
    else:
        body = json.dumps(outcome.payload, indent=1, ensure_ascii=False, default=str)
    return f"{env_line()}\n{body}"


def error_outcome(message, *, status="error", mode="read") -> ToolOutcome:
    return ToolOutcome(text=f"Error: {message}" if status == "error" else message, status=status, mode=mode)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def execute_tool_sync(name, args, caller: Caller, *, close="old"):
    """Run tool `name` for `caller` in THIS thread. Returns (outcome, text)."""
    from apps.accounts.models import User

    close_old_connections()
    started = time.monotonic()
    spec = REGISTRY.get(name)
    user = None
    args = args if isinstance(args, dict) else {}
    try:
        user = User.objects.filter(pk=caller.user_id).first() if caller.user_id else None
        if not can_use_admin_mcp(user):
            outcome = error_outcome("This account can't use the admin connector.")
        elif spec is None:
            outcome = error_outcome(f'Unknown tool "{name}". Call guide to see the tools.')
        else:
            problems = validate_args(spec.input_schema, args)
            if problems:
                outcome = error_outcome("Invalid arguments — " + "; ".join(problems))
            else:
                outcome = spec.handler(Call(user=user, client_name=caller.client_name, args=args))
    except Blocked as e:
        outcome = error_outcome(str(e), status="blocked")
    except ToolError as e:
        outcome = error_outcome(str(e))
    except Exception as e:  # noqa: BLE001 — reported to the chat, logged in full
        logger.exception("admin_mcp | tool failed | tool=%s", name)
        outcome = error_outcome(f"{type(e).__name__}: {e}")

    if outcome.mode == "read" and spec is not None and not spec.read_only:
        outcome.mode = "commit" if args.get("commit") else "preview"
    text = render_text(outcome)
    stored_args = {k: v for k, v in args.items() if k != "code"}
    record_run(
        tool=name,
        user=user,
        client_name=caller.client_name,
        mode=outcome.mode,
        status=outcome.status,
        args=stored_args,
        code=outcome.code or (args.get("code") if isinstance(args.get("code"), str) else ""),
        output=text,
        effects=outcome.effects,
        duration_ms=(time.monotonic() - started) * 1000,
        run_id=outcome.run_id,
    )
    if close == "all":
        connections.close_all()
    else:
        close_old_connections()
    return outcome, text


async def _in_own_thread(fn):
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(setter, value):
        if not future.done():
            setter(value)

    def target():
        try:
            value = fn()
        except BaseException as e:  # noqa: BLE001
            try:
                loop.call_soon_threadsafe(deliver, future.set_exception, e)
            except RuntimeError:
                pass  # the loop is gone (a test ended); nothing is waiting
        else:
            try:
                loop.call_soon_threadsafe(deliver, future.set_result, value)
            except RuntimeError:
                pass

    threading.Thread(target=target, name="admin-mcp-tool", daemon=True).start()
    return await future


async def run_tool(name, args, caller: Caller):
    spec = REGISTRY.get(name)
    if spec is not None and spec.dedicated_thread:
        return await _in_own_thread(
            functools.partial(execute_tool_sync, name, args, caller, close="all")
        )
    return await sync_to_async(
        functools.partial(execute_tool_sync, name, args, caller), thread_sensitive=False
    )()
