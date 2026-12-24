"""
import_training_library: the training library import (the same code as
``manage.py import_training_library``) run inside the engine, so it previews
and commits like every write tool.
"""

from apps.admin_mcp.engine import recorder
from apps.admin_mcp.engine.script import EngineRefusal, run_in_engine
from apps.admin_mcp.tools.base import ToolOutcome, tool


@tool(
    name="import_training_library",
    title="Import the training library",
    description=(
        "Preview first. Show the person what changed. Call again with "
        "commit=true only after they agree.\n\n"
        "Upserts library exercises, official routines and programs by slug "
        "from a version-1 payload — the same shape and rules as "
        "`manage.py import_training_library` (the guide has an outline). "
        "Never deletes. Reports created / updated / skipped per row, with "
        "the reason for every skip. `publish` publishes the rows it creates. "
        "YouTube clips and 3D animations come in this way: attach an uploaded "
        "video, or an animation's poster, with run_script and the media helpers."
    ),
    schema={
        "type": "object",
        "properties": {
            "payload": {
                "type": "object",
                "description": '{"version": 1, "exercises": [...], "routines": [...], "programs": [...]}',
                "properties": {"version": {"const": 1}},
                "required": ["version"],
            },
            "publish": {"type": "boolean", "default": False},
            "commit": {"type": "boolean", "default": False, "description": "false = preview (default); true = save."},
        },
        "required": ["payload"],
        "additionalProperties": False,
    },
    read_only=False,
    dedicated_thread=True,
)
def import_training_library(call):
    from apps.training.services.library_import import LibraryImportError, import_library

    recorder.install()
    commit = bool(call.args.get("commit", False))

    def body(ctx):
        try:
            return import_library(call.args["payload"], publish=bool(call.args.get("publish", False)))
        except LibraryImportError as e:
            raise EngineRefusal(str(e)) from None

    run = run_in_engine(body, commit=commit, user=call.user)
    report = run.get("result") or {}
    report.pop("dry_run", None)
    payload = {"mode": run["mode"], "status": run["status"], **report, "note": run.get("note")}
    if run.get("error"):
        payload["error"] = run["error"]
    return ToolOutcome(
        payload=payload, status=run["status"], mode="commit" if commit else "preview",
        effects=run.get("effects") or {},
    )
