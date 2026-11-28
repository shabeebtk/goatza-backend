import logging
from typing import NamedTuple

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.organization.models import Organization
from apps.recruitments.models import (
    Recruitment,
    RecruitmentAnnouncement,
    RecruitmentApplication,
    RecruitmentPosition,
    RecruitmentQuestion,
    RecruitmentQuestionOption,
    RecruitmentMedia,
    RecruitmentAgeCategory,
    RecruitmentRequirement,
    RecruitmentBenefit,
    RecruitmentContact,
    RecruitmentEligibilityCriteria,
    TrialSession,
)
from apps.recruitments.removal import IN_PLAY_STATUSES
from apps.recruitments.services.announcement_service import AnnouncementService
from apps.recruitments.tasks import (
    match_trial_alerts,
    notify_recruitment_removed,
)
from apps.recruitments.trial_window import trial_not_over_q
from apps.sports.models import Sport
from services.location.location_service import LocationService
from shared.tasks import delete_keys
from utils.background_jobs import enqueue
from utils.cache import cache_delete
from utils.cache_keys import CacheKeys
from services.storage.validators import (
    allowed_image_extensions,
    allowed_video_extensions,
    validate_media,
    validate_thumbnail,
)


logger = logging.getLogger(__name__)

# The note an owner must write when people are still waiting (rule 4).
DELETE_NOTE_MIN = 10
DELETE_NOTE_MAX = 500

DELETE_FORBIDDEN_MESSAGE = "Only owners can delete a recruitment."


class SessionSync(NamedTuple):
    """
    What ``_sync_trial_sessions`` hands back.

    ``changes`` is the schedule-ish change set ``update_recruitment`` turns
    into ``schedule_changed_fields``.

    ``sessions_by_ref`` is how the CATEGORIES find their dates. The two live
    in one return value because they come from the same pass over the
    payload, and because the categories cannot be synced until the sessions
    have been — see ``_sync_age_categories``.
    """

    changes: set
    sessions_by_ref: dict


