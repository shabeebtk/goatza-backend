"""
The media inbox: photos and clips staff upload at /admin/inbox for the AI to
use. Upload type ``admin_inbox`` (the signature endpoint, POLICY) puts them
under ``admin/inbox/<batch>/``; ``register`` records them once they are up;
the media helpers (``engine/media.py``) COPY them where they are used and
then delete these objects and mark the row used.

The inbox belongs to Goatza, not to a person: every allowed staff account
sees and uses every item. ``uploaded_by`` is only who put it there.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.admin_mcp.models import InboxItem
from services.storage import paths
from services.storage.factory import get_storage_service
from services.storage.metadata import MAX_POST_VIDEO_DURATION, clamp_dimensions, clamp_duration
from services.storage.r2 import public_url_for
from services.storage.validators import same_storage_folder

logger = logging.getLogger(__name__)

MB = 1024 * 1024

# The posts caps, as the admin_inbox POLICY entry has them.
IMAGE_TYPES = {"image/webp", "image/jpeg", "image/png"}
VIDEO_TYPES = {"video/mp4", "video/webm"}
IMAGE_MAX_BYTES = 5 * MB
VIDEO_MAX_BYTES = 80 * MB
THUMB_MAX_BYTES = 1 * MB
THUMB_EXTENSIONS = {"webp", "jpg", "jpeg", "png"}
MAX_ITEMS_PER_REQUEST = 10

LIST_LIMIT = 200
STATUSES = ("unused", "used", "all")

UNUSED_DAYS = 7
USED_DAYS = 30


class InboxError(Exception):
    """A refusal: ``message`` is shown, ``field`` names what was wrong."""

    def __init__(self, message, field="items"):
        super().__init__(message)
        self.message = message
        self.field = field


# ---------------------------------------------------------------------------
# The view of an item (the endpoint, list_inbox)
# ---------------------------------------------------------------------------


def used_for_url(item):
    if not item.used_for_type or not item.used_for_id:
        return None
    base = settings.FRONTEND_BASE_URL.rstrip("/")
    if item.used_for_type == InboxItem.UsedFor.RECRUITMENT:
        return f"{base}/r/{item.used_for_id}"
    if item.used_for_type == InboxItem.UsedFor.EXERCISE:
        return f"{base}/training/exercises/{item.used_for_id}"
    return None


def item_view(item) -> dict:
    """InboxItemView."""
    used_for = None
    if item.used_for_type:
        used_for = {
            "type": item.used_for_type,
            "id": item.used_for_id,
            "label": item.used_for_label,
            "url": used_for_url(item),
        }
    return {
        "id": str(item.pk),
        "short_id": item.short_id,
        "kind": item.kind,
        "url": item.url,
        "thumbnail_url": item.thumbnail_url,
        "width": item.width,
        "height": item.height,
        "duration": item.duration,
        "size_bytes": item.size_bytes,
        "content_type": item.content_type,
        "original_name": item.original_name,
        "note": item.note,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "used_at": item.used_at.isoformat() if item.used_at else None,
        "used_for": used_for,
    }


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def list_items(status="unused", limit=LIST_LIMIT):
    if status not in STATUSES:
        raise InboxError("status must be unused, used or all.", "status")
    qs = InboxItem.objects.all()
    if status == "unused":
        qs = qs.filter(used_at__isnull=True)
    elif status == "used":
        qs = qs.filter(used_at__isnull=False)
    limit = max(1, min(int(limit), LIST_LIMIT))
    return list(qs.order_by("-created_at", "-id")[:limit])


def get_item(item_id):
    try:
        return InboxItem.objects.get(pk=item_id)
    except (InboxItem.DoesNotExist, ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------


def _extension(key):
    name = key.rpartition("/")[2]
    return name.rpartition(".")[2].lower() if "." in name else ""


def _check_one(actor, raw, index):
    """A clean dict for one item, or InboxError naming it."""
    where = f"items[{index}]"
    if not isinstance(raw, dict):
        raise InboxError(f"{where}: must be an object.")
    key = raw.get("key")
    thumb_key = raw.get("thumbnail_key")
    kind = raw.get("kind")
    content_type = str(raw.get("content_type") or "").strip().lower()
    size_bytes = raw.get("size_bytes")

    if kind not in (InboxItem.Kind.IMAGE, InboxItem.Kind.VIDEO):
        raise InboxError(f"{where}: kind must be image or video.")
    if not paths.is_upload_key_for(actor, "admin_inbox", key) or paths.is_source_key(key):
        raise InboxError(f"{where}: that key is not an inbox upload.")
    if not paths.is_upload_key_for(actor, "admin_inbox", thumb_key) or paths.is_source_key(thumb_key):
        raise InboxError(f"{where}: that thumbnail key is not an inbox upload.")
    if thumb_key == key:
        raise InboxError(f"{where}: the thumbnail must be its own file.")
    # validate_thumbnail's pairing rule (it also wants a users/ or
    # organizations/ prefix, which an inbox key never has): same folder =
    # one presigned batch.
    if not same_storage_folder(key, thumb_key):
        raise InboxError(f"{where}: the thumbnail must belong to the same upload.")
    if _extension(thumb_key) not in THUMB_EXTENSIONS:
        raise InboxError(f"{where}: the thumbnail must be an image.")

    allowed, cap = (IMAGE_TYPES, IMAGE_MAX_BYTES) if kind == "image" else (VIDEO_TYPES, VIDEO_MAX_BYTES)
    if content_type not in allowed:
        raise InboxError(f"{where}: that file type can't go in the inbox.")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or not 0 < size_bytes <= cap:
        raise InboxError(f"{where}: size_bytes must be between 1 and {cap // MB} MB.")

    width, height = clamp_dimensions(raw.get("width"), raw.get("height"))
    duration = clamp_duration(raw.get("duration"), MAX_POST_VIDEO_DURATION) if kind == "video" else None
    original_name = str(raw.get("original_name") or "").strip()[:255]
    return {
        "key": key, "thumbnail_key": thumb_key, "kind": kind,
        "content_type": content_type, "size_bytes": size_bytes,
        "width": width, "height": height, "duration": duration,
        "original_name": original_name, "cap": cap,
    }


def _confirm_stored(clean, index):
    """head_object both objects; the real size must be within the cap."""
    where = f"items[{index}]"
    storage = get_storage_service()
    head = storage.head_object(clean["key"])
    if not head:
        raise InboxError(f"{where}: that file hasn't finished uploading.")
    real = head.get("size_bytes")
    if real is not None and real > clean["cap"]:
        raise InboxError(f"{where}: the file is larger than {clean['cap'] // MB} MB.")
    thumb = storage.head_object(clean["thumbnail_key"])
    if not thumb:
        raise InboxError(f"{where}: its thumbnail hasn't finished uploading.")
    thumb_size = thumb.get("size_bytes")
    if thumb_size is not None and thumb_size > THUMB_MAX_BYTES:
        raise InboxError(f"{where}: the thumbnail is larger than {THUMB_MAX_BYTES // MB} MB.")
    if real:
        clean["size_bytes"] = real


def register(user, actor, items):
    """
    Record uploaded inbox files. Idempotent on ``key``: an item already
    registered comes back as it is. Every item is checked before any is
    saved, so a request is all or nothing. Returns ``(items, created)``.
    """
    if not isinstance(items, list) or not items:
        raise InboxError("items must be a non-empty list.")
    if len(items) > MAX_ITEMS_PER_REQUEST:
        raise InboxError(f"Up to {MAX_ITEMS_PER_REQUEST} files at a time.")

    cleaned = [_check_one(actor, raw, index) for index, raw in enumerate(items)]
    keys = [c["key"] for c in cleaned]
    if len(set(keys)) != len(keys):
        raise InboxError("The same file is listed twice.")

    existing = {item.key: item for item in InboxItem.objects.filter(key__in=keys)}
    for index, clean in enumerate(cleaned):
        if clean["key"] not in existing:
            _confirm_stored(clean, index)

    out, created = [], 0
    with transaction.atomic():
        for clean in cleaned:
            item = existing.get(clean["key"])
            if item is None:
                try:
                    with transaction.atomic():
                        item = InboxItem.objects.create(
                            kind=clean["kind"],
                            key=clean["key"],
                            url=public_url_for(clean["key"]),
                            thumbnail_key=clean["thumbnail_key"],
                            thumbnail_url=public_url_for(clean["thumbnail_key"]),
                            content_type=clean["content_type"],
                            size_bytes=clean["size_bytes"],
                            width=clean["width"],
                            height=clean["height"],
                            duration=clean["duration"],
                            original_name=clean["original_name"],
                            uploaded_by=user,
                        )
                    created += 1
                except IntegrityError:
                    # A double submit registered it meanwhile.
                    item = InboxItem.objects.get(key=clean["key"])
            out.append(item)
    logger.info("admin_mcp | inbox: %s registered (%s new) by user %s", len(out), created, user.pk)
    return out, created


# ---------------------------------------------------------------------------
# Edit, delete
# ---------------------------------------------------------------------------


def update_note(item, note):
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise InboxError("note must be text.", "note")
    note = note.strip()
    if len(note) > 200:
        raise InboxError("A note can be at most 200 characters.", "note")
    item.note = note
    item.save(update_fields=["note"])
    return item


def delete_item(item):
    """An unused item: both objects, then the row."""
    if item.used_at is not None:
        raise InboxError("Already used.", "id")
    storage = get_storage_service()
    for key in (item.key, item.thumbnail_key):
        if key:
            storage.delete_file(key)
    item.delete()


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


def sweep(now=None, batch=500):
    """
    Unused items older than 7 days → their objects and rows deleted. Used
    rows older than 30 days (by ``used_at``) → rows deleted (their objects
    went when they were used). Returns counts. One item's failure is logged
    and skipped; its row stays, for the next run.
    """
    now = now or timezone.now()
    storage = get_storage_service()
    stale = list(
        InboxItem.objects.filter(used_at__isnull=True, created_at__lt=now - timedelta(days=UNUSED_DAYS))
        .order_by("created_at")[:batch]
    )
    deleted_unused = 0
    for item in stale:
        try:
            for key in (item.key, item.thumbnail_key):
                if key:
                    storage.delete_file(key)
        except Exception:
            logger.exception("admin_mcp | inbox sweep: couldn't delete the objects of %s", item.pk)
            continue
        # The row is deleted only if it is still unused: a run that used it
        # meanwhile has copied it already, and its own commit deletes these.
        deleted_unused += InboxItem.objects.filter(pk=item.pk, used_at__isnull=True).delete()[0]
    deleted_used, _ = InboxItem.objects.filter(
        used_at__isnull=False, used_at__lt=now - timedelta(days=USED_DAYS)
    ).delete()
    counts = {"unused_deleted": deleted_unused, "used_rows_deleted": deleted_used}
    logger.info("admin_mcp | inbox sweep: %s", counts)
    return counts
