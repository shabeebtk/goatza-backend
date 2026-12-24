"""
The `media` helpers: how the AI puts a photo or a clip on a trial or an
exercise. Available to run_script as ``media`` and used by post_trials.

THE RULES
- The destination key is built ONLY with ``services/storage/paths`` (the
  server picks the key), exactly where the app itself would put it: a trial's
  media in ``paths.build_folder(org actor, "recruitments", <new temp id>)``,
  an exercise's at ``paths.training_media_key``.
- The app's own validators run on the result (RecruitmentService's media
  checks; ExerciseMedia's full_clean).
- PREVIEW touches no storage at all: copies and uploads are planned and
  recorded, and a planned key counts as present for head_object (the
  recorder). An image link IS downloaded and decoded in a preview, so a bad
  link is reported before anyone commits.

COPY, THEN COMMIT — so a failure never leaves a broken link:
- the copies run first, while the run's transaction is still open;
- if the transaction then rolls back (an error, a refusal, a timeout), the
  copies are deleted (``ScriptContext.on_rollback``);
- on commit, the inbox objects are deleted (``enqueue(delete_keys)``, which
  waits for the commit) and the InboxItem rows are marked used.

An inbox item is named by its full UUID or its 8-character short_id.
"""

import ipaddress
import os
import shutil
import socket
import tempfile
import uuid
from urllib.parse import urljoin, urlsplit

import requests
from django.utils import timezone

from apps.admin_mcp.engine import recorder as recorder_module
from apps.admin_mcp.engine.script import GLOBAL_FACTORIES, EngineRefusal, current_context
from services.storage import paths
from services.storage.factory import get_storage_service
from services.storage.r2 import public_url_for

CACHE_CONTROL = "public, max-age=31536000, immutable"
MB = 1024 * 1024

# Downloading an image by link (image_url).
IMAGE_URL_MAX_BYTES = 15 * MB
IMAGE_URL_TIMEOUT = 10
IMAGE_URL_MAX_REDIRECTS = 3
USER_AGENT = "GoatzaAdminConnector/1.0"

# What a trial may carry (the recruitments upload POLICY).
TRIAL_MAX_IMAGES = 10
TRIAL_MAX_VIDEOS = 1

VIDEO_LINK_MESSAGE = "Upload videos to the inbox."


class MediaError(EngineRefusal):
    """A refusal the person should read as is."""


# ---------------------------------------------------------------------------
# The run's context
# ---------------------------------------------------------------------------


def _context():
    ctx = current_context()
    if ctx is None:
        raise RuntimeError("The media helpers run inside run_script or a write tool.")
    return ctx


def _copy(ctx, src_key, dst_key, *, size_bytes=None, content_type=""):
    if ctx.preview:
        ctx.recorder.plan_object(dst_key, size_bytes=size_bytes, content_type=content_type)
        ctx.recorder.record("storage", op="copy", src=src_key, dst=dst_key)
        return
    storage = get_storage_service()
    storage.copy_object(src_key, dst_key)
    ctx.on_rollback(lambda: get_storage_service().delete_file(dst_key))


def _upload(ctx, path, key, content_type):
    size = os.path.getsize(path)
    if ctx.preview:
        ctx.recorder.plan_object(key, size_bytes=size, content_type=content_type)
        ctx.recorder.record("storage", op="upload", key=key, content_type=content_type, size_bytes=size)
        return
    get_storage_service().upload_file(path, key, content_type, CACHE_CONTROL)
    ctx.on_rollback(lambda: get_storage_service().delete_file(key))


def _extension(key) -> str:
    name = key.rpartition("/")[2]
    return "." + name.rpartition(".")[2].lower() if "." in name else ""


# ---------------------------------------------------------------------------
# The inbox
# ---------------------------------------------------------------------------


def lookup_inbox_item(ref, *, lock=False):
    """The InboxItem ``ref`` names — a full UUID or its 8-character short_id
    — used or not. Raises MediaError when there is none (or a short_id
    matches two)."""
    from apps.admin_mcp.models import InboxItem

    text = str(ref or "").strip().lower()
    qs = InboxItem.objects.all()
    if lock:
        qs = qs.select_for_update()
    item = None
    try:
        item = qs.filter(pk=uuid.UUID(text)).first()
    except ValueError:
        if len(text) == 8 and all(c in "0123456789abcdef" for c in text):
            # The id's text form starts with its short_id (Postgres compares
            # ``id::text``).
            matches = list(qs.filter(id__startswith=text).order_by("id")[:2])
            if len(matches) > 1:
                raise MediaError(f"More than one inbox item starts with {text}: use the full id.")
            item = matches[0] if matches else None
    if item is None:
        raise MediaError(f"No inbox item {ref}.")
    return item


