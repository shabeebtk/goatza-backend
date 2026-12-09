from django.conf import settings

from core.views.base_views import BaseAPIView
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from utils.response import response_data
from utils.errors import error_body
from services.storage.factory import get_storage_service
from services.storage.paths import TEMP_BATCH_TYPES, is_canonical_uuid
from apps.media.constants import (
    KIND_VIDEO,
    SERVER_PROCESSING_UNAVAILABLE,
    SERVER_PROCESSING_UNAVAILABLE_MESSAGE,
    SOURCE_UPLOAD_TYPES,
    source_kind,
)
from apps.media.selectors.capability_selectors import server_processing_available
from apps.admin_mcp.permissions import can_use_admin_mcp
from apps.matches.services.match_services import MatchService
from apps.organization.models import Organization
from apps.organization.services.organization_member_service import OrganizationMemberService
from utils.validations import is_valid_uuid


# ---------------------------------------------------------------
# UPLOAD POLICY  (POST / R2 path only)
# ---------------------------------------------------------------
# What the client is allowed to ask for, per upload type, as data. The POST
# handler is a generic walk over this dict — a new media type is an entry here
# and a folder in services/storage/paths.py, and nothing else.
#
# This is enforced server-side because it decides what gets SIGNED: a presigned
# PUT is bound to one key and one content type, so anything this dict lets
# through is something the browser can then push straight into the bucket
# without the app server ever seeing the bytes. The client mirrors these limits
# for UX only.

MB = 1024 * 1024

# A READY file is normalised client-side before upload, so the accepted set is
# narrow on purpose. No image/gif, no video/quicktime: the client emits webp/
# jpeg/png and mp4/webm, and storage keeps exactly what it is handed.
#
# The one exception is the `source` kind — the ORIGINAL, uploaded when the
# browser could not convert it, for the media worker to convert instead
# (apps/media). Its much wider type set and its own size caps live in
# apps/media/constants.py and settings; see source_file_refusal below.
IMAGE_CONTENT_TYPES = {"image/webp", "image/jpeg", "image/png"}
VIDEO_CONTENT_TYPES = {"video/mp4", "video/webm"}

FILE_KINDS = {"image", "video", "thumb", "source"}

# A thumb is a poster frame / preview — an image, and a small one. Nothing
# derives one server-side; the client captures it while encoding the video.
THUMB_MAX_BYTES = 1 * MB

# Belt-and-braces ceiling on the request itself, independent of type. The
# largest legitimate batch is a recruitment: 10 images + a video, each with its
# own thumb, and recruitments are the one type that allows both at once.
MAX_FILES_PER_REQUEST = 22

