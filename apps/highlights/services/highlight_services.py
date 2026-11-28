"""
Write path for player highlights (HIGHLIGHTS_SPEC.md §1, §2).

Views stay thin: they pass ``request.actor`` and the raw payload straight in and
every rule is applied here — players only, as many active clips as the player's
plan allows (apps.billing; 10 today) and never more than 30, at most 90 seconds
per clip, ownership on edit/reorder/delete.

The spec sketches these as ``create_highlight(user, ...)``, but the first
argument is the resolved ``core.actor.Actor``, not a User: "players only" is not
just a role check, it also means *acting as themselves*, and only the actor
knows whether the request was made through an organization.

Failures raise DRF exceptions, so the message reaches the client unchanged:

  * PermissionDenied (403) — you may not do this at all (not a player, acting
    as an org, not your highlight)
  * NotFound (404)         — no such live highlight
  * ValidationError (400)  — everything else (cap reached, clip too long, not a
    video, not your post, malformed reorder)
  * PlanLimitReached (403) — the player's PLAN is what says no more clips
"""

import uuid

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.highlights.models import Highlight, HighlightView
from apps.highlights.selectors.highlight_selectors import is_recruiter
from apps.media.constants import JOB_ALREADY_USED_MESSAGE
from apps.media.models import MediaJob
from apps.media.services.media_job_service import MediaJobService
from apps.posts.models import Post, PostMedia
from services.storage.metadata import MAX_HIGHLIGHT_DURATION, clamp_duration
from services.storage.validators import (
    allowed_video_extensions,
    validate_media,
    validate_thumbnail,
)
from utils.validations import is_valid_uuid


