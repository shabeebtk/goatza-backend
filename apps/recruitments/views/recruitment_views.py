import logging
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from core.views.base_views import BaseAPIView
from apps.billing.errors import PlanError, plan_error_response
from apps.recruitments.models import Recruitment
from apps.recruitments.serializers.recruitment_serializers import (
    RecruitmentCreateSerializer, RecruitmentUpdateSerializer,
    ChangeRecruitmentStatusSerializer, DeleteRecruitmentSerializer
)
from apps.organization.permissions import OrgPermission, has_org_permission
from apps.recruitments.services.recruitment_service import (
    RecruitmentService
)
from utils.response import response_data
from utils.errors import flatten_validation_error
from core.decorators.actor_required import org_required
from apps.recruitments.selectors.recruitment_selectors import RecruitmentSelector
from apps.recruitments.serializers.recruitment_list_serializers import (
    RecruitmentListSerializer, RecruitmentOwnerDetailSerializer,
    RecruitmentViewerDetailSerializer, RecruitmentDiscoverItemSerializer
)
from apps.recruitments.services.discover_service import (
    RecruitmentDiscoverService, SECTION_ORDER, SECTION_RECOMMENDED
)
from apps.boosts.selectors.delivery import SURFACE_DISCOVER, promoted_for
from apps.recruitments.selectors.player_context_selectors import (
    PlayerContextSelector
)
from apps.recruitments.services.recruitment_view_service import (
    RecruitmentViewService
)


logger = logging.getLogger(__name__)


class CreateRecruitmentAPIView(BaseAPIView):

    @org_required
    def post(self, request):
        TAG = "CreateRecruitmentAPIView"
        try:
            serializer = RecruitmentCreateSerializer(
                data=request.data,
                context={
                    "request": request
                }
            )
            serializer.is_valid(raise_exception=True)
            recruitment = RecruitmentService.create_recruitment(
                actor=request.actor,
                validated_data=serializer.validated_data
            )

            logger.info(
                f"{TAG} | Recruitment created | "
                f"recruitment_id={recruitment.id}"
            )

            return response_data(
                success=True,
                message="Recruitment created successfully",
                data={
                    "recruitment_id": str(recruitment.id)
                }
            )

        except ValidationError as e:
            flat = flatten_validation_error(e.detail)
            logger.warning(
                f"{TAG} | Validation Error | {flat['message']}"
            )
            return response_data(
                success=False,
                message=flat["message"],
                status_code=400,
                error=flat["message"],
                data={"errors": flat["errors"]}
            )

        except PlanError as e:
            logger.info(f"{TAG} | Plan limit | {e.message}")
            return plan_error_response(e)

        except Exception as e:
            logger.error(
                f"{TAG} | Error | {str(e)}"
            )
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )
        



class UpdateRecruitmentAPIView(BaseAPIView):

    @org_required
    def patch(self, request, recruitment_id):
        TAG = "UpdateRecruitmentAPIView"
        try:
            actor = request.actor

            # FETCH RECRUITMENT (reuses the visibility-aware selector)
            recruitment = (
                RecruitmentSelector.get_recruitment_detail(
                    recruitment_id=recruitment_id,
                    actor=actor
                )
            )
            if not recruitment:
                return response_data(
                    success=False,
                    message="Recruitment not found",
                    status_code=status.HTTP_404_NOT_FOUND
                )

            # OWNER CHECK (same pattern as RecruitmentDetailAPIView)
            is_owner = (
                actor
                and actor.is_org
                and str(actor.organization.id)
                == str(recruitment.organization_id)
            )
            if not is_owner:
                return response_data(
                    success=False,
                    message=(
                        "You do not have permission "
                        "to edit this recruitment"
                    ),
                    status_code=status.HTTP_403_FORBIDDEN
                )

            serializer = RecruitmentUpdateSerializer(
                data=request.data,
                context={
                    "request": request,
                    "recruitment": recruitment
                }
            )
            serializer.is_valid(raise_exception=True)
            recruitment = RecruitmentService.update_recruitment(
                actor=request.actor,
                recruitment=recruitment,
                validated_data=serializer.validated_data
            )

            logger.info(
                f"{TAG} | Recruitment updated | "
                f"recruitment_id={recruitment.id}"
            )

            return response_data(
                success=True,
                message="Recruitment updated successfully",
                data={
                    "recruitment_id": str(recruitment.id),
                    # What changed that applicants would want to hear about.
                    # The client uses it to offer a pre-filled announcement —
                    # editing a recruitment notifies nobody by itself, and
                    # this is the nudge that stops a moved date going untold.
                    # Empty when nothing schedule-related moved, and empty
                    # when there is nobody to tell.
                    "schedule_changed_fields": getattr(
                        recruitment, "schedule_changed_fields", []
                    ),
                }
            )

        except ValidationError as e:
            flat = flatten_validation_error(e.detail)
            logger.warning(
                f"{TAG} | Validation Error | {flat['message']}"
            )
            return response_data(
                success=False,
                message=flat["message"],
                status_code=400,
                error=flat["message"],
                data={"errors": flat["errors"]}
            )

        except PlanError as e:
            logger.info(f"{TAG} | Plan limit | {e.message}")
            return plan_error_response(e)

        except Exception as e:
            logger.error(
                f"{TAG} | Error | {str(e)}"
            )
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )




class ChangeRecruitmentStatusAPIView(BaseAPIView):

    @org_required
    def patch(self, request, recruitment_id):
        TAG = "ChangeRecruitmentStatusAPIView"
        try:
            actor = request.actor

            # FETCH RECRUITMENT (reuses the visibility-aware selector)
            recruitment = (
                RecruitmentSelector.get_recruitment_detail(
                    recruitment_id=recruitment_id,
                    actor=actor
                )
            )
            if not recruitment:
                return response_data(
                    success=False,
                    message="Recruitment not found",
                    status_code=status.HTTP_404_NOT_FOUND
                )

            # OWNER CHECK (same pattern as UpdateRecruitmentAPIView)
            is_owner = (
                actor
                and actor.is_org
                and str(actor.organization.id)
                == str(recruitment.organization_id)
            )
            if not is_owner:
                return response_data(
                    success=False,
                    message=(
                        "You do not have permission "
                        "to change this recruitment"
                    ),
                    status_code=status.HTTP_403_FORBIDDEN
                )

            serializer = ChangeRecruitmentStatusSerializer(
                data=request.data
            )
            serializer.is_valid(raise_exception=True)
            recruitment = RecruitmentService.change_status(
                actor=request.actor,
                recruitment=recruitment,
                new_status=serializer.validated_data["status"]
            )

            logger.info(
                f"{TAG} | Recruitment status updated | "
                f"recruitment_id={recruitment.id} | "
                f"status={recruitment.status}"
            )

            return response_data(
                success=True,
                message="Recruitment status updated",
                data={
                    "recruitment_id": str(recruitment.id),
                    "status": recruitment.status
                }
            )

        except ValidationError as e:
            flat = flatten_validation_error(e.detail)
            logger.warning(
                f"{TAG} | Validation Error | {flat['message']}"
            )
            return response_data(
                success=False,
                message=flat["message"],
                status_code=400,
                error=flat["message"],
                data={"errors": flat["errors"]}
            )

        except PlanError as e:
            logger.info(f"{TAG} | Plan limit | {e.message}")
            return plan_error_response(e)

        except Exception as e:
            logger.error(
                f"{TAG} | Error | {str(e)}"
            )
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )




def _owned_live_recruitment(actor, recruitment_id):
    """
    The actor's org's own, not-yet-deleted recruitment, or None. Missing,
    already deleted and another org's all resolve to the same None → 404,
    the applicants list's rule, so a prober learns nothing.
    """
    return Recruitment.objects.filter(
        id=recruitment_id,
        is_deleted=False,
        organization=actor.organization,
    ).first()


class RecruitmentDeleteCheckAPIView(BaseAPIView):
    """
    GET /recruitments/<recruitment_id>/delete-check

    What the delete dialog needs before it draws: whether a note is required,
    how many people will get it, and whether this member may delete at all.

    ``needs_note`` / ``notify_count`` come from the SAME function the delete
    calls (RecruitmentService.delete_requirements). ``can_delete`` is an
    answer, not a 403 — the dialog shows a coach why there is no button.
    """

    @org_required
    def get(self, request, recruitment_id):
        TAG = "RecruitmentDeleteCheckAPIView"
        try:
            actor = request.actor

            recruitment = _owned_live_recruitment(actor, recruitment_id)
            if not recruitment:
                return response_data(
                    success=False,
                    message="Recruitment not found",
                    status_code=status.HTTP_404_NOT_FOUND
                )

            requirements = RecruitmentService.delete_requirements(recruitment)

            return response_data(
                success=True,
                data={
                    **requirements,
                    "can_delete": has_org_permission(
                        actor.organization_member,
                        OrgPermission.RECRUITMENTS_SPEAK,
                    ),
                }
            )

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )


class DeleteRecruitmentAPIView(BaseAPIView):
    """
    POST /recruitments/<recruitment_id>/delete   { "note"?: string }

    POST, not DELETE: it carries a body (the note to applicants), and DELETE
    bodies are dropped by enough proxies and clients to make it a trap.

    403 for a coach or staff member, 404 for missing / another org's /
    already deleted, 400 with ``data.errors.note`` when people are still
    waiting and the note is missing or out of bounds.
    """

    @org_required
    def post(self, request, recruitment_id):
        TAG = "DeleteRecruitmentAPIView"
        try:
            actor = request.actor

            recruitment = _owned_live_recruitment(actor, recruitment_id)
            if not recruitment:
                return response_data(
                    success=False,
                    message="Recruitment not found",
                    status_code=status.HTTP_404_NOT_FOUND
                )

            # Role gate BEFORE the body: a coach gets a 403, not a critique
            # of a note that was never going to be accepted.
            RecruitmentService.require_deleter(actor)

            serializer = DeleteRecruitmentSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)

            RecruitmentService.delete_recruitment(
                actor=actor,
                recruitment=recruitment,
                note=serializer.validated_data.get("note", ""),
            )

            logger.info(
                f"{TAG} | Recruitment deleted | "
                f"recruitment_id={recruitment.id}"
            )

            return response_data(
                success=True,
                message="Recruitment deleted",
                data={"recruitment_id": str(recruitment.id)}
            )

        except PermissionDenied as e:
            detail = str(getattr(e, "detail", e))
            return response_data(
                success=False,
                message=detail,
                status_code=status.HTTP_403_FORBIDDEN,
                error=detail,
            )

        except ValidationError as e:
            flat = flatten_validation_error(e.detail)
            logger.warning(
                f"{TAG} | Validation Error | {flat['message']}"
            )
            return response_data(
                success=False,
                message=flat["message"],
                status_code=400,
                error=flat["message"],
                data={"errors": flat["errors"]}
            )

        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )


class ListRecruitmentsAPIView(BaseAPIView):

    def get(self, request):

        TAG = "ListRecruitmentsAPIView"

        try:
            actor = request.actor
            username = request.query_params.get("username")
            sport_id = request.query_params.get("sport_id")
            recruitment_type = request.query_params.get(
                "recruitment_type"
            )
            status_filter = request.query_params.get("status")
            city = request.query_params.get("city")
            search = request.query_params.get("search")
            experience_level = request.query_params.get(
                "experience_level"
            )
            apply_method = request.query_params.get("apply_method")
            position_id = request.query_params.get("position_id")

            # birth_year is a lenient int filter — a non-integer value is simply
            # ignored (dropped to None) instead of 500ing the whole list.
            birth_year = request.query_params.get("birth_year")
            try:
                birth_year = (
                    int(birth_year)
                    if birth_year not in (None, "")
                    else None
                )
            except (ValueError, TypeError):
                birth_year = None

            # gender — "who can I apply to". Only the two a player can BE is
            # accepted: `all` is not a filter (it is every trial, which is
            # the unfiltered list), and anything else is junk, so both drop
            # to None. Same leniency as every filter around it.
            gender = request.query_params.get("gender")
            if gender not in (
                Recruitment.Gender.MALE,
                Recruitment.Gender.FEMALE,
            ):
                gender = None

            # max_distance_km — same leniency. None means "no distance filter",
            # which is NOT the same as discover's 50 km default.
            max_distance_km = request.query_params.get("max_distance_km")
            try:
                max_distance_km = (
                    int(max_distance_km)
                    if max_distance_km not in (None, "")
                    else None
                )
            except (ValueError, TypeError):
                max_distance_km = None
            if max_distance_km is not None and max_distance_km <= 0:
                max_distance_km = None

            age_eligible = (
                request.query_params.get("age_eligible") in ("1", "true", "True")
            )

            # The two §5 rail deep-links ("Closing soon" / "New this week"),
            # expressed as filters so "See all" lands on the same rule the rail
            # was built from. Lenient ints, same as the rest.
            def _positive_int(name):
                raw = request.query_params.get(name)
                try:
                    value = int(raw) if raw not in (None, "") else None
                except (ValueError, TypeError):
                    return None
                return value if value and value > 0 else None

            closing_within_days = _positive_int("closing_within_days")
            published_within_days = _positive_int("published_within_days")

            limit = min(
                int(request.query_params.get("limit", 10)),
                50
            )

            offset = max(
                int(request.query_params.get("offset", 0)),
                0
            )

            filters = dict(
                username=username,
                sport_id=sport_id,
                recruitment_type=recruitment_type,
                status=status_filter,
                city=city,
                search=search,
                experience_level=experience_level,
                apply_method=apply_method,
                birth_year=birth_year,
                gender=gender,
                position_id=position_id,
                max_distance_km=max_distance_km,
                closing_within_days=closing_within_days,
                published_within_days=published_within_days,
            )

            # ORDERING (§4). A player browsing the global list gets
            # -match_score; every org-scoped mount — the org admin screen and
            # the public org profile, both of which pass ``username`` — keeps
            # -published_at, unchanged. An org actor has no match score worth
            # sorting by either way.
            ranked = bool(actor and actor.is_user and not username)

            if ranked:
                rows, total_count = RecruitmentDiscoverService.ranked_list(
                    actor=actor,
                    filters=filters,
                    age_eligible=age_eligible,
                    limit=limit,
                    offset=offset,
                )
                results = []
                for recruitment, match in rows:
                    recruitment.match = match
                    results.append(recruitment)

                serializer = RecruitmentDiscoverItemSerializer(
                    results,
                    many=True,
                    context={"actor": actor},
                )
            else:
                # WHERE THE VIEWER IS, so the card can say how far away the
                # nearest centre is. One rule, one helper — the same one
                # PlayerContextSelector.resolve and the detail endpoint read.
                #
                # NOT in `filters`: the ranked branch above passes that dict
                # to ranked_list, which resolves its own context and supplies
                # `center` itself. A `center` key in there would arrive twice.
                center = PlayerContextSelector.viewer_center(actor)

                queryset, total_count = (
                    RecruitmentSelector.list_recruitments(
                        actor=actor,
                        center=center,
                        limit=limit,
                        offset=offset,
                        **filters
                    )
                )
                serializer = RecruitmentListSerializer(
                    queryset,
                    many=True,
                    context={"actor": actor},
                )

            logger.info(
                f"{TAG} | Success | count={len(serializer.data)}"
            )

            return response_data(
                success=True,
                data={
                    "count": total_count,
                    "limit": limit,
                    "offset": offset,
                    "results": serializer.data
                }
            )

        except Exception as e:

            logger.error(
                f"{TAG} | Error | {str(e)}"
            )

            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )
        



