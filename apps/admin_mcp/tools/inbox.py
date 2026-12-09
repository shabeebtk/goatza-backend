"""
The media inbox, as the AI sees it: list_inbox, and view_inbox, which shows
the pictures themselves (a video's poster frame) so the AI can tell which
upload is which before it uses one.

Both read InboxItem under the guards (read-only): a block rule that hides it
makes them answer "blocked", like any other read of a hidden table.
"""

import base64
import io
import json
import os
import shutil
import tempfile

from mcp import types

from apps.admin_mcp.engine.guards import guarded_reads
from apps.admin_mcp.models import InboxItem
from apps.admin_mcp.services import inbox_service
from apps.admin_mcp.tools.base import ToolError, ToolOutcome, tool
from services.storage.factory import get_storage_service

MAX_VIEW = 4
LONG_SIDE = 1280
SMALL_LONG_SIDE = 800
QUALITY = 75
SMALL_QUALITY = 60
# What every image block together may add to one answer (the base64 text).
BUDGET_BYTES = 900 * 1024
VIDEO_NOTE = "This is the video's poster frame; the video itself can't be viewed."


@tool(
    name="list_inbox",
    title="List the media inbox",
    description=(
        "Photos and clips staff uploaded at /admin/inbox for you to use: "
        "short_id, kind, size, note, original name, and for a used one what "
        "it was used for. status: unused (default), used, all. view_inbox "
        "shows the pictures."
    ),
    schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["unused", "used", "all"], "default": "unused"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
        },
        "additionalProperties": False,
    },
    read_only=True,
)
def list_inbox(call):
    with guarded_reads():
        items = inbox_service.list_items(call.args.get("status", "unused"), call.args.get("limit", 50))
    rows = []
    for item in items:
        view = inbox_service.item_view(item)
        rows.append({
            "short_id": view["short_id"],
            "id": view["id"],
            "kind": view["kind"],
            "size_bytes": view["size_bytes"],
            "width": view["width"],
            "height": view["height"],
            "duration": view["duration"],
            "original_name": view["original_name"],
            "note": view["note"],
            "created_at": view["created_at"],
            "used_for": view["used_for"],
        })
    return ToolOutcome(payload={"count": len(rows), "items": rows})


def _find(ref):
    from apps.admin_mcp.engine.media import MediaError, lookup_inbox_item

    try:
        return lookup_inbox_item(ref)
    except MediaError as e:
        raise ToolError(str(e)) from None


def _jpeg(path, long_side, quality) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            background = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.getchannel("A"))
            img = background
        img.thumbnail((long_side, long_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.convert("RGB").save(out, "JPEG", quality=quality, optimize=True)
        return out.getvalue()


def _picture(item, work_dir):
    """The JPEG bytes for an item: the image itself, or a video's poster,
    read through the storage service (not the CDN)."""
    key = item.key if item.kind == InboxItem.Kind.IMAGE else item.thumbnail_key
    path = os.path.join(work_dir, item.short_id)
    get_storage_service().download_to_file(key, path)
    return path


def _caption(item) -> str:
    info = {
        "short_id": item.short_id,
        "kind": item.kind,
        "note": item.note,
        "original_name": item.original_name,
        "size_bytes": item.size_bytes,
        "duration": item.duration,
    }
    text = json.dumps(info, ensure_ascii=False)
    if item.used_at is not None:
        text += f"\nAlready used ({item.used_for_type}: {item.used_for_label})."
    if item.kind == InboxItem.Kind.VIDEO:
        text += "\n" + VIDEO_NOTE
    return text


@tool(
    name="view_inbox",
    title="Look at inbox media",
    description=(
        "Shows up to 4 inbox items as pictures (a video as its poster frame), "
        "each with its short_id, kind, note, name, size and duration. Name "
        "them by full id or short_id. If they don't all fit in one answer, "
        "it says which to ask for next."
    ),
    schema={
        "type": "object",
        "properties": {
            "ids": {
                "type": "array", "minItems": 1, "maxItems": MAX_VIEW,
                "items": {"type": "string", "minLength": 1},
            },
        },
        "required": ["ids"],
        "additionalProperties": False,
    },
    read_only=True,
)
def view_inbox(call):
    with guarded_reads():
        items = [_find(ref) for ref in call.args["ids"]]
    blocks, shown, failed = [], [], []
    left_over = []
    used = 0
    work_dir = tempfile.mkdtemp(prefix="admin-mcp-view-")
    try:
        for index, item in enumerate(items):
            try:
                path = _picture(item, work_dir)
                data = _jpeg(path, LONG_SIDE, QUALITY)
                encoded = base64.b64encode(data).decode("ascii")
                if used + len(encoded) > BUDGET_BYTES:
                    data = _jpeg(path, SMALL_LONG_SIDE, SMALL_QUALITY)
                    encoded = base64.b64encode(data).decode("ascii")
            except Exception as e:  # noqa: BLE001 — a missing object, an unreadable file
                failed.append(f"{item.short_id}: couldn't be shown ({type(e).__name__}).")
                blocks.append(types.TextContent(text=_caption(item)))
                continue
            if used + len(encoded) > BUDGET_BYTES:
                left_over = [i.short_id for i in items[index:]]
                break
            used += len(encoded)
            blocks.append(types.ImageContent(data=encoded, mime_type="image/jpeg"))
            blocks.append(types.TextContent(text=_caption(item)))
            shown.append(item.short_id)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    lines = [f"Showing {len(shown)} of {len(items)}: {', '.join(shown) or 'none'}."]
    lines += failed
    if left_over:
        lines.append(
            "These didn't fit in one answer: call view_inbox again with "
            + ", ".join(left_over) + "."
        )
    return ToolOutcome(text="\n".join(lines), blocks=blocks)