POLICY = {
    # ---- single fixed-slot images (replace themselves on re-upload) ----
    "profile": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    "cover": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    "organization_logo": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    "organization_cover": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },

    # ---- single per-row images ----
    "achievements": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    "matches": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    # A squad's photo (apps/squads). Org only. A random name per upload, not a
    # fixed slot: one org has many squads, so one photo must never overwrite
    # another's. Attaching it checks the key sits in this org's squads folder.
    "squads": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },
    # A photo on the org's page (apps/orgpages): a facility photo, or the
    # photo of a coach who is not on Goatza. Org only, exactly like "squads":
    # a random name per upload under organizations/<org_id>/page/, and
    # attaching checks the key sits in that folder.
    "org_page": {
        "images": {"min": 1, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },

    # ---- batches ----
    # A post is a gallery of up to 10 images OR one video — never both, which is
    # what `exclusive` says. Image thumbs are optional here (a heavy image can
    # ship a cheap preview for the feed).
    "posts": {
        "images": {"min": 0, "max": 10, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 1, "max_bytes": 80 * MB},
        "exclusive": True,
        "image_thumbs": True,
    },
    # A recruitment post can carry a gallery AND a video (a pitch clip next to
    # facility photos), so no `exclusive`. Image thumbs are allowed for the same
    # reason posts allow them, and because the rest of the stack already
    # depends on them: CreateRecruitmentModal uploads [image, thumb, …] pairs,
    # RecruitmentService.validate_thumbnail checks each one against its
    # parent's folder, and RecruitmentMedia.thumbnail_url is what the card and
    # the list serializer render. With this False, every recruitment image
    # upload was refused with "A thumbnail must accompany the file it belongs
    # to" — the policy was the only part of the chain that said no.
    "recruitments": {
        "images": {"min": 0, "max": 10, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 1, "max_bytes": 80 * MB},
        "exclusive": False,
        "image_thumbs": True,
    },

    # ---- video-only ----
    # Tighter than a post video: a highlight is a <=90s clip (HighlightService.
    # MAX_DURATION_SECONDS), so 40 MB is generous for a client-encoded one.
    "highlights": {
        "images": {"min": 0, "max": 0, "max_bytes": 0},
        "video": {"min": 1, "max": 1, "max_bytes": 40 * MB},
        "exclusive": False,
        "image_thumbs": False,
    },

    # ---- chat ----
    # One attachment per message, image or video. A video's thumb is mandatory
    # (the bubble renders the poster before playback); an image's is optional.
    "chat": {
        "images": {"min": 0, "max": 1, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 1, "max_bytes": 80 * MB},
        "exclusive": True,
        "image_thumbs": True,
    },

    # ---- support ----
    # Screenshots on a "report a problem" submission. No thumbs: a bug
    # screenshot is opened once, by a human, in the Django admin — it never
    # renders in a feed, so there is nothing for a preview to make faster, and
    # a second signed PUT per file would buy nothing.
    #
    # Three is a ceiling on EVIDENCE, not a gallery limit. Past three shots of
    # the same broken screen the extra ones stop adding anything a fix depends
    # on.
    #
    # Deliberately absent from USER_ONLY_TYPES and ORG_ONLY_TYPES below: either
    # actor can hit a bug, and a club that cannot attach a screenshot files a
    # worse report.
    "support": {
        "images": {"min": 1, "max": 3, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 0, "max_bytes": 0},
        "exclusive": False,
        "image_thumbs": False,
    },

    # ---- the admin connector's media inbox (apps/admin_mcp) ----
    # Staff upload photos and clips from the /admin/inbox page; the AI then
    # copies them into a trial or an exercise. A batch of up to 10 files,
    # images and videos mixed, at the posts caps — and EVERY file ships its
    # own thumb (a 640px WebP for an image, the poster frame for a video):
    # the AI looks at the inbox through those thumbs. No `source` kind: an
    # original the browser could not convert has no job to wait on here.
    # Who may sign is resolve_upload_actor (can_use_admin_mcp, as a person).
    "admin_inbox": {
        "images": {"min": 0, "max": 10, "max_bytes": 5 * MB},
        "video": {"min": 0, "max": 10, "max_bytes": 80 * MB},
        "exclusive": False,
        "image_thumbs": True,
        "max_items": 10,
        "thumb_per_file": True,
        "sources": False,
    },
}

# Actor restrictions, shared with the GET handler's guards below. An achievement
# or a match belongs to a person; a recruitment or a squad belongs to an org.
USER_ONLY_TYPES = {
    "profile", "cover", "achievements", "matches", "highlights", "admin_inbox",
}
ORG_ONLY_TYPES = {
    "organization_logo", "organization_cover", "recruitments", "squads",
    "org_page",
}


def upload_error(message, field="non_field_errors", status_code=400,
                 code=None):
    """
    The one refusal shape every upload endpoint answers with. `code`, when
    given, rides beside `errors` for a client to branch on.
    """
    data = error_body(message, field)
    if code:
        data["code"] = code

    return response_data(
        success=False,
        message=message,
        error=message,
        status_code=status_code,
        data=data
    )