class DiscoverRecruitmentsAPIView(BaseAPIView):
    """
    GET /recruitments/discover — the personalized surface (§4).

    Four sections, each capped at 10 and deduplicated in priority order, cached
    per actor for 10 minutes. Never errors on a thin profile: an org actor or a
    player with no sports gets the same shape with ``is_personalized: false``,
    and the client shows the profile-completion prompt instead of an error.

    "promoted": up to PROMOTED_LIMIT boosted trials (apps/boosts), for player
    actors only, chosen AFTER the cached sections are read and never cached
    with them (the caps count each serve), and never one of Recommended's
    first PROMOTED_SKIP_TOP.
    """

    PROMOTED_LIMIT = 2
    PROMOTED_SKIP_TOP = 3

    def _with_promoted(self, data, actor, context):
        promoted = []
        if actor is not None and actor.is_user and actor.user.role == "player":
            top = data.get(SECTION_RECOMMENDED, [])[:self.PROMOTED_SKIP_TOP]
            promoted = promoted_for(
                actor, SURFACE_DISCOVER, limit=self.PROMOTED_LIMIT,
                exclude_ids=[item["id"] for item in top], context=context,
            )
        # A copy: the cached sections stay exactly as they were stored.
        return {**data, "promoted": promoted}

    def get(self, request):

        TAG = "DiscoverRecruitmentsAPIView"

        try:
            actor = request.actor

            max_distance_km = RecruitmentDiscoverService.normalize_max_distance(
                request.query_params.get("max_distance_km")
            )

            # Resolved BEFORE the cache is read, because the profile it
            # describes is part of the key — an edited profile has to miss.
            # It costs a cache hit the viewer resolve it used to skip, and
            # saves the miss path nothing: `discover` takes it back rather
            # than resolving a second time.
            context = PlayerContextSelector.resolve(actor)

            cache_key = RecruitmentDiscoverService.cache_key(
                actor, context, max_distance_km
            )
            cached = RecruitmentDiscoverService.get_cached(cache_key)
            if cached is not None:
                # The rails tolerate being ten minutes old; the viewer's own
                # bookmarks do not. Re-read just those, one query.
                RecruitmentDiscoverService.refresh_saved_state(cached, actor)
                logger.info(f"{TAG} | Cache hit")
                return response_data(
                    success=True, data=self._with_promoted(cached, actor, context)
                )

            payload = RecruitmentDiscoverService.discover(
                actor=actor,
                max_distance_km=max_distance_km,
                context=context,
            )

            data = {"max_distance_km": payload.max_distance_km}
            # One dict across the sections, so they share one viewer. Cached per
            # actor below, so a stale can_share is only ever this actor's own,
            # and a share is checked again when it is sent.
            serializer_context = {"actor": actor}
            for section in SECTION_ORDER:
                items = []
                for recruitment, match in payload.sections[section]:
                    recruitment.match = match
                    items.append(recruitment)
                data[section] = RecruitmentDiscoverItemSerializer(
                    items, many=True, context=serializer_context
                ).data

            # Why the payload says so rather than the client inferring it: the
            # client cannot tell "no sports on file" from "no matching trials".
            data["is_personalized"] = payload.is_personalized
            data["missing_profile_fields"] = payload.missing_fields

            RecruitmentDiscoverService.set_cached(cache_key, data)

            logger.info(
                f"{TAG} | Success | "
                + " ".join(
                    f"{section}={len(data[section])}"
                    for section in SECTION_ORDER
                )
            )

            return response_data(
                success=True, data=self._with_promoted(data, actor, context)
            )

        except Exception as e:

            logger.error(
                f"{TAG} | Error | {str(e)}"
            )

            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )


class RecruitmentDetailAPIView(BaseAPIView):

    def get(self, request, recruitment_id):

        TAG = "RecruitmentDetailAPIView"

        try:
            actor = request.actor

            # FETCH RECRUITMENT
            recruitment = (
                RecruitmentSelector.get_recruitment_detail(
                    recruitment_id=recruitment_id,
                    actor=actor
                )
            )
            if not recruitment:
                return response_data(
                    success=False,
                    message="Recruitment not found",
                    status_code=status.HTTP_404_NOT_FOUND
                )

            # OWNER CHECK
            is_owner = (
                actor
                and actor.is_org
                and str(actor.organization.id)
                == str(recruitment.organization_id)
            )

            # VIEW COUNT. After the fetch — a 404 is not a view, and neither
            # is a followers-only posting the selector just refused. The
            # service re-derives ownership itself and returns without counting
            # for the owner, so this stays a single unconditional call and the
            # rule keeps living in one place; it can never raise (see
            # recruitments/services/recruitment_view_service.py), so the GET
            # below succeeds whatever the cache or the database is doing.
            RecruitmentViewService.record_view(recruitment, actor, request)

            # SERIALIZER — the owner gets its numbers; everyone else gets the
            # public fields plus their own birth year (viewer_birth_year),
            # which the anonymous /public twin never carries.
            serializer_class = (
                RecruitmentOwnerDetailSerializer
                if is_owner
                else RecruitmentViewerDetailSerializer
            )

            # WHERE THE VIEWER IS, so every trial centre in this payload
            # carries its distance and the apply picker can put the one they
            # can reach first. The SAME helper the list endpoint uses — see
            # PlayerContextSelector.viewer_center — never a second rule.
            #
            # None for an anonymous reader, and then no centre carries a
            # distance at all and the picker falls back to date order.
            serializer = serializer_class(
                recruitment,
                context={
                    "request": request,
                    "center": PlayerContextSelector.viewer_center(actor),
                }
            )

            logger.info(
                f"{TAG} | Success | "
                f"recruitment_id={recruitment.id}"
            )

            return response_data(
                success=True,
                data=serializer.data
            )

        except Exception as e:

            logger.error(
                f"{TAG} | Error | {str(e)}"
            )

            return response_data(
                success=False,
                message="Something went wrong",
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=str(e)
            )