class RecruitmentService:

    # Per-media-type upload whitelist (server-side, mirrors the frontend picker).
    # Chosen per provider: the R2 path serves the exact uploaded bytes, so it
    # cannot accept a .mov nothing will transcode. See
    # services/storage/validators.allowed_video_extensions.
    @staticmethod
    def _media_extensions(media_type):
        if media_type == "image":
            return allowed_image_extensions()
        if media_type == "video":
            return allowed_video_extensions()
        return set()

    # Status state machine — the single source of truth on the server.
    # cancelled is terminal (no transitions out). Anything not listed here
    # (incl. same-status no-ops) is rejected as an invalid transition.
    ALLOWED_TRANSITIONS = {
        Recruitment.Status.DRAFT: {
            Recruitment.Status.ACTIVE,
            Recruitment.Status.CANCELLED,
        },
        Recruitment.Status.ACTIVE: {
            Recruitment.Status.CLOSED,
            Recruitment.Status.CANCELLED,
        },
        Recruitment.Status.CLOSED: {
            Recruitment.Status.ACTIVE,
        },
        Recruitment.Status.CANCELLED: set(),
    }

    # =================================================================
    # LOCATION
    # =================================================================

    @staticmethod
    def _resolve_location(location_data):
        """
        Turn the place payload (docs/PLACES_MIGRATION.md 5.4) into the FK plus
        the denormalized copy, as ``(location, fields)``.

        A missing block means "no location" — this returns the cleared shape, so
        create and update both write the same thing and an edit that drops the
        block clears the row rather than leaving a stale venue behind.

        The FK matters even though every distance query reads the denormalized
        columns: it is what ``LocationService.propagate_coords`` follows when
        the refresh job re-fetches (or expires) a place's coordinates. A
        recruitment that stored only the strings would keep whatever the client
        sent forever.
        """
        cleared = {
            "location": None,
            "location_name": "",
            "city": "",
            "country_code": "",
            "latitude": None,
            "longitude": None,
        }

        if not location_data:
            return None, cleared

        try:
            location = LocationService.get_or_create_location(location_data)
        except ValueError as e:
            # Missing / out-of-range coordinates on a place we have never seen.
            raise ValidationError({"location": [str(e)]})

        if location is None:
            # get_or_create_location's race fallback can come back empty. Keep
            # the recruitment, keep the text, lose only the FK.
            logger.warning(
                "RecruitmentService | Location resolved to nothing | "
                f"name={location_data.get('name') or '-'}"
            )
            return None, {
                **cleared,
                "location_name": location_data.get("name", ""),
                "city": location_data.get("city", ""),
                "country_code": location_data.get("country_code", ""),
                "latitude": location_data.get("latitude"),
                "longitude": location_data.get("longitude"),
            }

        return location, LocationService.build_denormalized(location)

    @staticmethod
    def _require_active_room(organization, exclude_id=None):
        """
        Room for one more trial that is ON, or PlanLimitReached.

        On = active, not deleted and not over (trial_window), of ANY type. An
        ended trial gives its place back by itself, so nobody has to close one
        to post the next. There is no code ceiling: without plans this never
        refuses.

        Caller's transaction, org row locked: two posted together can't both
        count the last place. ``no_key`` so the lock doesn't hold up unrelated
        inserts that only reference the org.
        """
        Organization.objects.select_for_update(no_key=True).get(
            id=organization.id
        )
        live = Recruitment.objects.filter(
            trial_not_over_q(),
            organization=organization,
            status=Recruitment.Status.ACTIVE,
            is_deleted=False,
        )
        if exclude_id:
            live = live.exclude(id=exclude_id)

        entitlements.check_limit(
            entitlements.account_for_org(organization),
            FeatureKey.ORG_ACTIVE_TRIALS,
            live.count(),
        )

    @staticmethod
    @transaction.atomic
    def create_recruitment(actor, validated_data):

        positions_data = validated_data.pop("positions", [])
        questions_data = validated_data.pop("questions", [])
        media_data = validated_data.pop("media", [])

        age_categories_data = validated_data.pop("age_categories", [])
        sessions_data = validated_data.pop("sessions", [])
        contacts_data = validated_data.pop("contacts", [])
        benefits_data = validated_data.pop("benefits", [])
        requirements_data = validated_data.pop("requirements", [])
        eligibility_criteria_data = validated_data.pop(
            "eligibility_criteria", []
        )

        location_data = validated_data.pop("location", None)

        sport_id = validated_data.pop("sport_id")

        # honor the validated draft/active status (serializer defaults to active)
        status = validated_data.pop(
            "status",
            Recruitment.Status.ACTIVE
        )

        # stamp published_at only when created directly as active; drafts stay
        # null (change_status stamps it on first activation later).
        published_at = (
            timezone.now()
            if status == Recruitment.Status.ACTIVE
            else None
        )

        # A draft is never checked: it isn't on yet, and publishing it is.
        if status == Recruitment.Status.ACTIVE:
            RecruitmentService._require_active_room(actor.organization)

        # verify every media asset belongs to this org before writing anything
        RecruitmentService._validate_media(actor, media_data)

        sport = Sport.objects.get(id=sport_id)

        # LOCATION
        location, location_fields = RecruitmentService._resolve_location(
            location_data
        )

        # CREATE RECRUITMENT
        recruitment = Recruitment.objects.create(
            organization=actor.organization,
            created_by_member=getattr(
                actor,
                "organization_member",
                None
            ),
            sport=sport,
            status=status,
            published_at=published_at,

            location=location,
            location_name=location_fields["location_name"],
            city=location_fields["city"],
            country_code=location_fields["country_code"],
            latitude=location_fields["latitude"],
            longitude=location_fields["longitude"],

            **validated_data
        )

        # NESTED CHILDREN (shared with update via _sync_* helpers)
        RecruitmentService._sync_positions(recruitment, positions_data)
        RecruitmentService._sync_questions(recruitment, questions_data)
        RecruitmentService._sync_media(recruitment, media_data)
        RecruitmentService._sync_contacts(recruitment, contacts_data)
        RecruitmentService._sync_benefits(recruitment, benefits_data)
        RecruitmentService._sync_requirements(
            recruitment, requirements_data
        )
        RecruitmentService._sync_eligibility_criteria(
            recruitment, eligibility_criteria_data
        )

        # DATES BEFORE CATEGORIES. The sessions have to exist before the
        # window can be derived from them — event_date / trial_end_date are
        # derived, never authored, so whatever the payload carried for
        # event_date is overwritten here — and before the categories,
        # which point AT those dates and can only resolve a ref once the
        # row behind it has been written.
        session_sync = RecruitmentService._sync_trial_sessions(
            recruitment, sessions_data
        )
        RecruitmentService._sync_trial_window(recruitment)

        RecruitmentService._sync_age_categories(
            recruitment, age_categories_data, session_sync.sessions_by_ref
        )

        # Nothing "changed" on a create — there is no previous schedule and
        # nobody has applied yet.
        recruitment.schedule_changed_fields = []

        # Created straight into active IS its first publish.
        if published_at is not None:
            RecruitmentService._queue_trial_alerts(recruitment)

        return recruitment

    @staticmethod
    @transaction.atomic
    def update_recruitment(actor, recruitment, validated_data):

        positions_data = validated_data.pop("positions", [])
        questions_data = validated_data.pop("questions", [])
        media_data = validated_data.pop("media", [])

        age_categories_data = validated_data.pop("age_categories", [])
        sessions_data = validated_data.pop("sessions", [])
        contacts_data = validated_data.pop("contacts", [])
        benefits_data = validated_data.pop("benefits", [])
        requirements_data = validated_data.pop("requirements", [])
        eligibility_criteria_data = validated_data.pop(
            "eligibility_criteria", []
        )

        location_data = validated_data.pop("location", None)

        sport_id = validated_data.pop("sport_id")

        # status is NOT changed here — transitions are a separate task.
        # The serializer has no status field, but pop defensively just in case.
        validated_data.pop("status", None)

        # An ACTIVE trial that is over no longer counts as on
        # (_require_active_room). New dates can put it back on without its
        # status changing, so that edit is held to the plan like a reopen —
        # read BEFORE anything below moves the dates.
        was_over = (
            recruitment.status == Recruitment.Status.ACTIVE
            and recruitment.is_trial_over
        )

        # Applicant-safe edit rules — you can't change the game once people
        # have applied.
        if recruitment.applications_count > 0:
            if str(sport_id) != str(recruitment.sport_id):
                raise ValidationError(
                    "Sport cannot be changed after applications "
                    "have been received"
                )

            new_max = validated_data.get("max_applications")
            if (
                new_max is not None
                and new_max < recruitment.applications_count
            ):
                raise ValidationError(
                    f"Max applications cannot be below the current "
                    f"{recruitment.applications_count} application(s)."
                )

        # verify every media asset belongs to this org before writing anything
        RecruitmentService._validate_media(actor, media_data)

        sport = Sport.objects.get(id=sport_id)

        # LOCATION — handled the same way create does. An absent block is a
        # removal, and that clears the FK too: leaving it set would keep the
        # recruitment on the refresh job's active list for a place it no longer
        # names.
        location, location_fields = RecruitmentService._resolve_location(
            location_data
        )

        # The recruitment's OWN venue, captured BEFORE the setattr loop
        # below overwrites it — this is the only moment the stored value and
        # the incoming one both exist.
        venue_changed = (
            recruitment.venue_name != validated_data.get("venue_name", "")
            or recruitment.venue_link != validated_data.get("venue_link", "")
            or str(recruitment.location_id or "")
            != str(getattr(location, "id", "") or "")
        )

        # SCALAR FIELDS
        recruitment.sport = sport
        recruitment.location = location
        recruitment.location_name = location_fields["location_name"]
        recruitment.city = location_fields["city"]
        recruitment.country_code = location_fields["country_code"]
        recruitment.latitude = location_fields["latitude"]
        recruitment.longitude = location_fields["longitude"]

        for field, value in validated_data.items():
            setattr(recruitment, field, value)

        # Keep the paid/fee invariant (recruitment_valid_fee CheckConstraint):
        # a recruitment switched back to free must not keep stale fee data from a
        # previous paid state (the payload omits these fields when free, so the
        # setattr loop above never clears them).
        if not recruitment.is_paid:
            recruitment.fee_amount = None
            recruitment.payment_note = ""
            recruitment.fee_currency = "INR"

        recruitment.save()

        # NESTED CHILDREN — replace-on-update (shared helpers)
        RecruitmentService._sync_positions(recruitment, positions_data)
        RecruitmentService._sync_questions(recruitment, questions_data)
        RecruitmentService._sync_media(recruitment, media_data)
        RecruitmentService._sync_contacts(recruitment, contacts_data)
        RecruitmentService._sync_benefits(recruitment, benefits_data)
        RecruitmentService._sync_requirements(
            recruitment, requirements_data
        )
        RecruitmentService._sync_eligibility_criteria(
            recruitment, eligibility_criteria_data
        )

        # DATES BEFORE CATEGORIES — same order, and for the same two
        # reasons, as create_recruitment.
        session_sync = RecruitmentService._sync_trial_sessions(
            recruitment, sessions_data
        )
        schedule_changes = session_sync.changes
        RecruitmentService._sync_trial_window(recruitment)

        # Ended, and these dates put it back on: one more trial that is on.
        # A refusal raises inside this transaction, so the whole edit rolls
        # back. A draft, a closed one, or a trial that was not over is never
        # checked.
        if was_over and not recruitment.is_trial_over:
            RecruitmentService._require_active_room(
                recruitment.organization, exclude_id=recruitment.id
            )

        RecruitmentService._sync_age_categories(
            recruitment, age_categories_data, session_sync.sessions_by_ref
        )

        # The recruitment's OWN venue is part of the schedule too: "same date,
        # new ground" is exactly the thing applicants have to be told.
        if venue_changed:
            schedule_changes.add("venue")

        recruitment.schedule_changed_fields = (
            RecruitmentService._schedule_changed_fields(
                recruitment, schedule_changes
            )
        )

        return recruitment

    @staticmethod
    def _schedule_changed_fields(recruitment, changes):
        """
        What changed that applicants would want to hear about, as a sorted
        list. The client uses it to offer a pre-filled announcement.

        EMPTY WHEN THERE IS NOBODY TO TELL. A recruitment with no applications
        has no audience, so prompting the org to announce a date change to
        zero people is pure friction — and the announcement endpoint would
        write zero deliveries anyway.
        """
        if not changes:
            return []

        if not recruitment.applications.exclude(
            status=RecruitmentApplication.Status.WITHDRAWN
        ).exists():
            return []

        return sorted(changes)

    @staticmethod
    @transaction.atomic
    def change_status(actor, recruitment, new_status):

        current_status = recruitment.status

        # same-status no-op → invalid
        if new_status == current_status:
            raise ValidationError(
                f"Recruitment is already {current_status}."
            )

        # enforce the state machine (cancelled is terminal)
        allowed = RecruitmentService.ALLOWED_TRANSITIONS.get(
            current_status,
            set()
        )
        if new_status not in allowed:
            raise ValidationError(
                f"Cannot change status from "
                f"{current_status} to {new_status}."
            )

        # Publishing a draft and reopening a closed one both put one more trial
        # on, so both are held to the plan.
        if new_status == Recruitment.Status.ACTIVE:
            RecruitmentService._require_active_room(
                recruitment.organization, exclude_id=recruitment.id
            )

        recruitment.status = new_status
        update_fields = ["status"]

        # publish side-effect: stamp published_at the first time it goes
        # active (draft→active or closed→active). Never overwrite an
        # existing published_at on reopen.
        first_publish = (
            new_status == Recruitment.Status.ACTIVE
            and recruitment.published_at is None
        )
        if first_publish:
            recruitment.published_at = timezone.now()
            update_fields.append("published_at")

        recruitment.save(update_fields=update_fields)

        # Only the FIRST time it goes live: a reopen keeps its published_at
        # and tells nobody again.
        if first_publish:
            RecruitmentService._queue_trial_alerts(recruitment)

        return recruitment

    @staticmethod
    def _queue_trial_alerts(recruitment):
        """
        Tell the players this trial suits (recruitments.match_trial_alerts),
        after commit. Called at the FIRST publish only: created active, or
        the first draft → active. Never on an edit, a reopen or a date
        change. A private trial alerts nobody.
        """
        if recruitment.visibility not in (
            Recruitment.Visibility.PUBLIC,
            Recruitment.Visibility.FOLLOWERS_ONLY,
        ):
            return
        # enqueue defers to commit itself; no second on_commit here.
        enqueue(match_trial_alerts, (str(recruitment.id),))

    # -----------------------------------------------------------------
    # MODERATION
    # -----------------------------------------------------------------

    @staticmethod
    def moderator_delete_recruitment(recruitment):
        """
        Take a recruitment down as a moderator. Returns True if it moved.

        There is no owner-facing delete to mirror — an org CLOSES or CANCELS a
        listing (``change_status``), it never deletes one. ``is_deleted`` is
        the flag the read layer already honours: every visibility decision runs
        through ``recruitment_selectors.filtered_queryset``, which filters
        ``is_deleted=False``, so setting it removes the listing from discover,
        search, the org profile and the apply path in one write.

        Status is deliberately LEFT ALONE. Cancelling would tell the org's
        applicants the club withdrew the trial; a takedown is not the club's
        decision to announce, and the status column is the org's own record.
        Media stays in the bucket for the same reason posts keep theirs — the
        report's evidence outlives the takedown, and the call is reversible.
        """
        if recruitment.is_deleted:
            return False

        # deleted_at only: no member decided this, and the club has no note
        # to give — the player's card reads "This recruitment was removed."
        recruitment.is_deleted = True
        recruitment.deleted_at = timezone.now()
        recruitment.save(update_fields=["is_deleted", "deleted_at"])

        return True

    # -----------------------------------------------------------------
    # OWNER DELETE
    # -----------------------------------------------------------------

    @staticmethod
    def _is_past(recruitment):
        """
        Is this trial behind us, for the purpose of deleting it?

        A trial is past once its last day has ended (``is_trial_over``). A
        recruitment with no dates at all — a looking-for-players post — has
        no day to end, so there "past" is the club having closed or cancelled
        it.
        """
        if recruitment.event_date is None and not recruitment.sessions.exists():
            return recruitment.status in (
                Recruitment.Status.CLOSED,
                Recruitment.Status.CANCELLED,
            )
        return recruitment.is_trial_over

    @staticmethod
    def delete_requirements(recruitment):
        """
        ``{"needs_note": bool, "notify_count": int}`` — THE one place it is
        decided whether a delete must explain itself.

        The delete-check endpoint and ``delete_recruitment`` both call this,
        so the dialog can never ask for a note the server then ignores, or
        skip one the server then demands.

        A note is needed when the trial is NOT past and somebody is still in
        play (``removal.IN_PLAY_STATUSES``): those people are waiting on the
        club and will be told why. A draft, a past trial, or a posting where
        everybody already has an answer deletes quietly. ``notify_count`` is
        the number who will be messaged, so it is 0 whenever no note is.
        """
        quiet = {"needs_note": False, "notify_count": 0}

        if recruitment.status == Recruitment.Status.DRAFT:
            return quiet
        if RecruitmentService._is_past(recruitment):
            return quiet

        notify_count = recruitment.applications.filter(
            status__in=IN_PLAY_STATUSES
        ).count()
        if notify_count == 0:
            return quiet

        return {"needs_note": True, "notify_count": notify_count}

    @staticmethod
    def require_deleter(actor):
        """
        The OrganizationMember allowed to delete, or PermissionDenied (→ 403).

        The announcement gate (recruitments.speak) under this action's
        own words — that gate's message is about posting announcements.
        """
        try:
            return AnnouncementService.require_reviewer(actor)
        except PermissionDenied:
            raise PermissionDenied(DELETE_FORBIDDEN_MESSAGE)

    @staticmethod
    @transaction.atomic
    def delete_recruitment(actor, recruitment, note=""):
        """
        A member with recruitments.speak deletes a recruitment. Soft, like the
        moderator path: ``is_deleted`` is the flag every read already honours.

        Status is left alone and media stays in R2 — the player's Applied
        card keeps showing the cover, greyed, with the club's note.

        When ``delete_requirements`` says people are still waiting, the org
        MUST say why (10–500 chars) and every one of them is told — in-app,
        push and email — by ``recruitments.notify_removed``. Otherwise
        nobody is messaged and a note sent anyway is dropped, not stored.
        """
        member = RecruitmentService.require_deleter(actor)

        # Locked, so two owners pressing Delete at once produce one delete
        # and one "already deleted" — and one fan-out, not two.
        recruitment = (
            Recruitment.objects
            .select_for_update(of=("self",))
            .select_related("organization")
            .get(id=recruitment.id)
        )
        if recruitment.is_deleted:
            raise ValidationError("This recruitment has already been deleted.")

        requirements = RecruitmentService.delete_requirements(recruitment)
        needs_note = requirements["needs_note"]
        note = (note or "").strip()

        if needs_note:
            if len(note) < DELETE_NOTE_MIN:
                raise ValidationError(
                    {"note": "Tell applicants why — at least 10 characters."}
                )
            if len(note) > DELETE_NOTE_MAX:
                raise ValidationError(
                    {"note": "Keep it under 500 characters."}
                )

        recruitment.is_deleted = True
        recruitment.deleted_at = timezone.now()
        recruitment.deleted_by = member
        recruitment.deleted_note = note if needs_note else ""
        recruitment.save(
            update_fields=[
                "is_deleted", "deleted_at", "deleted_by", "deleted_note",
            ]
        )

        # A queued announcement for a trial that no longer exists must never
        # go out — the drain skips deleted announcements.
        RecruitmentAnnouncement.objects.filter(
            recruitment=recruitment, is_deleted=False
        ).update(is_deleted=True)

        if needs_note:
            # enqueue defers to commit itself; no second on_commit here.
            enqueue(notify_recruitment_removed, (str(recruitment.id),))

        # The logged-out org bundle is cached 60s; drop it so the listing
        # disappears on the next visit. Discover is cached per viewer for 10
        # minutes with no global key and simply expires — the same window
        # CLAUDE.md already accepts for an ended trial.
        username = recruitment.organization.username
        transaction.on_commit(
            lambda: cache_delete(CacheKeys.public_org_profile(username))
        )

        logger.info(
            f"RecruitmentService.delete_recruitment | "
            f"recruitment={recruitment.id} | member={member.id} | "
            f"notified={requirements['notify_count']}"
        )

        return recruitment

    # -----------------------------------------------------------------
    # MEDIA VALIDATION + CLEANUP
    # -----------------------------------------------------------------

    # Map the raw validator errors to clear, per-item messages.
    _MEDIA_ERROR_DETAIL = {
        "Invalid media source": "file is not from an allowed media source",
        "Invalid public_id path": "file does not belong to this organization",
        "Public ID mismatch": "file URL does not match its file id",
    }

    @staticmethod
    def _media_error(idx, raw):
        detail = RecruitmentService._MEDIA_ERROR_DETAIL.get(raw)
        if detail is None:
            if raw.startswith("Invalid file type"):
                detail = f"unsupported {raw.split(':', 1)[-1].strip()} file type"
            else:
                detail = raw
        return ValidationError(f"media[{idx}]: {detail}")

    @staticmethod
    def _validate_media(actor, media_data):
        """
        Verify every media item is a stored asset owned by this org:
        source + extension whitelist + public_id path-ownership + URL↔public_id
        match. Thumbnails, when present, get the same checks plus a same-folder
        rule.
        Raises a DRF ValidationError (→ 400) with a per-item message on the
        first failure — never a raw 500.
        """
        org = actor.organization
        # user is unused when org is set (org actors have user=None); passed
        # for the shared validator signature.
        user = actor.user

        for idx, item in enumerate(media_data):
            allowed_extensions = RecruitmentService._media_extensions(
                item.get("media_type")
            )

            try:
                validate_media(
                    user=user,
                    url=item["file_url"],
                    public_id=item["public_id"],
                    org=org,
                    allowed_extensions=allowed_extensions
                )
            except ValueError as exc:
                raise RecruitmentService._media_error(idx, str(exc))

            # A poster frame is client-supplied now (nothing derives one
            # server-side), so it gets the same treatment as the file it belongs
            # to — our storage, an image extension, this org's own prefix, and
            # the same folder as the media it posters.
            thumbnail_url = item.get("thumbnail_url")
            if thumbnail_url:
                try:
                    validate_thumbnail(
                        user,
                        thumbnail_url,
                        parent_key=item["public_id"],
                        org=org,
                    )
                except ValueError:
                    raise ValidationError(
                        f"media[{idx}]: invalid thumbnail source"
                    )

    # -----------------------------------------------------------------
    # NESTED CHILD HELPERS
    # Each helper deletes existing children for the recruitment and
    # bulk_creates from the incoming payload. On create the delete is a
    # no-op (no rows yet); on update it gives clean replace-on-update.
    # Shared by both create_recruitment and update_recruitment so the
    # child-building logic can never drift between the two paths.
    # EXCEPTION: _sync_age_categories diff-syncs instead, because applications
    # reference those rows — see its docstring.
    # -----------------------------------------------------------------

    @staticmethod
    def _sync_positions(recruitment, positions_data):
        recruitment.positions.all().delete()

        position_objs = [
            RecruitmentPosition(
                recruitment=recruitment,
                position_id=position["position_id"],
                is_primary=position.get(
                    "is_primary",
                    False
                )
            )
            for position in positions_data
        ]

        if position_objs:
            RecruitmentPosition.objects.bulk_create(
                position_objs
            )

    @staticmethod
    def _sync_questions(recruitment, questions_data):
        recruitment.questions.all().delete()

        for idx, question_data in enumerate(questions_data):

            options_data = question_data.pop(
                "options",
                []
            )

            question = RecruitmentQuestion.objects.create(
                recruitment=recruitment,
                question=question_data["question"],
                field_type=question_data["field_type"],
                is_required=question_data.get(
                    "is_required",
                    False
                ),
                placeholder=question_data.get(
                    "placeholder",
                    ""
                ),
                help_text=question_data.get(
                    "help_text",
                    ""
                ),
                display_order=idx
            )

            option_objs = [
                RecruitmentQuestionOption(
                    question=question,
                    value=option["value"],
                    display_order=option_idx
                )
                for option_idx, option
                in enumerate(options_data)
            ]

            if option_objs:
                RecruitmentQuestionOption.objects.bulk_create(
                    option_objs
                )

    @staticmethod
    def _sync_media(recruitment, media_data):
        # Diff existing vs incoming BEFORE deleting rows so we can clean up the
        # stored objects that are no longer referenced (orphans). On create
        # there are no existing rows, so this set is empty.
        existing_public_ids = set(
            recruitment.media.values_list("public_id", flat=True)
        )
        incoming_public_ids = {
            media["public_id"]
            for media in media_data
            if media.get("public_id")
        }
        orphaned_public_ids = existing_public_ids - incoming_public_ids

        recruitment.media.all().delete()

        media_objs = [
            RecruitmentMedia(
                recruitment=recruitment,
                file_url=media["file_url"],
                public_id=media["public_id"],
                media_type=media["media_type"],
                thumbnail_url=media.get(
                    "thumbnail_url",
                    ""
                ),
                duration=media.get("duration"),
                order=media.get("order", idx)
            )
            for idx, media in enumerate(media_data)
        ]

        if media_objs:
            RecruitmentMedia.objects.bulk_create(
                media_objs
            )

        # Delete orphaned assets only AFTER the DB transaction commits, so files
        # are never destroyed if the transaction rolls back. enqueue's
        # on_commit default IS that guarantee — no explicit on_commit here, or
        # the deferral would be doubled.
        #
        # The sweep used to run in this request's own commit hook, which meant
        # a slow R2 was time the user waited after being told the edit was
        # saved. storage.delete_keys retries instead of orphaning on a blip.
        if orphaned_public_ids:
            enqueue(delete_keys, (list(orphaned_public_ids),))

    @staticmethod
    def _sync_age_categories(
        recruitment, age_categories_data, sessions_by_ref
    ):
        """
        DIFF sync, not the delete-and-recreate the sibling helpers use.

        Applications point at these rows (RecruitmentApplication.age_category),
        so recreating them on every edit would SET_NULL the group every
        applicant applied under — silent data loss on a rename. Instead:
        payload rows carrying an `id` are updated in place, rows without one
        are created, and rows the payload dropped are deleted (their
        applications correctly fall back to no group — it no longer exists).

        An `id` the recruitment does not own is rejected rather than adopted,
        so an edit can never steal another recruitment's group.

        RUNS AFTER ``_sync_trial_sessions``, whose ``sessions_by_ref`` map is
        how each category's ``session_refs`` become real rows. A ref the map
        does not know is a ValidationError, never a silent skip: dropping it
        would quietly widen the category to every centre, which is the
        opposite of what the org asked for.
        """
        existing = {
            str(category.id): category
            for category in recruitment.age_categories.all()
        }

        seen_ids = set()
        to_create = []
        to_update = []
        # (category, [TrialSession, ...]) for every row in the payload. The
        # M2M can only be written once the row exists, so it is held here
        # and set after the bulk writes below — one query per category,
        # and a trial has a handful of them.
        session_links = []

        for idx, age in enumerate(age_categories_data):
            raw_id = age.get("id")
            display_order = age.get("display_order", idx)
            linked_sessions = RecruitmentService._category_sessions(
                age, sessions_by_ref
            )

            if raw_id is None:
                category = RecruitmentAgeCategory(
                    recruitment=recruitment,
                    title=age["title"],
                    min_birth_year=age.get(
                        "min_birth_year"
                    ),
                    max_birth_year=age.get(
                        "max_birth_year"
                    ),
                    gender=age.get("gender"),
                    reporting_time=age.get(
                        "reporting_time"
                    ),
                    display_order=display_order
                )
                to_create.append(category)
                session_links.append((category, linked_sessions))
                continue

            category_id = str(raw_id)

            if category_id in seen_ids:
                raise ValidationError(
                    f"Duplicate age category id: {category_id}"
                )

            category = existing.get(category_id)
            if category is None:
                raise ValidationError(
                    f"Invalid age category id: {category_id}"
                )

            seen_ids.add(category_id)

            category.title = age["title"]
            category.min_birth_year = age.get("min_birth_year")
            category.max_birth_year = age.get("max_birth_year")
            category.gender = age.get("gender")
            category.reporting_time = age.get("reporting_time")
            category.display_order = display_order
            to_update.append(category)
            session_links.append((category, linked_sessions))

        removed_ids = set(existing) - seen_ids
        if removed_ids:
            recruitment.age_categories.filter(
                id__in=removed_ids
            ).delete()

        if to_update:
            RecruitmentAgeCategory.objects.bulk_update(
                to_update,
                [
                    "title",
                    "min_birth_year",
                    "max_birth_year",
                    "gender",
                    "reporting_time",
                    "display_order",
                ]
            )

        if to_create:
            RecruitmentAgeCategory.objects.bulk_create(
                to_create
            )

        # WHERE EACH CATEGORY RUNS — written unconditionally, empty list
        # included: an edit that drops a category's dates (or a trial
        # switched to `all`, where the serializer clears them) has to clear
        # the stored links, not leave yesterday's centres behind.
        for category, linked_sessions in session_links:
            category.sessions.set(linked_sessions)

    @staticmethod
    def _category_sessions(age, sessions_by_ref):
        """
        One category payload row's ``session_refs`` as TrialSession rows.

        Empty means "runs at every centre" — the field's default reading, and
        what the serializer leaves behind on an `all`-mode trial.
        """
        sessions = []
        for ref in age.get("session_refs", []):
            session = sessions_by_ref.get(ref)
            if session is None:
                raise ValidationError(
                    "A category points at a trial date that isn't in "
                    "this trial."
                )
            sessions.append(session)
        return sessions

    # Which session columns count as the SCHEDULE moving, for
    # schedule_changed_fields and for voiding reminders. Split because the two
    # have different consequences: a date change invalidates a reminder, a
    # venue change does not (the player still turns up tomorrow).
    _SESSION_TIMING_FIELDS = frozenset({"date", "start_time", "end_time"})
    _SESSION_VENUE_FIELDS = frozenset(
        {"venue_name", "venue_link", "location", "city", "latitude", "longitude"}
    )

    @staticmethod
    def _clear_reminders(recruitment, moved_session_ids):
        """
        Void the evening-before reminder for everyone whose date just moved.

        A reminder that named a date the trial is no longer on is worse than
        no reminder: the player either turns up on the wrong day or stops
        trusting the next one. Clearing the stamp puts them back in
        ``send_trial_reminders``'s queue so the NEW date earns its own.

        WHO is affected depends on the mode. In choose_one an application
        names its own date, so only that date's applicants are touched. In
        `all` mode every confirmed applicant is coming to every date, so any
        date moving moves the trial for all of them.
        """
        if not moved_session_ids:
            return

        applications = RecruitmentApplication.objects.filter(
            recruitment=recruitment,
            trial_reminder_sent_at__isnull=False,
        )

        if recruitment.session_mode == Recruitment.SessionMode.CHOOSE_ONE:
            applications = applications.filter(session_id__in=moved_session_ids)

        applications.update(trial_reminder_sent_at=None)

    @staticmethod
    def _sync_trial_sessions(recruitment, sessions_data):
        """
        DIFF sync, not the delete-and-recreate the sibling helpers use — same
        reason ``_sync_age_categories`` diff-syncs, and just as load-bearing.

        Applications point at these rows (``RecruitmentApplication.session``),
        so recreating them on every edit would SET_NULL the date every
        applicant picked: an org fixing a typo in a venue would silently wipe
        which city each of its applicants said they were coming to. Instead:
        payload rows carrying an `id` are updated in place, rows without one
        are created, and rows the payload dropped are deleted.

        An `id` this recruitment does not own is REJECTED rather than adopted,
        so an edit can never steal another recruitment's date.

        Callers must follow this with ``_sync_trial_window``.

        Returns a ``SessionSync``. ``changes`` is the set of SCHEDULE-ish
        changes it made — which dates moved, which were added, removed or
        cancelled, and whether a per-date venue changed.
        ``update_recruitment`` surfaces it as ``schedule_changed_fields`` so
        the client can offer to tell the applicants, and the moved dates are
        also what clears each affected applicant's reminder stamp.

        ``sessions_by_ref`` maps every date in the payload to its stored row,
        by whichever handle the client used for it — its invented ``ref``
        and, for a row that had one, its id. ``_sync_age_categories`` reads
        it to resolve each category's ``session_refs``, which is why this
        helper has to run FIRST on both the create and the update path: on a
        new trial the sessions have no rows at all when the categories
        arrive.
        """
        existing = {
            str(session.id): session
            for session in recruitment.sessions.all()
        }

        seen_ids = set()
        to_create = []
        to_update = []
        changes = set()
        # Sessions whose DATE or TIME moved. The applicants attached to
        # these are the ones whose reminder is now about the wrong day.
        moved_session_ids = set()
        # Handle -> row, for the categories. New rows go in by ref only
        # (they have no id the client could have named them by yet); rows
        # the payload identified by id go in under BOTH, because that is
        # what the serializer accepts as a valid `session_refs` entry.
        sessions_by_ref = {}

        for idx, data in enumerate(sessions_data):
            raw_id = data.get("id")
            fields = RecruitmentService._session_fields(data, idx)
            ref = data.get("ref")

            if raw_id is None:
                session = TrialSession(recruitment=recruitment, **fields)
                to_create.append(session)
                changes.add("session_added")
                if ref:
                    sessions_by_ref[ref] = session
                continue

            session_id = str(raw_id)

            if session_id in seen_ids:
                raise ValidationError(
                    f"Duplicate trial date id: {session_id}"
                )

            session = existing.get(session_id)
            if session is None:
                raise ValidationError(
                    f"Invalid trial date id: {session_id}"
                )

            seen_ids.add(session_id)

            # Compare BEFORE overwriting: this is the only moment both the
            # stored and the incoming value exist together.
            for field, value in fields.items():
                if getattr(session, field) == value:
                    continue

                if field in RecruitmentService._SESSION_TIMING_FIELDS:
                    changes.add("session_date")
                    moved_session_ids.add(session.id)
                elif field in RecruitmentService._SESSION_VENUE_FIELDS:
                    changes.add("session_venue")
                elif field == "is_cancelled":
                    changes.add(
                        "session_cancelled" if value else "session_restored"
                    )
                    moved_session_ids.add(session.id)

            for field, value in fields.items():
                setattr(session, field, value)
            to_update.append(session)

            if ref:
                sessions_by_ref[ref] = session
            sessions_by_ref[session_id] = session

        removed_ids = set(existing) - seen_ids
        if removed_ids:
            changes.add("session_removed")
            # Their applications are about to lose the date they picked
            # (SET_NULL), so whatever reminder they were promised is void.
            RecruitmentApplication.objects.filter(
                session_id__in=removed_ids
            ).update(trial_reminder_sent_at=None)
            recruitment.sessions.filter(id__in=removed_ids).delete()

        if to_update:
            TrialSession.objects.bulk_update(
                to_update, list(RecruitmentService._SESSION_FIELDS)
            )

        if to_create:
            # The objects come back carrying their ids, so the refs already
            # in the map now point at written rows. The model uses UUID PKs,
            # which Django fills in before the INSERT, so this holds
            # regardless of the backend's returning support.
            TrialSession.objects.bulk_create(to_create)

        RecruitmentService._clear_reminders(
            recruitment, moved_session_ids
        )

        return SessionSync(
            changes=changes,
            sessions_by_ref=sessions_by_ref,
        )

    # The columns _sync_trial_sessions writes — one list, so a create and an
    # update can never write different sets.
    _SESSION_FIELDS = (
        "title",
        "date",
        "start_time",
        "end_time",
        "venue_name",
        "venue_link",
        "location",
        "city",
        "latitude",
        "longitude",
        "is_cancelled",
        "display_order",
    )

    @staticmethod
    def _session_fields(data, idx):
        """
        One payload row -> the column values for it.

        The venue block is resolved exactly the way the recruitment's own is
        (``_resolve_location``), so a per-date venue gets the same Location FK
        and therefore the same coordinate refresh. An absent block means "no
        venue of its own" — the session inherits the recruitment's.
        """
        location, location_fields = RecruitmentService._resolve_location(
            data.get("location")
        )

        return {
            "title": data.get("title", ""),
            "date": data["date"],
            "start_time": data.get("start_time"),
            "end_time": data.get("end_time"),
            "venue_name": data.get("venue_name", ""),
            "venue_link": data.get("venue_link", ""),
            "location": location,
            "city": location_fields["city"],
            "latitude": location_fields["latitude"],
            "longitude": location_fields["longitude"],
            "is_cancelled": data.get("is_cancelled", False),
            "display_order": data.get("display_order", idx),
        }

    @staticmethod
    def _sync_trial_window(recruitment):
        """
        Re-derive the two denormalized date columns from the non-cancelled
        sessions. Call after EVERY session write — create, update, cancel.

          event_date     the FIRST session's start (its time, or 23:59 when it
                         carries none — the date-only sentinel the wizard
                         writes; see the frontend's wizardDate.ts)
          trial_end_date 23:59:59 of the LAST session's day

        BOTH ARE BUILT IN ``recruitment.timezone`` and stored as the UTC
        instant — this is THE place the trial's calendar is resolved, and the
        reason every read of these columns is a plain UTC comparison with no
        timezone in it (``trial_window``). A London trial's end instant lands
        five and a half hours after an Indian one carrying the same calendar
        date, which is the whole point.

        No sessions at all, or every one cancelled, makes BOTH null — which
        is also why a player_looking recruitment, which never has sessions,
        carries neither.

        Writes only when something actually changed, so an edit that leaves
        the dates alone costs no UPDATE.
        """
        sessions = list(
            recruitment.sessions
            .filter(is_cancelled=False)
            .order_by("date", "start_time", "display_order")
        )

        # ``starts_at`` / ``ends_at`` read the zone off the parent, so hand
        # each row the instance we are already holding. Not just to save a
        # query per session: on an edit that CHANGED the timezone, the
        # in-memory value is the new one and a re-fetched parent would still
        # carry the old zone, writing a window for the country the org has
        # just moved away from.
        for session in sessions:
            session.recruitment = recruitment

        if sessions:
            event_date = sessions[0].starts_at
            trial_end_date = sessions[-1].ends_at
        else:
            event_date = None
            trial_end_date = None

        if (
            recruitment.event_date == event_date
            and recruitment.trial_end_date == trial_end_date
        ):
            return recruitment

        recruitment.event_date = event_date
        recruitment.trial_end_date = trial_end_date
        recruitment.save(update_fields=["event_date", "trial_end_date"])

        return recruitment

    @staticmethod
    def _sync_contacts(recruitment, contacts_data):
        recruitment.contacts.all().delete()

        contact_objs = [
            RecruitmentContact(
                recruitment=recruitment,
                name=contact.get("name", ""),
                contact_type=contact[
                    "contact_type"
                ],
                value=contact["value"],
            )
            for contact in contacts_data
        ]

        if contact_objs:
            RecruitmentContact.objects.bulk_create(
                contact_objs
            )

    @staticmethod
    def _sync_benefits(recruitment, benefits_data):
        recruitment.benefits.all().delete()

        benefit_objs = [
            RecruitmentBenefit(
                recruitment=recruitment,
                title=benefit["title"],
                icon_name=benefit.get(
                    "icon_name",
                    ""
                ),
                display_order=benefit.get(
                    "display_order",
                    idx
                )
            )
            for idx, benefit
            in enumerate(benefits_data)
        ]

        if benefit_objs:
            RecruitmentBenefit.objects.bulk_create(
                benefit_objs
            )

    @staticmethod
    def _sync_requirements(recruitment, requirements_data):
        recruitment.requirements.all().delete()

        requirement_objs = [
            RecruitmentRequirement(
                recruitment=recruitment,
                title=requirement["title"],
                is_mandatory=requirement.get(
                    "is_mandatory",
                    True
                ),
                display_order=requirement.get(
                    "display_order",
                    idx
                )
            )
            for idx, requirement
            in enumerate(requirements_data)
        ]

        if requirement_objs:
            RecruitmentRequirement.objects.bulk_create(
                requirement_objs
            )

    @staticmethod
    def _sync_eligibility_criteria(
        recruitment, eligibility_criteria_data
    ):
        # Plain replace-on-update: unlike age categories, nothing references
        # these rows, so recreating them costs nothing.
        recruitment.eligibility_criteria.all().delete()

        criteria_objs = [
            RecruitmentEligibilityCriteria(
                recruitment=recruitment,
                title=criteria["title"],
                display_order=criteria.get(
                    "display_order",
                    idx
                )
            )
            for idx, criteria
            in enumerate(eligibility_criteria_data)
        ]

        if criteria_objs:
            RecruitmentEligibilityCriteria.objects.bulk_create(
                criteria_objs
            )



