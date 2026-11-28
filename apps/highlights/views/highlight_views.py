"""
HTTP entry points for highlights (HIGHLIGHTS_SPEC.md §2), mounted at
/highlights/.

Thin by design: resolve what the URL names, hand the actor and the validated
body to HighlightService / the selectors, and shape the answer. The
"players only, acting as themselves" rule is NOT re-checked here — the service
owns it and raises PermissionDenied, which ``_service_error`` turns into the
standard 403 envelope. One rule, one place.
"""

import logging

from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from apps.accounts.models import User
from apps.billing.errors import PlanError, plan_error_response
from core.views.base_views import BaseAPIView
from apps.highlights.models import Highlight
from apps.highlights.selectors.highlight_selectors import (
    highlight_stats_for,
    is_owner,
    visible_highlights_for,
)
from apps.highlights.serializers.highlight_serializers import (
    HighlightCreateSerializer,
    HighlightReorderSerializer,
    HighlightSerializer,
    HighlightUpdateSerializer,
)
from apps.highlights.services.highlight_services import HighlightService
from apps.media.models import PendingPublication
from apps.media.serializers.publication_serializers import (
    PendingPublicationSerializer,
)
from apps.media.services.publication_service import PublicationService
from utils.errors import error_body, flatten_validation_error
from utils.response import response_data
from apps.moderation.selectors.profile_visibility import (
    has_blocked_me,
    hide_owned_content,
)

logger = logging.getLogger(__name__)


def _service_error(tag, exc):
    """
    Map a service/selector exception onto the standard response envelope:
    ValidationError → 400, PermissionDenied → 403, NotFound → 404. The message
    the service wrote is what the client reads. A plan refusal has its own 403,
    with the code and payload the upgrade sheet opens from.
    """
    if isinstance(exc, PlanError):
        logger.info(f"{tag} | Plan limit | {exc.message}")
        return plan_error_response(exc)

    if isinstance(exc, ValidationError):
        flat = flatten_validation_error(exc.detail)
        logger.warning(f"{tag} | Validation Error | {flat['message']}")
        return response_data(
            success=False,
            message=flat["message"],
            status_code=400,
            error=flat["message"],
            data={"errors": flat["errors"]},
        )

    message = str(exc.detail)

    if isinstance(exc, PermissionDenied):
        logger.warning(f"{tag} | Forbidden | {message}")
        return response_data(
            success=False,
            message=message,
            status_code=403,
            data=error_body(message),
        )

    logger.info(f"{tag} | Not found | {message}")
    return response_data(
        success=False,
        message=message,
        status_code=404,
        data=error_body(message),
    )


class CreateHighlightAPIView(BaseAPIView):
    """
    POST /highlights/create — direct upload, promote from a post, or a media
    job (an original the media worker converts).

    201 with the highlight when its video is ready — every mode but a job
    still converting. That one answers 202 {"pending_publication": {...}}:
    the body has passed every check, and the server adds the clip itself when
    the job finishes (apps/media, PublicationService).
    """

    def post(self, request):
        TAG = "CreateHighlightAPIView"
        try:
            # 403 before 400: a non-player never gets told what was wrong with
            # a body they were not allowed to send. Same gate the service uses.
            HighlightService.require_player(request.actor)

            serializer = HighlightCreateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            cleaned = HighlightService.validate_create(
                request.actor,
                payload=serializer.validated_data
            )

            if cleaned["pending_jobs"]:
                publication = PublicationService.create(
                    actor=request.actor,
                    user=request.user,
                    target=PendingPublication.Target.HIGHLIGHT,
                    payload=cleaned["payload"],
                    jobs=cleaned["jobs"],
                )
                logger.info(
                    f"{TAG} | Highlight held for processing | "
                    f"publication_id={publication.id}"
                )
                return response_data(
                    success=True,
                    message="Your highlight is processing",
                    status_code=202,
                    data={
                        "pending_publication":
                            PendingPublicationSerializer(publication).data
                    },
                )

            highlight = HighlightService.insert_highlight(cleaned)

            logger.info(f"{TAG} | Highlight created | highlight_id={highlight.id}")

            return response_data(
                success=True,
                message="Highlight added",
                status_code=201,
                data=HighlightSerializer(
                    highlight,
                    context={"is_owner": True}
                ).data,
            )

        except (ValidationError, PermissionDenied, NotFound, PlanError) as e:
            return _service_error(TAG, e)

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )


class UserHighlightListAPIView(BaseAPIView):
    """GET /highlights/user/<username> — the rail this actor may see."""

    def get(self, request, username):
        TAG = "UserHighlightListAPIView"
        try:
            owner = (
                User.objects
                .filter(username=username)
                .first()
            )

            if owner is None:
                return response_data(
                    success=False,
                    message="User not found",
                    status_code=404
                )

            actor = request.actor

            # §1.5 — owner blocked this viewer: identical 404 to a missing
            # username (the branch directly above).
            if has_blocked_me(actor, owner):
                return response_data(
                    success=False,
                    message="User not found",
                    status_code=404
                )

            owner_view = is_owner(owner, actor)

            # Viewer blocked the owner: the rail is empty for them.
            highlights = list(
                hide_owned_content(
                    visible_highlights_for(owner, actor), actor, owner
                )
            )

            return response_data(
                success=True,
                data={
                    "count": len(highlights),
                    "is_owner": owner_view,
                    "results": HighlightSerializer(
                        highlights,
                        many=True,
                        context={"is_owner": owner_view},
                    ).data,
                },
            )

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )


class HighlightDetailAPIView(BaseAPIView):
    """PATCH / DELETE /highlights/<highlight_id> — owner only."""

    def patch(self, request, highlight_id):
        TAG = "UpdateHighlightAPIView"
        try:
            HighlightService.require_player(request.actor)

            serializer = HighlightUpdateSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            highlight = HighlightService.update_highlight(
                request.actor,
                highlight_id,
                **serializer.validated_data
            )

            return response_data(
                success=True,
                message="Highlight updated",
                data=HighlightSerializer(
                    highlight,
                    context={"is_owner": True}
                ).data,
            )

        except (ValidationError, PermissionDenied, NotFound) as e:
            return _service_error(TAG, e)

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )

    def delete(self, request, highlight_id):
        TAG = "DeleteHighlightAPIView"
        try:
            highlight = HighlightService.delete_highlight(
                request.actor,
                highlight_id
            )

            logger.info(f"{TAG} | Highlight deleted | highlight_id={highlight.id}")

            return response_data(
                success=True,
                message="Highlight deleted",
                data={"id": str(highlight.id)}
            )

        except (ValidationError, PermissionDenied, NotFound) as e:
            return _service_error(TAG, e)

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )


class ReorderHighlightsAPIView(BaseAPIView):
    """PUT /highlights/reorder — {"ordered_ids": [...]}, the whole rail."""

    def put(self, request):
        TAG = "ReorderHighlightsAPIView"
        try:
            HighlightService.require_player(request.actor)

            serializer = HighlightReorderSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            highlights = HighlightService.reorder_highlights(
                request.actor,
                serializer.validated_data["ordered_ids"]
            )

            return response_data(
                success=True,
                message="Highlights reordered",
                data={
                    "count": len(highlights),
                    "results": HighlightSerializer(
                        highlights,
                        many=True,
                        context={"is_owner": True},
                    ).data,
                },
            )

        except (ValidationError, PermissionDenied, NotFound) as e:
            return _service_error(TAG, e)

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )


class HighlightStatsAPIView(BaseAPIView):
    """
    GET /highlights/stats — the owner's own numbers, nobody else's.

    Same player-only gate as every other write-side action: view counts are the
    owner's business, so this is not readable by recruiters or by the same person
    acting through one of their organizations.
    """

    def get(self, request):
        TAG = "HighlightStatsAPIView"
        try:
            owner = HighlightService.require_player(request.actor)

            return response_data(
                success=True,
                data=highlight_stats_for(owner)
            )

        except (ValidationError, PermissionDenied, NotFound) as e:
            return _service_error(TAG, e)

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )


class RecordHighlightViewAPIView(BaseAPIView):
    """
    POST /highlights/<highlight_id>/view — fire-and-forget view counter.

    Open to any authenticated actor, but only for a clip they are actually
    allowed to see: the selector decides, and a clip they cannot see reads as
    404 rather than admitting it exists.
    """

    def post(self, request, highlight_id):
        TAG = "RecordHighlightViewAPIView"
        try:
            highlight = (
                Highlight.objects
                .select_related("user")
                .filter(id=highlight_id, is_deleted=False)
                .first()
            )

            if highlight is None:
                return response_data(
                    success=False,
                    message="Highlight not found.",
                    status_code=404
                )

            visible = visible_highlights_for(
                highlight.user,
                request.actor
            ).filter(id=highlight.id).exists()

            if not visible:
                return response_data(
                    success=False,
                    message="Highlight not found.",
                    status_code=404
                )

            counted = HighlightService.record_view(request.actor, highlight)

            return response_data(
                success=True,
                message="View recorded" if counted else "View not counted",
                data={"counted": counted}
            )

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e)
            )