class HighlightService:

    # Product caps (§1). Enforced here, not in the serializer, so the shell and
    # any future internal caller get the same rules as the API.
    #
    # The clip cap is a CEILING: no plan goes past it. What a player actually
    # gets is the plan's number under it (person.highlights in apps.billing),
    # which is 10 for everyone while plans are off.
    HARD_MAX_HIGHLIGHTS = 30
    MAX_DURATION_SECONDS = 90

    # =================================================================
    # GUARDS
    # =================================================================

    @staticmethod
    def require_player(actor) -> User:
        """
        The single write gate. Returns the owning user, or raises
        PermissionDenied (→ 403) when the actor may not manage highlights:
        signed out, acting as an organization, or a non-player role.

        Public because the write views call it *before* validating the body:
        someone who may not write at all should get 403, not a critique of a
        payload that was never going to be accepted. Every write here calls it
        again anyway, so the rule still lives in exactly one place.
        """
        if actor is None:
            raise PermissionDenied(
                "You must be signed in to manage highlights."
            )

        if actor.is_org:
            raise PermissionDenied(
                "Organizations do not have highlights. Switch to your "
                "personal account to manage yours."
            )

        user = actor.user if actor.is_user else None

        if user is None:
            raise PermissionDenied(
                "You must be signed in to manage highlights."
            )

        if user.role != User.Role.PLAYER:
            raise PermissionDenied(
                f"Only players can manage highlights. Your account role is "
                f"{user.get_role_display().lower()}."
            )

        return user

    @staticmethod
    def _get_owned_highlight(user, highlight_id) -> Highlight:
        """
        Load one live highlight and prove it belongs to ``user``. Deleted clips
        read as gone (404); someone else's reads as forbidden (403).
        """
        if not is_valid_uuid(highlight_id):
            raise ValidationError(f"'{highlight_id}' is not a valid highlight id.")

        highlight = Highlight.objects.filter(
            id=highlight_id,
            is_deleted=False
        ).first()

        if highlight is None:
            raise NotFound("Highlight not found.")

        if highlight.user_id != user.id:
            raise PermissionDenied(
                "You can only manage your own highlights."
            )

        return highlight

    @staticmethod
    def _require_room(user, live):
        """
        Room for one more clip when the player has ``live``, or the refusal.

        A player whose PLAN is full gets PlanLimitReached; one at the cap that
        applies to everybody gets the sentence it has always been. Nothing is
        ever removed: a player over the number keeps every clip.
        """
        account = entitlements.account_for_user(user)
        refused = entitlements.check_limit(
            account,
            FeatureKey.PERSON_HIGHLIGHTS,
            live,
            ceiling=HighlightService.HARD_MAX_HIGHLIGHTS,
        )
        if refused == entitlements.CEILING:
            limit = entitlements.effective_limit(
                account,
                FeatureKey.PERSON_HIGHLIGHTS,
                ceiling=HighlightService.HARD_MAX_HIGHLIGHTS,
            )
            raise ValidationError(
                f"You already have {limit} "
                f"highlights. Delete one to add another."
            )

    # =================================================================
    # FIELD CLEANING
    # =================================================================

    @staticmethod
    def _clean_title(value) -> str:
        """Trim the caption and hold it to the column width."""
        title = (value or "").strip()
        max_length = Highlight._meta.get_field("title").max_length

        if len(title) > max_length:
            raise ValidationError(
                f"Title cannot be longer than {max_length} characters."
            )

        return title

    @staticmethod
    def _clean_visibility(value) -> str:
        """Reject anything outside the three documented levels (§1)."""
        if value not in Highlight.Visibility.values:
            raise ValidationError(
                "Visibility must be one of: "
                + ", ".join(Highlight.Visibility.values)
                + "."
            )

        return value

    @staticmethod
    def _clean_optional_int(value, label: str):
        """Client metadata (duration/width/height) — absent is fine, junk is not."""
        if value is None or value == "":
            return None

        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValidationError(f"{label} must be a whole number.")

        if number < 0:
            raise ValidationError(f"{label} cannot be negative.")

        return number

    # =================================================================
    # CREATE
    # =================================================================

    @staticmethod
    def _direct_fields(user, payload: dict) -> dict:
        """Media fields for a direct upload — straight from the client's upload."""
        file_url = (payload.get("file_url") or "").strip()
        public_id = (payload.get("public_id") or "").strip()
        thumbnail_url = (payload.get("thumbnail_url") or "").strip()

        if not file_url:
            raise ValidationError("The uploaded video URL (file_url) is required.")

        if not public_id:
            raise ValidationError("The uploaded video id (public_id) is required.")

        max_public_id = Highlight._meta.get_field("public_id").max_length
        if len(public_id) > max_public_id:
            raise ValidationError(
                f"The uploaded video id (public_id) cannot be longer than "
                f"{max_public_id} characters."
            )

        # A poster frame is no longer derived server-side, so the client sends
        # one — and it is required, because the rail is a grid of posters and a
        # clip without one renders as a black tile.
        if not thumbnail_url:
            raise ValidationError(
                "The video thumbnail (thumbnail_url) is required."
            )

        # Prove both files are ours, under THIS player's own prefix, and that
        # the poster came out of the same upload as the clip.
        try:
            validate_media(
                user,
                file_url,
                public_id,
                allowed_extensions=allowed_video_extensions(),
            )
            validate_thumbnail(
                user,
                thumbnail_url,
                parent_key=public_id,
            )
        except ValueError as exc:
            raise ValidationError(f"Highlight video: {exc}")

        return {
            "file_url": file_url,
            "public_id": public_id,
            "thumbnail_url": thumbnail_url,
            # Client-reported and cosmetic (the duration badge), so an
            # out-of-range value is dropped to NULL rather than rejected. The
            # 90s cap is still hard on the PROMOTE path, where the duration is
            # one we stored ourselves — see create_highlight.
            "duration": clamp_duration(
                HighlightService._clean_optional_int(
                    payload.get("duration"), "Duration"
                ),
                MAX_HIGHLIGHT_DURATION,
            ),
            "width": HighlightService._clean_optional_int(
                payload.get("width"), "Width"
            ),
            "height": HighlightService._clean_optional_int(
                payload.get("height"), "Height"
            ),
        }

    @staticmethod
    def _promote_fields(user, source_media_id) -> tuple[dict, Post]:
        """
        Media fields promoted from one of the player's own video posts.

        The values are **copied** out of PostMedia rather than referenced, so
        the clip keeps playing after the post is deleted (§1) — ``source_post``
        is attribution only and goes null with the post.
        """
        if not is_valid_uuid(source_media_id):
            raise ValidationError(
                f"'{source_media_id}' is not a valid post media id."
            )

        media = (
            PostMedia.objects
            .select_related("post")
            .filter(id=source_media_id)
            .first()
        )

        # A bad id in the body of a create is a 400, not a missing endpoint.
        if media is None:
            raise ValidationError("That post media no longer exists.")

        # Ownership first: never disclose anything about someone else's post.
        if media.post.author_user_id != user.id:
            raise ValidationError(
                "You can only add media from your own posts."
            )

        if media.post.is_deleted:
            raise ValidationError("That post has been deleted.")

        if media.media_type != PostMedia.MediaType.VIDEO:
            raise ValidationError(
                "Only videos can be added to highlights."
            )

        return (
            {
                "file_url": media.file_url,
                "public_id": media.public_id,
                "thumbnail_url": media.thumbnail_url,
                "duration": media.duration,
                "width": media.width,
                "height": media.height,
            },
            media.post,
        )

    @staticmethod
    def _check_duration(duration):
        """
        The HARD 90s cap, for a duration WE measured — a promoted post video,
        or a media job's output. Only the direct path's client-reported
        duration is clamped instead (see _direct_fields).
        """
        if duration is not None and duration > HighlightService.MAX_DURATION_SECONDS:
            raise ValidationError(
                f"Highlights can be at most "
                f"{HighlightService.MAX_DURATION_SECONDS} seconds long. This "
                f"clip is {duration} seconds."
            )

    @staticmethod
    def _job_fields(actor, user, media_job_id, *, publication_id=None):
        """
        ``(job, media_fields)`` for an original the media worker converts —
        ``media_fields`` None while the job is still converting.

        A ready job's outputs go through _direct_fields unchanged, so they are
        held to exactly the checks a direct upload is.
        """
        job = MediaJobService.resolve_for_attach(
            actor, media_job_id, purpose="highlights"
        )
        # Not found and somebody else's read the same.
        if job is None:
            raise ValidationError("Invalid media.")

        if job.status == MediaJob.Status.FAILED:
            raise ValidationError(MediaJobService.job_error_message(job))

        # One job, one clip: a retry after a lost 202 must not add it twice.
        if MediaJobService.in_use(job, publication_id=publication_id):
            raise ValidationError(JOB_ALREADY_USED_MESSAGE)

        if job.status != MediaJob.Status.READY:
            return job, None

        HighlightService._check_duration(job.duration)

        return job, HighlightService._direct_fields(user, {
            "file_url": job.output_url,
            "public_id": job.output_key,
            "thumbnail_url": job.thumbnail_url,
            "duration": job.duration,
            "width": job.width,
            "height": job.height,
        })

    @staticmethod
    def validate_create(actor, *, payload: dict, publication_id=None) -> dict:
        """
        Every check a create makes before it writes, in the order it has
        always made them. Raises the usual DRF exceptions. ``publication_id``
        is the held publication being published, if any (see _job_fields).

        Returns ``{"user", "title", "visibility", "media_fields",
        "source_post", "jobs", "pending_jobs", "payload"}``. ``pending_jobs``
        is non-empty only for a media job still converting: the caller holds
        the clip as a PendingPublication (apps/media) and ``payload`` is what
        it stores to publish it later through create_highlight.
        """
        user = HighlightService.require_player(actor)

        title = HighlightService._clean_title(payload.get("title"))

        raw_visibility = payload.get("visibility")
        visibility = (
            HighlightService._clean_visibility(raw_visibility)
            if raw_visibility not in (None, "")
            else Highlight.Visibility.FOLLOWERS_AND_RECRUITERS
        )

        source_media_id = payload.get("source_media_id")
        media_job_id = payload.get("media_job_id")
        job = None

        if source_media_id:
            media_fields, source_post = HighlightService._promote_fields(
                user,
                source_media_id
            )

            # A promoted clip's duration is one WE stored on the post, not a
            # number the client just sent, so the cap stays a hard rule here:
            # a 4-minute post video must not become a highlight. The direct
            # path clamps instead — see _direct_fields.
            HighlightService._check_duration(media_fields.get("duration"))
        elif media_job_id:
            job, media_fields = HighlightService._job_fields(
                actor, user, media_job_id, publication_id=publication_id
            )
            source_post = None
        else:
            media_fields = HighlightService._direct_fields(user, payload)
            source_post = None

        pending = job is not None and media_fields is None

        if pending:
            # This clip is created minutes from now; a rail that is already
            # full is refused NOW, with the same words the create uses.
            # (Re-checked under the lock at publish time, which is the one
            # that holds.)
            HighlightService._require_room(
                user,
                Highlight.objects.filter(user=user, is_deleted=False).count(),
            )

        return {
            "user": user,
            "title": title,
            "visibility": visibility,
            "media_fields": media_fields,
            "source_post": source_post,
            "jobs": [job] if job else [],
            "pending_jobs": [job] if pending else [],
            "payload": {
                "media_job_id": str(job.id),
                "title": title,
                "visibility": visibility,
            } if job else None,
        }

    @staticmethod
    def create_highlight(actor, *, payload: dict,
                         publication_id=None) -> Highlight:
        """
        Add one clip to the player's rail.

        ``payload`` picks the mode:

          * promote — ``{"source_media_id": ..., "title"?, "visibility"?}``
            copies a video off one of the player's own posts.
          * direct  — ``{"file_url", "public_id", "thumbnail_url"?, "duration"?,
            "width"?, "height"?, "title"?, "visibility"?}`` from a client
            direct upload.
          * job     — ``{"media_job_id", "title"?, "visibility"?}``, a READY
            media job's outputs (how a held clip is published, from
            PublicationService.try_publish).

        The new clip lands last in the rail (``max(order) + 1``).
        """
        cleaned = HighlightService.validate_create(
            actor, payload=payload, publication_id=publication_id
        )

        # Only a caller that can hold the clip may meet a job still
        # converting (CreateHighlightAPIView does); here it cannot be created.
        if cleaned["pending_jobs"]:
            raise ValidationError("This video is still processing.")

        return HighlightService.insert_highlight(cleaned)

    @staticmethod
    def insert_highlight(cleaned: dict) -> Highlight:
        """Write one clip from ``validate_create``'s result. Holds the cap."""
        user = cleaned["user"]

        with transaction.atomic():
            # Serialize this player's concurrent creates. Locking only the
            # highlight rows cannot hold the cap on its own — READ COMMITTED
            # has no gap lock, and a player with zero clips has nothing to lock
            # — so the owner row is the mutex. no_key keeps it from blocking
            # unrelated inserts that merely reference the user.
            User.objects.select_for_update(no_key=True).get(pk=user.pk)

            orders = list(
                Highlight.objects
                .select_for_update()
                .filter(user=user, is_deleted=False)
                .order_by()
                .values_list("order", flat=True)
            )

            HighlightService._require_room(user, len(orders))

            highlight = Highlight.objects.create(
                user=user,
                title=cleaned["title"],
                visibility=cleaned["visibility"],
                order=(max(orders) + 1) if orders else 0,
                source_post=cleaned["source_post"],
                **cleaned["media_fields"],
            )

        # No derivative to pre-generate any more: the stored object IS the clip
        # the viewer plays (encoded client-side before upload), so there is no
        # transcode to race and nothing to schedule on_commit.

        return highlight

    # =================================================================
    # UPDATE / REORDER / DELETE
    # =================================================================

    @staticmethod
    def update_highlight(actor, highlight_id, *, title=None, visibility=None) -> Highlight:
        """
        Edit a clip's caption and/or who can see it. Pass only what changes;
        passing neither is rejected rather than silently doing nothing.
        """
        user = HighlightService.require_player(actor)
        highlight = HighlightService._get_owned_highlight(user, highlight_id)

        if title is None and visibility is None:
            raise ValidationError(
                "Nothing to update. Send a title or a visibility."
            )

        # auto_now only fires for fields listed in update_fields.
        update_fields = ["updated_at"]

        if title is not None:
            highlight.title = HighlightService._clean_title(title)
            update_fields.append("title")

        if visibility is not None:
            highlight.visibility = HighlightService._clean_visibility(visibility)
            update_fields.append("visibility")

        highlight.save(update_fields=update_fields)

        return highlight

    @staticmethod
    def reorder_highlights(actor, ordered_ids: list) -> list:
        """
        Persist a drag-to-reorder, renumbering the rail 0..n-1 in one
        transaction.

        ``ordered_ids`` must be exactly the player's live highlight ids — all of
        them, once each, and nothing else. A stale or partial list is rejected
        outright instead of half-applied, so a clip can never silently fall out
        of the rail. Returns the highlights in their new order.
        """
        user = HighlightService.require_player(actor)

        if ordered_ids is None:
            raise ValidationError("ordered_ids is required.")

        if not isinstance(ordered_ids, (list, tuple)):
            raise ValidationError(
                "ordered_ids must be a list of highlight ids."
            )

        wanted = []
        for raw_id in ordered_ids:
            if not is_valid_uuid(raw_id):
                raise ValidationError(
                    f"'{raw_id}' is not a valid highlight id."
                )
            wanted.append(uuid.UUID(str(raw_id)))

        if len(set(wanted)) != len(wanted):
            raise ValidationError(
                "The same highlight cannot appear twice in the new order."
            )

        with transaction.atomic():
            highlights = {
                highlight.id: highlight
                for highlight in (
                    Highlight.objects
                    .select_for_update()
                    .filter(user=user, is_deleted=False)
                )
            }

            unknown = set(wanted) - set(highlights)
            if unknown:
                raise ValidationError(
                    "Some of those highlights are not yours, or no longer exist."
                )

            missing = set(highlights) - set(wanted)
            if missing:
                raise ValidationError(
                    f"The new order is missing {len(missing)} of your "
                    f"highlights. Send all {len(highlights)} ids."
                )

            now = timezone.now()
            ordered = []

            for position, highlight_id in enumerate(wanted):
                highlight = highlights[highlight_id]
                highlight.order = position
                # bulk_update bypasses save(), so auto_now needs a hand.
                highlight.updated_at = now
                ordered.append(highlight)

            if ordered:
                Highlight.objects.bulk_update(ordered, ["order", "updated_at"])

        return ordered

    @staticmethod
    def delete_highlight(actor, highlight_id) -> Highlight:
        """
        Soft delete one clip. The survivors keep their ``order`` values — the
        gap closes lazily on the next reorder (§2), so this stays a single write.
        """
        user = HighlightService.require_player(actor)
        highlight = HighlightService._get_owned_highlight(user, highlight_id)

        highlight.is_deleted = True
        highlight.save(update_fields=["is_deleted", "updated_at"])

        return highlight

    # =================================================================
    # VIEWS COUNTER
    # =================================================================

    @staticmethod
    def record_view(actor, highlight) -> bool:
        """
        Bump the denormalized ``views_count``. Returns True when a view was
        counted.

        The client fires this and forgets it, so it is deliberately forgiving:
        any actor may count a view (recruiters watching is the point of the
        feature), the owner's own views never count (§2), and a clip deleted
        underneath the viewer is a silent no-op rather than an error.

        The increment is a single F() UPDATE — concurrent calls add up instead
        of overwriting each other, and none of them raise. The in-memory
        ``highlight`` keeps its stale count; re-read it if you need the total.
        """
        if highlight is None:
            return False

        # Compare ids rather than going through the selector's is_owner(): this
        # runs on every clip watched, and highlight.user costs an extra query.
        if (
            actor is not None
            and actor.is_user
            and actor.user
            and actor.user.id == highlight.user_id
        ):
            return False

        updated = Highlight.objects.filter(
            pk=highlight.pk,
            is_deleted=False
        ).update(
            views_count=F("views_count") + 1
        )

        if updated:
            HighlightService._record_view_row(actor, highlight)

        return bool(updated)

    @staticmethod
    def _record_view_row(actor, highlight) -> None:
        """
        Write the deduplicated audit row behind "Seen by N recruiters".

        Strictly best-effort: analytics must never break playback. A repeat watch
        the same day loses the race to the unique constraint and that is the
        correct outcome, so IntegrityError is swallowed along with anything else
        — the counter bump above has already been committed either way.
        """
        if actor is None:
            return

        viewer = {}
        if actor.is_user and actor.user:
            viewer["viewer_user"] = actor.user
        elif actor.is_org and actor.organization:
            viewer["viewer_org"] = actor.organization
        else:
            return

        try:
            # A nested atomic block: without it an IntegrityError would poison
            # an enclosing transaction even though we handle it here.
            with transaction.atomic():
                HighlightView.objects.get_or_create(
                    highlight=highlight,
                    viewed_on=timezone.localdate(),
                    defaults={"is_recruiter": is_recruiter(actor)},
                    **viewer
                )
        except IntegrityError:
            # Two tabs, same second, same day — one row is exactly right.
            pass
