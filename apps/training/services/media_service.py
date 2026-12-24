"""
ExerciseMediaService: uploads for library exercises, used by the Django admin
only (the founder adds the clips; players never upload here).

Unlike every player upload, these bytes DO pass through the app server: the
admin form posts the file, and it goes to R2 with
``get_storage_service().upload_file``. That is fine for an admin screen used a
few times a week, and it keeps presigned uploads out of the admin.

Keys come from ``services/storage/paths.training_media_key`` and are random
per upload, so a stale CDN copy can never be served under a new file. A
replaced object, and every object of a deleted row, is deleted AFTER COMMIT
with ``enqueue(delete_keys, ([key],))``.

Refusals are ValidationErrors with one sentence (the admin shows them).
"""

import os
import tempfile

from django.core.exceptions import ValidationError

from services.storage.factory import get_storage_service
from services.storage.paths import training_media_key
from services.storage.r2 import public_url_for
from shared.tasks import delete_keys
from utils.background_jobs import enqueue

MB = 1024 * 1024
CACHE_CONTROL = "public, max-age=31536000, immutable"

IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
VIDEO_TYPES = {"video/mp4": "mp4"}

FILE = "file"
POSTER = "poster"

# (media kind, role) → (allowed content types → extension, max bytes, words)
RULES = {
    ("video", FILE): (VIDEO_TYPES, 40 * MB, "a video must be MP4"),
    ("image", FILE): (IMAGE_TYPES, 5 * MB, "an image must be JPEG, PNG or WebP"),
    ("video", POSTER): (IMAGE_TYPES, 2 * MB, "a poster must be JPEG, PNG or WebP"),
    ("animation", POSTER): (IMAGE_TYPES, 2 * MB, "a poster must be JPEG, PNG or WebP"),
}


def _human(size):
    return f"{size // MB} MB"


class ExerciseMediaService:

    @staticmethod
    def validate(kind, uploaded_file, *, role):
        """The extension the file will get, or a ValidationError sentence."""
        rule = RULES.get((kind, role))
        if rule is None:
            if role == POSTER:
                raise ValidationError("Only a video or a 3D animation has a poster.")
            if kind == "animation":
                raise ValidationError("A 3D animation has no uploaded file: paste its movement data.")
            raise ValidationError("A YouTube row has no uploaded file.")

        types, max_bytes, words = rule
        content_type = (getattr(uploaded_file, "content_type", "") or "").lower()
        extension = types.get(content_type)
        if extension is None:
            raise ValidationError(f"Wrong file type: {words}.")
        if uploaded_file.size > max_bytes:
            raise ValidationError(
                f"That file is too big: the limit is {_human(max_bytes)}."
            )
        return extension, content_type

    @staticmethod
    def attach_file(media, uploaded_file, *, role, save=True):
        """
        Upload ``uploaded_file`` as the media row's file (``role="file"``) or
        its poster (``role="poster"``) and point the row at it. The object it
        replaces is deleted after commit.
        """
        extension, content_type = ExerciseMediaService.validate(
            media.kind, uploaded_file, role=role
        )
        key = training_media_key(media.exercise_id, extension)

        path = getattr(uploaded_file, "temporary_file_path", None)
        temp_path = None
        try:
            if callable(path):
                local = path()
            else:
                # delete=False: on Windows a NamedTemporaryFile can't be
                # opened a second time while it is still open.
                handle = tempfile.NamedTemporaryFile(delete=False, suffix=f".{extension}")
                temp_path = handle.name
                with handle:
                    for chunk in uploaded_file.chunks():
                        handle.write(chunk)
                local = temp_path
            get_storage_service().upload_file(local, key, content_type, CACHE_CONTROL)
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

        if role == FILE:
            old = media.file_key
            media.file_key = key
            media.file_url = public_url_for(key)
            media.size_bytes = uploaded_file.size
        else:
            old = media.poster_key
            media.poster_key = key
            media.poster_url = public_url_for(key)

        pending = set(getattr(media, "_pending_upload", ()))
        pending.discard(role)
        media._pending_upload = pending

        if save:
            media.save()

        if old and old != key:
            enqueue(delete_keys, ([old],))
        return media

    @staticmethod
    def delete_objects(media):
        """Every object a media row holds, deleted after commit."""
        keys = [key for key in (media.file_key, media.poster_key) if key]
        if keys:
            enqueue(delete_keys, (keys,))