def source_file_refusal(upload_type, content_type, size_bytes):
    """
    Why a `source` file is refused for `upload_type`, or None.

    Shared by the signature endpoint and multipart create, so the two cannot
    disagree about what an original may be. Returns ``(message, field)`` or,
    when processing is off, ``(message, field, 400, code)`` — both shapes
    ``upload_error(*refusal)`` takes.

    The caps are the SOURCE caps (settings.MEDIA_SOURCE_MAX_*), not POLICY's
    ready-file ones: a raw iPhone clip is several times its encoded size, and
    the point of a source is that the browser could not shrink it.
    """
    # Signing an original nobody can convert would let the user spend a
    # 300 MB upload on a file that is refused at POST /media/jobs.
    if upload_type not in SOURCE_UPLOAD_TYPES \
            or not server_processing_available():
        return (
            SERVER_PROCESSING_UNAVAILABLE_MESSAGE, "files", 400,
            SERVER_PROCESSING_UNAVAILABLE,
        )

    kind = source_kind(content_type)
    if kind is None:
        return ("Invalid file type", "content_type")

    # bool is an int subclass — True would otherwise sail through.
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) \
            or size_bytes <= 0:
        return ("Invalid file size", "size_bytes")

    policy = POLICY[upload_type]

    if kind == KIND_VIDEO:
        if policy["video"]["max"] == 0:
            return ("Videos are not allowed for this upload type", "files")
        if size_bytes > settings.MEDIA_SOURCE_MAX_VIDEO_BYTES:
            return (
                f"Video is larger than "
                f"{settings.MEDIA_SOURCE_MAX_VIDEO_BYTES // MB}MB",
                "size_bytes"
            )
    else:
        # Highlights: video only, so a photo original is refused like a photo.
        if policy["images"]["max"] == 0:
            return ("Images are not allowed for this upload type", "files")
        if size_bytes > settings.MEDIA_SOURCE_MAX_IMAGE_BYTES:
            return (
                f"Image is larger than "
                f"{settings.MEDIA_SOURCE_MAX_IMAGE_BYTES // MB}MB",
                "size_bytes"
            )

    return None


def resolve_upload_actor(request, actor, upload_type, org_id):
    """
    Who an upload is signed for, or why it is refused.

    Returns ``(actor, None)`` or ``(None, (message, field, status_code))`` —
    the same "first violation" shape ``_validate_files`` returns, so a caller
    answers with ``upload_error(*refusal)``.

    Shared with the multipart endpoints on purpose: a multipart part URL
    writes into the bucket exactly like a presigned PUT does, so the two must
    never drift on who may write where.

    ``org_id`` lets a user acting personally upload for an org they belong to
    (it mirrors the old ``org_id`` query param); ``actor`` is ``request.actor``
    and is switched to that org in place. ``upload_type=None`` — multipart
    complete/abort, which name no type — skips the per-type actor rules.
    """
    if org_id:  # for user want to access org directly
        # A malformed id would reach the lookup and raise Django's
        # ValidationError — an HTML 500 where no try surrounds the call
        # (GET /media/jobs/<id>?org_id=). Same answer as a non-member.
        if not is_valid_uuid(org_id):
            return None, (
                "You are not a member of this organization", "org_id", 400
            )

        try:
            org = Organization.objects.select_related("profile").get(id=org_id)
        except Organization.DoesNotExist:
            return None, ("Organization not found", "org_id", 404)

        if not OrganizationMemberService.is_organization_member(
            org, request.user
        ):
            return None, (
                "You are not a member of this organization", "org_id", 400
            )

        actor.organization = org
        actor.actor_type = "organization"

    # The admin inbox exists only for people who may use the admin
    # connector; to anyone else it answers exactly like a type that does not
    # exist.
    if upload_type == "admin_inbox" and not can_use_admin_mcp(request.user):
        return None, ("Invalid upload type", "type", 400)

    # -----------------------------------
    # Prevent wrong actor usage
    # -----------------------------------
    if upload_type in USER_ONLY_TYPES and not actor.is_user:
        return None, (
            "Switch to your personal account for this upload", "type", 403
        )

    # The match photo slot is part of the diary, so it has the diary's gate. The
    # check above only knows person from org, and a coach is a person too.
    if upload_type == "matches":
        try:
            MatchService.require_player(actor)
        except PermissionDenied as exc:
            return None, (str(exc.detail), "type", 403)

    if upload_type in ORG_ONLY_TYPES and not actor.is_org:
        return None, (
            "Switch to your organization account for this upload", "type", 403
        )

    return actor, None