def find_inbox_item(ref, *, lock=True):
    """The UNUSED InboxItem ``ref`` names, locked for the rest of the run so
    two runs can't use one item."""
    item = lookup_inbox_item(ref, lock=lock)
    if item.used_at is not None:
        what = f" ({item.used_for_type}: {item.used_for_label})" if item.used_for_type else ""
        raise MediaError(f"Inbox item {item.short_id} is already used{what}.")
    return item


def _mark_used(items, *, used_for_type, used_for_id, label):
    """Mark the items used and delete their objects once the run commits."""
    from shared.tasks import delete_keys
    from utils.background_jobs import enqueue

    if not items:
        return
    now = timezone.now()
    keys = []
    for item in items:
        item.used_at = now
        item.used_for_type = used_for_type
        item.used_for_id = str(used_for_id)
        item.used_for_label = (label or "")[:255]
        item.save(update_fields=["used_at", "used_for_type", "used_for_id", "used_for_label"])
        keys += [item.key, item.thumbnail_key]
    # enqueue defers to the commit: in a preview (rolled back) it never runs.
    enqueue(delete_keys, ([k for k in keys if k],))


# ---------------------------------------------------------------------------
# Downloading an image by link
# ---------------------------------------------------------------------------


def _resolve_host(host):
    """Every address ``host`` resolves to."""
    return {info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}


def _check_public_https(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise MediaError(f"Only https image links can be used: {url}")
    try:
        addresses = _resolve_host(parts.hostname)
    except (OSError, UnicodeError):
        raise MediaError(f"Couldn't reach {parts.hostname}.") from None
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global:
            raise MediaError(f"That link points at a private address: {url}")


def _http_get(url):
    """One GET, no redirects followed (the caller checks each hop)."""
    return requests.get(
        url, stream=True, timeout=IMAGE_URL_TIMEOUT, allow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "image/*"},
    )


def _download_image(url, path):
    """Fetch ``url`` into ``path``: https, public addresses only (each
    redirect checked again), image/* only, at most 15 MB."""
    current = url
    for _ in range(IMAGE_URL_MAX_REDIRECTS + 1):
        _check_public_https(current)
        try:
            response = _http_get(current)
        except requests.RequestException as e:
            raise MediaError(f"Couldn't download {url}: {type(e).__name__}.") from None
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise MediaError(f"Couldn't download {url}: a redirect with no target.")
                current = urljoin(current, location)
                continue
            if response.status_code != 200:
                raise MediaError(f"Couldn't download {url}: HTTP {response.status_code}.")
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type.startswith("video/"):
                raise MediaError(VIDEO_LINK_MESSAGE)
            if not content_type.startswith("image/"):
                raise MediaError(f"That link is not an image ({content_type or 'no type'}): {url}")
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > IMAGE_URL_MAX_BYTES:
                raise MediaError(f"That image is larger than {IMAGE_URL_MAX_BYTES // MB} MB.")
            size = 0
            with open(path, "wb") as handle:
                for chunk in response.iter_content(64 * 1024):
                    size += len(chunk)
                    if size > IMAGE_URL_MAX_BYTES:
                        raise MediaError(f"That image is larger than {IMAGE_URL_MAX_BYTES // MB} MB.")
                    handle.write(chunk)
            if not size:
                raise MediaError(f"That link returned an empty file: {url}")
            return
        finally:
            response.close()
    raise MediaError(f"Couldn't download {url}: too many redirects.")


def _looks_like_video_link(url) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith((".mp4", ".mov", ".webm", ".m4v", ".mkv", ".avi", ".3gp"))