class GetUploadConfigAPIView(BaseAPIView):
    """
    Uses request.actor

    Headers:
    X-Actor-Type: user | organization
    X-Actor-Id: <org_id>   (required when organization)

    POST → presigned PUTs, one per declared file
    """

    def post(self, request):
        """
        Body:
        {
            "type": "posts",
            "org_id": "<uuid>",              # only when acting for an org type
            "temp_post_id": "<uuid>",        # optional, posts/recruitments only
            "files": [
                {"content_type": "image/webp", "size_bytes": 812345, "kind": "image"}
            ]
        }

        Responds with one presigned PUT per file, IN REQUEST ORDER — the client
        pairs uploads back to its picked files (and a video to its thumb) by
        position.

        `kind` is image | video | thumb | source. A `source` is an ORIGINAL the
        browser could not convert, signed as `<uuid>.src.<ext>` for the media
        worker (POST /media/jobs). It counts as the image or video it is, so
        every count/exclusive/min rule holds unchanged, and it needs no thumb —
        the worker makes one. posts/recruitments/chat/highlights only, and only
        while server processing is available; otherwise 400 on `files` with
        code `server_processing_unavailable`.

        `temp_post_id` exists for RE-SIGNING an in-flight batch: a client whose
        URLs expired, or were answered 403, part-way through a post asks again
        for the files it has not uploaded yet, naming the batch it already
        has, and the new keys land in that same folder — so a video and its
        poster, or an image and its thumb, still share a folder when the pair
        straddles the two requests. Honoured for TEMP_BATCH_TYPES only and
        ignored for every other type; it must be a canonical lowercase UUID.

        It is safe to accept because the folder is always built under the
        CALLER's own prefix (users/<their id>/… or an org they are a member
        of): a client can only ever name one of its own batches. The worst a
        made-up id does is add objects to one of the user's own earlier
        batches, which they could already upload into with a fresh request.
        """
        try:
            body = request.data if isinstance(request.data, dict) else {}

            upload_type = body.get("type")
            org_id = body.get("org_id")
            files = body.get("files")
            temp_post_id = body.get("temp_post_id")

            if upload_type not in POLICY:
                return upload_error("Invalid upload type", "type")

            # -----------------------------------
            # File policy (counts, kinds, sizes, pairing)
            # -----------------------------------
            error = self._validate_files(
                POLICY[upload_type], files, upload_type=upload_type
            )
            if error:
                return upload_error(*error)

            # -----------------------------------
            # Re-signing into an in-flight batch
            # -----------------------------------
            temp_id = None
            if upload_type in TEMP_BATCH_TYPES and temp_post_id is not None:
                if not is_canonical_uuid(temp_post_id):
                    return upload_error("Invalid temp_post_id", "temp_post_id")
                temp_id = temp_post_id

            actor, refusal = resolve_upload_actor(
                request, self.actor, upload_type, org_id
            )
            if refusal:
                return upload_error(*refusal)

            storage = get_storage_service()

            config = storage.get_upload_config(
                actor=actor,
                upload_type=upload_type,
                files=files,
                temp_id=temp_id
            )

            return response_data(
                success=True,
                data=config
            )

        except ValueError as ve:
            msg = str(ve) or "Invalid upload request"
            return response_data(
                success=False,
                message=msg,
                error=msg,
                status_code=400,
                data=error_body(msg)
            )

        except Exception as e:
            return response_data(
                success=False,
                message="Failed to generate upload config",
                status_code=500,
                error=str(e)
            )

    # -----------------------------------------------------------
    # policy enforcement
    # -----------------------------------------------------------
    def _validate_files(self, policy, files, upload_type=None):
        """
        Walk `files` against one POLICY entry.

        Returns None when the request is legal, or (message, field) for the
        first violation — (message, field, status, code) for a source refused
        because processing is off — and the caller turns that into the
        standard error body.
        """
        if not isinstance(files, list) or not files:
            return ("Provide at least one file", "files")

        if len(files) > MAX_FILES_PER_REQUEST:
            return (
                f"Too many files (max {MAX_FILES_PER_REQUEST} per request)",
                "files"
            )

        images = policy["images"]
        video = policy["video"]

        # image/video counts include sources (a video source IS the post's
        # one video); the ready_* counts do not, and only they pair with
        # thumbs — a source's thumb is made by the worker.
        image_count = 0
        video_count = 0
        ready_image_count = 0
        ready_video_count = 0
        thumb_count = 0

        for file in files:
            if not isinstance(file, dict):
                return ("Invalid file entry", "files")

            kind = file.get("kind")
            content_type = file.get("content_type")
            size_bytes = file.get("size_bytes")

            if kind not in FILE_KINDS:
                return ("Invalid file kind", "kind")

            # bool is an int subclass — True would otherwise sail through.
            if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) \
                    or size_bytes <= 0:
                return ("Invalid file size", "size_bytes")

            if kind == "source" and not policy.get("sources", True):
                return ("Invalid file kind", "kind")

            if kind == "source":
                refusal = source_file_refusal(
                    upload_type, content_type, size_bytes
                )
                if refusal:
                    return refusal
                if source_kind(content_type) == KIND_VIDEO:
                    video_count += 1
                else:
                    image_count += 1
                continue

            if kind == "video":
                if content_type not in VIDEO_CONTENT_TYPES:
                    return ("Invalid file type", "content_type")
                # Before the size check: on an image-only type max_bytes is 0,
                # and "larger than 0MB" tells the client nothing.
                if video["max"] == 0:
                    return (
                        "Videos are not allowed for this upload type",
                        "files"
                    )
                if size_bytes > video["max_bytes"]:
                    return (
                        f"Video is larger than "
                        f"{video['max_bytes'] // MB}MB",
                        "size_bytes"
                    )
                video_count += 1
                ready_video_count += 1

            else:  # image | thumb
                if content_type not in IMAGE_CONTENT_TYPES:
                    return ("Invalid file type", "content_type")

                if kind == "thumb":
                    if size_bytes > THUMB_MAX_BYTES:
                        return (
                            f"Thumbnail is larger than "
                            f"{THUMB_MAX_BYTES // MB}MB",
                            "size_bytes"
                        )
                    thumb_count += 1
                else:
                    # A thumb is still allowed on a video-only type (highlights)
                    # — this only rejects a standalone image there.
                    if images["max"] == 0:
                        return (
                            "Images are not allowed for this upload type",
                            "files"
                        )
                    if size_bytes > images["max_bytes"]:
                        return (
                            f"Image is larger than "
                            f"{images['max_bytes'] // MB}MB",
                            "size_bytes"
                        )
                    image_count += 1
                    ready_image_count += 1

        # -----------------------------------
        # counts
        # -----------------------------------
        if policy["exclusive"] and image_count and video_count:
            return ("Send images or a video, not both", "files")

        if image_count > images["max"]:
            # The multi-image cap is 10, so this reproduces the GET handler's
            # "Invalid count (1-10 allowed)" verbatim for posts/recruitments.
            if images["max"] == 1:
                return ("Only one image per upload", "files")
            return (f"Invalid count (1-{images['max']} allowed)", "files")

        if video_count > video["max"]:
            return ("Only one video per upload", "files")

        if not image_count and not video_count:
            return ("Provide at least one file", "files")

        max_items = policy.get("max_items")
        if max_items and image_count + video_count > max_items:
            return (f"Up to {max_items} files per upload", "files")

        if image_count < images["min"]:
            return ("Exactly one image is required", "files")

        if video_count < video["min"]:
            return ("Exactly one video is required", "files")

        # -----------------------------------
        # pairing
        # -----------------------------------
        # A ready video always ships its poster frame — the browser made the
        # file, so nothing else will. A thumb with no parent in the same
        # request is a stray: it would be signed into the folder and then
        # never referenced. Sources are left out of both counts: the worker
        # makes their thumbnails, so a thumb sent beside one is a stray too.
        if policy.get("thumb_per_file"):
            if thumb_count != ready_image_count + ready_video_count:
                return ("Every file needs exactly one thumbnail", "files")
        elif ready_video_count:
            if thumb_count != 1:
                return (
                    "A video upload requires exactly one thumbnail",
                    "files"
                )
        elif thumb_count:
            if not policy["image_thumbs"] or thumb_count > ready_image_count:
                return (
                    "A thumbnail must accompany the file it belongs to",
                    "files"
                )

        return None