def _image_from_link(ctx, url, folder, upload_type):
    """Download, convert with the media worker's image pipeline (the same
    full image + 640px thumb it makes for posts), upload both into
    ``folder``. Returns the media dict fields."""
    from apps.media.processing.base import ProcessingError
    from apps.media.processing.image import process

    if not isinstance(url, str) or not url.strip():
        raise MediaError("image_url must be a link.")
    url = url.strip()
    if _looks_like_video_link(url):
        raise MediaError(VIDEO_LINK_MESSAGE)

    work_dir = tempfile.mkdtemp(prefix="admin-mcp-image-")
    try:
        source = os.path.join(work_dir, "source")
        # A read the preview needs too: lift the recorder for it.
        with recorder_module.passthrough():
            _download_image(url, source)
        try:
            processed = process(source, work_dir)
        except ProcessingError:
            raise MediaError(f"That image couldn't be read: {url}") from None
        key = f"{folder}/{paths.build_object_name(upload_type)}.jpg"
        thumb_key = f"{folder}/{paths.build_object_name(upload_type)}.jpg"
        _upload(ctx, processed.output_path, key, "image/jpeg")
        _upload(ctx, processed.thumbnail_path, thumb_key, "image/jpeg")
        if ctx.recorder is not None:
            ctx.recorder.record("downloads", url=url, size_bytes=processed.size_bytes)
        return {
            "media_type": "image",
            "key": key,
            "thumbnail_key": thumb_key,
            "duration": None,
            "width": processed.width,
            "height": processed.height,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Recruitments
# ---------------------------------------------------------------------------


def prepare_recruitment_media(items, *, actor, start_order=0):
    """
    Copy (or download) every item into a NEW batch folder of the org's
    recruitments and return ``(media, inbox_items)``: ``media`` is the list
    of dicts the create-recruitment payload's ``media`` takes (file_url,
    public_id, media_type, thumbnail_url, duration, order), in the order
    given; ``inbox_items`` are the InboxItem rows used, to mark with
    ``finish_recruitment_media`` once the trial exists.
    """
    ctx = _context()
    if not isinstance(items, (list, tuple)):
        raise MediaError("media must be a list of {inbox_id} or {image_url} items.")
    if not items:
        return [], []
    if not getattr(actor, "is_org", False):
        raise MediaError("Trial media needs an organization actor (actor_for_org).")

    folder = paths.build_folder(actor, "recruitments", paths.new_temp_id())
    media, used, seen = [], [], set()
    images = videos = 0
    for index, raw in enumerate(items):
        if not isinstance(raw, dict) or len([k for k in ("inbox_id", "image_url") if raw.get(k)]) != 1:
            raise MediaError(f"media[{index}]: give exactly one of inbox_id or image_url.")
        if raw.get("inbox_id"):
            item = find_inbox_item(raw["inbox_id"])
            if item.pk in seen:
                raise MediaError(f"media[{index}]: inbox item {item.short_id} is listed twice.")
            seen.add(item.pk)
            key = f"{folder}/{paths.build_object_name('recruitments')}{_extension(item.key)}"
            thumb_key = f"{folder}/{paths.build_object_name('recruitments')}{_extension(item.thumbnail_key)}"
            _copy(ctx, item.key, key, size_bytes=item.size_bytes, content_type=item.content_type)
            _copy(ctx, item.thumbnail_key, thumb_key)
            fields = {
                "media_type": item.kind, "key": key, "thumbnail_key": thumb_key,
                "duration": item.duration if item.kind == "video" else None,
            }
            used.append(item)
        else:
            fields = _image_from_link(ctx, raw["image_url"], folder, "recruitments")
        if fields["media_type"] == "video":
            videos += 1
        else:
            images += 1
        if images > TRIAL_MAX_IMAGES or videos > TRIAL_MAX_VIDEOS:
            raise MediaError(
                f"A trial can carry at most {TRIAL_MAX_IMAGES} photos and {TRIAL_MAX_VIDEOS} video."
            )
        entry = {
            "file_url": public_url_for(fields["key"]),
            "public_id": fields["key"],
            "media_type": fields["media_type"],
            "thumbnail_url": public_url_for(fields["thumbnail_key"]),
            "order": start_order + index,
        }
        if fields["duration"]:
            entry["duration"] = fields["duration"]
        media.append(entry)
    return media, used


def finish_recruitment_media(inbox_items, recruitment):
    _mark_used(
        inbox_items, used_for_type="recruitment",
        used_for_id=recruitment.pk, label=recruitment.title,
    )


def attach_to_recruitment(recruitment, items, *, actor):
    """
    Add photos / a clip to an existing trial. ``items``: ``[{"inbox_id": …} |
    {"image_url": "https://…"}]``. Returns the new RecruitmentMedia rows, in
    order, after any it already had (the lowest order is the cover).
    """
    from apps.recruitments.models import RecruitmentMedia
    from apps.recruitments.services.recruitment_service import RecruitmentService

    if getattr(actor, "organization", None) is None or actor.organization.pk != recruitment.organization_id:
        raise MediaError("Use actor_for_org(<the trial's organization>).")
    existing = list(recruitment.media.all())
    start = max((m.order for m in existing), default=-1) + 1
    media, used = prepare_recruitment_media(items, actor=actor, start_order=start)
    images = sum(1 for m in existing if m.media_type == "image") + sum(1 for m in media if m["media_type"] == "image")
    videos = sum(1 for m in existing if m.media_type == "video") + sum(1 for m in media if m["media_type"] == "video")
    if images > TRIAL_MAX_IMAGES or videos > TRIAL_MAX_VIDEOS:
        raise MediaError(f"A trial can carry at most {TRIAL_MAX_IMAGES} photos and {TRIAL_MAX_VIDEOS} video.")

    # The app's own checks: our storage, the extension, this org's prefix,
    # the thumb in the same folder.
    try:
        RecruitmentService._validate_media(actor, media)
    except Exception as e:  # DRF ValidationError
        raise MediaError(f"The copied media failed the app's checks: {e}") from None

    rows = []
    for entry in media:
        row = RecruitmentMedia(
            recruitment=recruitment,
            file_url=entry["file_url"],
            public_id=entry["public_id"],
            media_type=entry["media_type"],
            thumbnail_url=entry["thumbnail_url"],
            duration=entry.get("duration"),
            order=entry["order"],
        )
        row.save()
        rows.append(row)
    finish_recruitment_media(used, recruitment)
    return rows


# ---------------------------------------------------------------------------
# Exercises
# ---------------------------------------------------------------------------


def attach_to_exercise(exercise, inbox_id, *, label="", media=None):
    """
    An inbox video or image becomes a LIBRARY exercise's media, under
    ExerciseMediaService's rules (MP4 video ≤ 40 MB with its poster, image
    JPEG/PNG/WebP ≤ 5 MB; keys from ``paths.training_media_key``). A new
    ExerciseMedia row after the existing ones, or — with ``media=`` an
    existing video/image row of that kind — that row's file replaced, the old
    objects deleted after commit as the service does. Returns the row.
    """
    from apps.training.models import ExerciseMedia
    from apps.training.services.media_service import FILE, POSTER, RULES
    from shared.tasks import delete_keys
    from utils.background_jobs import enqueue

    ctx = _context()
    if exercise.owner_id is not None:
        raise MediaError("Only a library exercise takes uploaded media.")
    item = find_inbox_item(inbox_id)
    kind = item.kind
    types, max_bytes, words = RULES[(kind, FILE)]
    extension = types.get(item.content_type)
    if extension is None:
        raise MediaError(f"Inbox item {item.short_id}: wrong file type: {words}.")
    if item.size_bytes > max_bytes:
        raise MediaError(f"Inbox item {item.short_id} is too big: the limit is {max_bytes // MB} MB.")

    if media is not None:
        if media.exercise_id != exercise.pk or media.kind != kind:
            raise MediaError(f"media must be one of this exercise's {kind} rows.")
        row = media
    else:
        last = exercise.media.order_by("-order").values_list("order", flat=True).first()
        row = ExerciseMedia(exercise=exercise, kind=kind, label=label or "",
                            order=0 if last is None else last + 1)
    if label:
        row.label = label

    old_keys = [k for k in (row.file_key, row.poster_key) if k]
    key = paths.training_media_key(exercise.pk, extension)
    _copy(ctx, item.key, key, size_bytes=item.size_bytes, content_type=item.content_type)
    row.file_key = key
    row.file_url = public_url_for(key)
    row.size_bytes = item.size_bytes
    row.width = item.width
    row.height = item.height
    if kind == "video":
        poster_types = RULES[(kind, POSTER)][0]
        poster_ext = _extension(item.thumbnail_key).lstrip(".")
        if poster_ext == "jpeg":
            poster_ext = "jpg"
        if poster_ext not in poster_types.values():
            raise MediaError(f"Inbox item {item.short_id}: its poster is not JPEG, PNG or WebP.")
        poster_key = paths.training_media_key(exercise.pk, poster_ext)
        _copy(ctx, item.thumbnail_key, poster_key)
        row.poster_key = poster_key
        row.poster_url = public_url_for(poster_key)
        row.duration_seconds = item.duration
    else:
        row.poster_key = ""
        row.poster_url = ""
        row.duration_seconds = None
    row.save()
    stale = [k for k in old_keys if k not in (row.file_key, row.poster_key)]
    if stale:
        enqueue(delete_keys, (stale,))
    _mark_used([item], used_for_type="exercise", used_for_id=exercise.pk, label=exercise.name)
    return row


def set_exercise_animation(exercise, data=None, *, poster=None, label="", is_active=None):
    """
    A LIBRARY exercise's 3D animation: one row per label ("3D" when none is
    given), created or updated in place. ``data`` is the movement data
    (``apps/training/animation.py``; the model checks it), left out = kept.
    ``poster`` is an inbox image (JPEG/PNG/WebP ≤ 2 MB), left out = kept; the
    poster it replaces is deleted after commit. A new row starts switched OFF
    unless ``is_active=True``. Returns the row.
    """
    from apps.training.models import ExerciseMedia
    from apps.training.services.media_service import POSTER, RULES
    from shared.tasks import delete_keys
    from utils.background_jobs import enqueue

    ctx = _context()
    if exercise.owner_id is not None:
        raise MediaError("Only a library exercise takes a 3D animation.")
    kind = ExerciseMedia.Kind.ANIMATION
    label = label or ExerciseMedia.ANIMATION_LABEL
    row = exercise.media.filter(kind=kind, label=label).first()
    if row is None:
        if data is None:
            raise MediaError(f"This exercise has no animation called {label} yet: pass its data.")
        last = exercise.media.order_by("-order").values_list("order", flat=True).first()
        row = ExerciseMedia(exercise=exercise, kind=kind, label=label, is_active=False,
                            order=0 if last is None else last + 1)
    if data is not None:
        row.animation = data
    if is_active is not None:
        row.is_active = is_active

    item, old_key = None, row.poster_key
    if poster is not None:
        item = find_inbox_item(poster)
        types, max_bytes, words = RULES[(kind, POSTER)]
        extension = types.get(item.content_type)
        if item.kind != "image" or extension is None:
            raise MediaError(f"Inbox item {item.short_id}: wrong file type: {words}.")
        if item.size_bytes > max_bytes:
            raise MediaError(f"Inbox item {item.short_id} is too big: the limit is {max_bytes // MB} MB.")
        key = paths.training_media_key(exercise.pk, extension)
        _copy(ctx, item.key, key, size_bytes=item.size_bytes, content_type=item.content_type)
        row.poster_key = key
        row.poster_url = public_url_for(key)
        row.width = item.width
        row.height = item.height
    row.save()
    if item is not None:
        if old_key:
            enqueue(delete_keys, ([old_key],))
        _mark_used([item], used_for_type="exercise", used_for_id=exercise.pk, label=exercise.name)
    return row


# ---------------------------------------------------------------------------
# The script global
# ---------------------------------------------------------------------------


class MediaHelpers:
    """``media`` in run_script."""

    def __init__(self, ctx):
        self._ctx = ctx

    def attach_to_recruitment(self, recruitment, items, *, actor):
        return attach_to_recruitment(recruitment, items, actor=actor)

    def attach_to_exercise(self, exercise, inbox_id, *, label="", media=None):
        return attach_to_exercise(exercise, inbox_id, label=label, media=media)

    def set_exercise_animation(self, exercise, data=None, *, poster=None, label="", is_active=None):
        return set_exercise_animation(exercise, data, poster=poster, label=label, is_active=is_active)

    def inbox_item(self, ref):
        """The unused InboxItem ``ref`` names (full id or short_id)."""
        return find_inbox_item(ref, lock=False)

    def __repr__(self):
        return "<media: attach_to_recruitment, attach_to_exercise, set_exercise_animation, inbox_item>"


GLOBAL_FACTORIES["media"] = MediaHelpers
