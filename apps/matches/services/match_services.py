"""
Write path for the Match Diary.

Views stay thin: they hand ``request.actor`` and the payload straight in and
every rule is applied here — players only, acting as themselves, own entries
only, the sport ↔ position and sport ↔ stat_field integrity checks, and the
scheduled/played invariant the DB also holds.

The first argument is the resolved ``core.actor.Actor``, not a User. "Your own
diary" is not just an ownership check, it also means *acting as yourself*: a
person acting through one of their organizations is not logging their own
matches, and only the actor knows which it was.

Nothing here silently drops a field. A client that sends a result on a fixture,
a stat that belongs to another sport, or a visibility the API does not accept
yet gets a 400 naming the problem. Dropping it would leave the developer with a
diary entry that is quietly missing what they sent.

Failures raise DRF exceptions so the message reaches the client unchanged:

  * PermissionDenied (403) — not a player, acting as an org, not your match
  * NotFound (404)         — no such live match
  * ValidationError (400)  — everything else (bad ids, foreign or retired stat
    fields, a fixture carrying a result, a played match being un-played, a
    played match without a score)
  * PlanError (403)        — one photo too many for the plan, or a NEW video
    link / goal detail on an account whose plan doesn't include them

THE SCORE DECIDES THE RESULT. A played match needs both teams' goals, and
win / draw / loss follows from them (from the shootout when a level match went
to one). A client's own ``result`` is ignored whenever there is a score. The
one exception is a sport with no Goals stat: see ``apps/matches/rules.py``.

A DOWNGRADE KEEPS WHAT IS THERE. The plan checks look only at what a write
ADDS: photos, a video link and goal details already on an entry stay, are still
returned, and can be removed, whatever the plan says now.
"""

import datetime
import logging
import uuid
from collections import Counter
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from rest_framework.exceptions import (
    NotFound,
    PermissionDenied,
    ValidationError,
)

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.careers.models import CareerEntry
from apps.matches import rules
from apps.matches.models import (
    MatchDiarySettings,
    MatchEntry,
    MatchEntryStat,
    MatchGoal,
    MatchPhoto,
    SportMatchStatField,
)
from services.storage.validators import (
    allowed_image_extensions,
    validate_media,
)
from apps.streaks.services.streak_service import MAX_STREAK_WEEKS, StreakService
from shared.tasks import delete_keys
from utils.background_jobs import enqueue
from apps.sports.models import Sport, SportPosition
from utils.validations import is_valid_uuid

logger = logging.getLogger(__name__)

SCORE_REQUIRED = "Add the score — your team's goals and the other team's."
PENALTIES_NEED_A_DRAW = (
    "Penalties only decide a match when the scores are level."
)
GOALS_OVER_SCORE = "Your goals can't be more than your team's score."
GOALS_AND_ASSISTS_OVER_SCORE = (
    "Your goals and assists together can't be more than your team's score."
)


class MatchService:

    # DecimalField(max_digits=8, decimal_places=2). Enforced here so an absurd
    # number is a 400 naming the stat, not a numeric-overflow 500 from the DB.
    MAX_STAT_VALUE = Decimal("999999.99")

    # Bounds the backward walk in the streak calculation (StreakService's).
    MAX_STREAK_WEEKS = MAX_STREAK_WEEKS

    # =================================================================
    # GUARDS
    # =================================================================

    @staticmethod
    def require_player(actor) -> User:
        """
        The single write gate. Returns the owning user, or raises
        PermissionDenied (→ 403) when the actor may not manage a match diary:
        signed out, acting as an organization, or a non-player role.

        Public because the write views call it *before* validating the body:
        someone who may not write at all should get 403, not a critique of a
        payload that was never going to be accepted. Every write here calls it
        again anyway, so the rule still lives in exactly one place.

        A deliberate copy of ``HighlightService.require_player`` rather than an
        import, for the reason ``CVService`` gives: the rules read the same
        today but they are about different features, and the refusal message
        has to name the one the player is looking at.
        """
        if actor is None:
            raise PermissionDenied(
                "You must be signed in to manage your match diary."
            )

        if actor.is_org:
            raise PermissionDenied(
                "Organizations do not have a match diary. Switch to your "
                "personal account to manage yours."
            )

        user = actor.user if actor.is_user else None

        if user is None:
            raise PermissionDenied(
                "You must be signed in to manage your match diary."
            )

        if user.role != User.Role.PLAYER:
            raise PermissionDenied(
                f"Only players have a match diary. Your account role is "
                f"{user.get_role_display().lower()}."
            )

        return user

    @staticmethod
    def _get_owned_match(user, match_id, *, lock=False) -> MatchEntry:
        """
        Load one live match and prove it belongs to ``user``. Missing, deleted
        and somebody else's are all 404 — deliberately indistinguishable.

        This is where the diary parts company with
        ``HighlightService._get_owned_highlight``, which answers 403 for
        another player's clip. A highlight is content other people are meant to
        see, so confirming one exists costs nothing. A diary is private, and a
        403 would tell whoever is walking ids that this one is real and belongs
        to someone — which is precisely what they were trying to learn.
        """
        if not is_valid_uuid(match_id):
            raise ValidationError(f"'{match_id}' is not a valid match id.")

        rows = MatchEntry.objects.all()
        if lock:
            rows = rows.select_for_update()

        match = rows.filter(
            id=match_id,
            user=user,
            is_deleted=False
        ).first()

        if match is None:
            raise NotFound("Match not found.")

        return match

    # =================================================================
    # FIELD RESOLUTION
    #
    # Each resolver accepts either a model instance or an id, so the shell and
    # any future internal caller can pass the object it already loaded while
    # the API passes what came off the wire.
    # =================================================================

    @staticmethod
    def _resolve_sport(value) -> Sport:
        """A match is always about one sport, and it has to be a real one."""
        if isinstance(value, Sport):
            return value

        if not value or not is_valid_uuid(value):
            raise ValidationError("A valid sport is required.")

        sport = Sport.objects.filter(id=value).first()

        if sport is None:
            raise ValidationError("That sport does not exist.")

        return sport

    @staticmethod
    def _resolve_position(sport, value):
        """
        The position played, when one was given. Proven to belong to the
        match's sport — a goalkeeper is not a cricket position, and attaching
        one would put a nonsense row in front of every recruiter who reads it.
        """
        if value in (None, ""):
            return None

        position = value if isinstance(value, SportPosition) else None

        if position is None:
            if not is_valid_uuid(value):
                raise ValidationError(
                    f"'{value}' is not a valid position id."
                )
            position = SportPosition.objects.filter(id=value).first()

        if position is None:
            raise ValidationError("That position no longer exists.")

        if position.sport_id != sport.id:
            raise ValidationError(
                f"{position.name} is not a {sport.name} position."
            )

        return position

    @staticmethod
    def _resolve_career_entry(user, value):
        """
        The club/academy stint this match belongs to, when one was given.

        Ownership is checked, not just existence: without this, a player could
        hang their matches off somebody else's career stint by guessing an id.
        A foreign id is a 400 rather than a 403 — it is a bad value in a body,
        and saying "that is not yours" would confirm the id exists.
        """
        if value in (None, ""):
            return None

        entry = value if isinstance(value, CareerEntry) else None

        if entry is None:
            if not is_valid_uuid(value):
                raise ValidationError(
                    f"'{value}' is not a valid career entry id."
                )
            entry = CareerEntry.objects.filter(id=value).first()

        if entry is None or entry.user_id != user.id:
            raise ValidationError(
                "That career entry is not one of yours."
            )

        return entry

    # =================================================================
    # FIELD CLEANING
    # =================================================================

    @staticmethod
    def _clean_choice(value, choices, label, default):
        """One of a TextChoices set, or the default when nothing was sent."""
        if value in (None, ""):
            return default

        if value not in choices.values:
            raise ValidationError(
                f"{label} must be one of: " + ", ".join(choices.values) + "."
            )

        return value

    @staticmethod
    def _clean_date(value):
        """The day the match was (or will be) played. Always required."""
        if value in (None, ""):
            raise ValidationError("A match date is required.")

        if isinstance(value, datetime.datetime):
            return value.date()

        if isinstance(value, datetime.date):
            return value

        parsed = parse_date(str(value))
        if parsed is None:
            raise ValidationError(
                f"'{value}' is not a valid date. Use YYYY-MM-DD."
            )

        return parsed

    @staticmethod
    def _clean_time(value):
        """Kick-off, when the player bothered to set one."""
        if value in (None, ""):
            return None

        if isinstance(value, datetime.time):
            return value

        parsed = parse_time(str(value))
        if parsed is None:
            raise ValidationError(
                f"'{value}' is not a valid time. Use HH:MM."
            )

        return parsed

    @staticmethod
    def _clean_text(value, field_name, label):
        """Trim a free-text field and hold it to its column width."""
        text = (value or "").strip()
        max_length = MatchEntry._meta.get_field(field_name).max_length

        if max_length and len(text) > max_length:
            raise ValidationError(
                f"{label} cannot be longer than {max_length} characters."
            )

        return text

    @staticmethod
    def _clean_minutes(value):
        """
        Minutes played. ``minutes_played`` is a PositiveIntegerField, which
        Postgres backs with its own check constraint — catching a negative here
        turns a 500 into a sentence the player can act on.
        """
        if value in (None, ""):
            return None

        try:
            minutes = int(value)
        except (TypeError, ValueError):
            raise ValidationError("Minutes played must be a whole number.")

        if minutes < 0:
            raise ValidationError("Minutes played cannot be negative.")

        return minutes

    @staticmethod
    def _clean_self_rating(value):
        """
        The player's own 1-5 mark. Mirrors the ``match_entry_valid_self_rating``
        check constraint, which would otherwise fail the insert with a 500.
        """
        if value in (None, ""):
            return None

        try:
            rating = int(value)
        except (TypeError, ValueError):
            raise ValidationError("Your rating must be a whole number from 1 to 5.")

        if rating < 1 or rating > 5:
            raise ValidationError("Your rating must be from 1 to 5.")

        return rating

    @staticmethod
    def _clean_photo(user, payload):
        """
        The optional match photo, as a ``(url, public_id)`` pair.

        Returns None when the payload said nothing about a photo, so an update
        can tell "leave it alone" from "clear it" (both keys sent empty).

        The two columns are meaningless apart — a URL with no public_id can
        never be cleaned up, and a public_id with no URL renders nothing — so
        one without the other is rejected rather than half-stored. The asset is
        then run through the shared ``validate_media``, which proves it is a
        stored file under this user's own ``users/<id>/`` prefix: without
        that, a player could attach anybody's uploaded image by pasting its URL.
        """
        if "photo_url" not in payload and "photo_public_id" not in payload:
            return None

        url = (payload.get("photo_url") or "").strip()
        public_id = (payload.get("photo_public_id") or "").strip()

        if not url and not public_id:
            return "", ""

        if not url or not public_id:
            raise ValidationError(
                "Send both photo_url and photo_public_id, or neither."
            )

        return MatchService._check_photo(user, url, public_id)

    @staticmethod
    def _check_photo(user, url, public_id):
        """One ``(url, public_id)`` pair, proven to be this player's own image."""
        max_url = MatchPhoto._meta.get_field("url").max_length
        max_public_id = MatchPhoto._meta.get_field("public_id").max_length

        if len(url) > max_url:
            raise ValidationError(
                f"The photo URL cannot be longer than {max_url} characters."
            )

        if len(public_id) > max_public_id:
            raise ValidationError(
                f"The photo id cannot be longer than {max_public_id} characters."
            )

        try:
            validate_media(
                user=user,
                url=url,
                public_id=public_id,
                allowed_extensions=allowed_image_extensions(),
            )
        except ValueError as exc:
            raise ValidationError(f"Match photo: {exc}")

        return url, public_id

    @staticmethod
    def _wanted_photos(user, payload, current):
        """
        The entry's photos after this write, as ``[(url, public_id), ...]``, or
        None when the payload said nothing about them.

        ``photos`` is the whole list, replace-on-update like ``stats``. An older
        client sends the single ``photo_url`` / ``photo_public_id`` pair
        instead, on every save: that pair is the FIRST photo, so it replaces or
        clears that one and leaves any others alone.
        """
        if "photos" in payload:
            raw = payload["photos"] or []
            if not isinstance(raw, (list, tuple)):
                raise ValidationError("Photos must be a list.")

            wanted = []
            for item in raw:
                if not isinstance(item, dict):
                    raise ValidationError("Each photo needs a url and a public_id.")
                url = (item.get("url") or "").strip()
                public_id = (item.get("public_id") or "").strip()
                if not url or not public_id:
                    raise ValidationError("Each photo needs a url and a public_id.")
                wanted.append(MatchService._check_photo(user, url, public_id))

            if len({public_id for _, public_id in wanted}) != len(wanted):
                raise ValidationError("The same photo cannot be added twice.")
            return wanted

        pair = MatchService._clean_photo(user, payload)
        if pair is None:
            return None
        rest = current[1:]
        if pair == ("", ""):
            return rest
        return [pair] + [photo for photo in rest if photo[1] != pair[1]]

    @staticmethod
    def _check_photo_limit(account, wanted, current) -> None:
        """The plan's photos per match, asked only when this write ADDS one."""
        had = {public_id for _, public_id in current}
        if all(public_id in had for _, public_id in wanted):
            return

        key = FeatureKey.PERSON_MATCH_PHOTOS
        if entitlements.check_limit(
            account, key, len(wanted) - 1, ceiling=rules.MAX_PHOTOS
        ) == entitlements.CEILING:
            limit = entitlements.effective_limit(
                account, key, ceiling=rules.MAX_PHOTOS
            )
            raise ValidationError(f"You can add up to {limit} photos per match.")

    # =================================================================
    # THE SCORE, AND WHAT HANGS OFF IT
    # =================================================================

    @staticmethod
    def _clean_count(value, label, maximum, minimum=0):
        """A small whole number from ``minimum`` to ``maximum``, or None."""
        if value in (None, ""):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValidationError(f"{label} must be a whole number.")
        if number < minimum or number > maximum:
            raise ValidationError(
                f"{label} must be from {minimum} to {maximum}."
            )
        return number

    @staticmethod
    def _clean_bool(value, label) -> bool:
        if value is None:
            return False
        if not isinstance(value, bool):
            raise ValidationError(f"{label} must be true or false.")
        return value

    @staticmethod
    def _clean_video_url(value) -> str:
        """Any https link. It is stored and opened by the player, never fetched."""
        url = (value or "").strip()
        if not url:
            return ""
        if len(url) > MatchEntry._meta.get_field("video_url").max_length:
            raise ValidationError("The video link is too long.")
        try:
            URLValidator(schemes=["https"])(url)
        except DjangoValidationError:
            raise ValidationError(
                "Add a full video link that starts with https://"
            )
        return url

    @staticmethod
    def _clean_timezone(value) -> str:
        default = MatchEntry._meta.get_field("timezone").default
        if value in (None, ""):
            return default
        # Imported here: the diary does not otherwise know training.
        from apps.training.models import timezone_loads

        if (
            not isinstance(value, str)
            or len(value) > 64
            or not timezone_loads(value)
        ):
            raise ValidationError("Choose a valid timezone.")
        return value

    @staticmethod
    def _clean_client_ref(value):
        if value in (None, ""):
            return None
        if not is_valid_uuid(value):
            raise ValidationError("client_ref must be a UUID.")
        return uuid.UUID(str(value))

    # wire key → (label, choices). Blank clears these, except the format,
    # which always has a value.
    _CHOICE_FIELDS = {
        "venue_type": ("Venue type", MatchEntry.VenueType),
        "match_format": ("Format", MatchEntry.MatchFormat),
        "appearance": ("Started or came on", MatchEntry.Appearance),
    }
    _TEXT_FIELDS = {
        "team_name": "Team name",
        "competition_name": "Competition name",
        "venue": "Venue",
    }
    _COUNT_FIELDS = {
        "team_score": ("Your team's score", rules.MAX_SCORE),
        "opponent_score": ("The other team's score", rules.MAX_SCORE),
        "team_penalties": ("Your team's penalties", rules.MAX_PENALTIES),
        "opponent_penalties": ("The other team's penalties", rules.MAX_PENALTIES),
    }
    _BOOL_FIELDS = {
        "decided_on_penalties": "Decided on penalties",
        "is_captain": "Captain",
        "is_player_of_match": "Player of the match",
    }

    @staticmethod
    def _apply_details(entry, payload) -> None:
        """
        The fields create and update treat alike: only the keys present in the
        payload are touched, so a create starts from the model's defaults.
        """
        for name, (label, choices) in MatchService._CHOICE_FIELDS.items():
            if name in payload:
                setattr(entry, name, MatchService._clean_choice(
                    payload[name], choices, label,
                    MatchEntry._meta.get_field(name).get_default() or "",
                ))
        for name, label in MatchService._TEXT_FIELDS.items():
            if name in payload:
                setattr(entry, name, MatchService._clean_text(
                    payload[name], name, label
                ))
        for name, (label, maximum) in MatchService._COUNT_FIELDS.items():
            if name in payload:
                setattr(entry, name, MatchService._clean_count(
                    payload[name], label, maximum
                ))
        for name, label in MatchService._BOOL_FIELDS.items():
            if name in payload:
                setattr(entry, name, MatchService._clean_bool(payload[name], label))

        # "It wasn't decided on penalties after all" takes the shootout with
        # it, unless the same body also sends one (which is then refused).
        if payload.get("decided_on_penalties") is False:
            if payload.get("team_penalties") is None:
                entry.team_penalties = None
            if payload.get("opponent_penalties") is None:
                entry.opponent_penalties = None

    @staticmethod
    def _settle_score(entry) -> None:
        """
        Hold a PLAYED entry to a complete score and derive its result. An entry
        of a sport that has no Goals stat may have no score at all; its result
        is then the one the player chose.
        """
        if entry.status != MatchEntry.Status.PLAYED:
            return

        team, opponent = entry.team_score, entry.opponent_score
        pens = (entry.team_penalties, entry.opponent_penalties)

        if team is None and opponent is None:
            if (
                entry.decided_on_penalties
                or pens != (None, None)
                or rules.scored_in_goals(entry.sport_id)
            ):
                raise ValidationError(SCORE_REQUIRED)
            return

        if team is None or opponent is None:
            raise ValidationError(SCORE_REQUIRED)

        if entry.decided_on_penalties:
            if team != opponent:
                raise ValidationError(PENALTIES_NEED_A_DRAW)
            if None in pens:
                raise ValidationError("Add the penalty score for both teams.")
            if pens[0] == pens[1]:
                raise ValidationError(
                    "A penalty shootout has a winner — the two penalty scores "
                    "can't be the same."
                )
        elif pens != (None, None):
            raise ValidationError(
                PENALTIES_NEED_A_DRAW if team != opponent
                else "Turn on “Decided on penalties” to add the penalty score."
            )

        entry.result = rules.result_of(
            team, opponent, entry.decided_on_penalties, *pens
        )

    @staticmethod
    def _stat_logged(entry, stats, name) -> int:
        """
        One named stat after this write (``stats`` None = the stored ones), 0
        when it isn't there. Matched by name, case-insensitively, like rules.
        """
        if stats is None:
            value = entry.stats.filter(
                stat_field__name__iexact=name
            ).values_list("value", flat=True).first()
            return int(value or 0)
        for field, value in stats:
            if field.name.lower() == name.lower():
                return int(value)
        return 0

    @staticmethod
    def _goals_logged(entry, stats) -> int:
        """The Goals stat after this write (``stats`` None = the stored ones)."""
        return MatchService._stat_logged(entry, stats, rules.GOALS_STAT)

    @staticmethod
    def _has_goals_and_assists(sport_id) -> bool:
        """Does this sport record BOTH an active Goals and an active Assists stat? One query."""
        names = {
            name.lower()
            for name in SportMatchStatField.objects.filter(
                Q(name__iexact=rules.GOALS_STAT) | Q(name__iexact=rules.ASSISTS_STAT),
                sport_id=sport_id,
                is_active=True,
            ).values_list("name", flat=True)
        }
        return {rules.GOALS_STAT.lower(), rules.ASSISTS_STAT.lower()} <= names

    @staticmethod
    def _clean_goals(raw) -> list:
        """``[{method, minute}]`` → ``[(method, minute), ...]``, in order."""
        if raw in (None, ""):
            return []
        if not isinstance(raw, (list, tuple)):
            raise ValidationError("Goal details must be a list.")
        goals = []
        for index, item in enumerate(raw, start=1):
            method = item.get("method") if isinstance(item, dict) else None
            if method not in MatchGoal.Method.values:
                raise ValidationError(f"Choose how goal {index} was scored.")
            goals.append((method, MatchService._clean_count(
                item.get("minute"), f"Goal {index}'s minute", 130, minimum=1
            )))
        return goals

    @staticmethod
    def _check_goals(entry, stats, goals, stored_goals) -> None:
        """
        My goals ≤ the team's, my goals + assists ≤ the team's (a sport with
        both stats), and no more goal details than my goals.
        """
        logged = MatchService._goals_logged(entry, stats)
        if entry.team_score is not None and logged > entry.team_score:
            raise ValidationError(GOALS_OVER_SCORE)

        # A player can't score AND assist the same goal, and an assist is
        # always on one of the team's goals, so each team goal gives this
        # player at most one of the two: goals + assists ≤ the team's score.
        # Only for a sport that records both stats, where an assist means one
        # per goal (football). A sport that allows more than one assist per
        # goal must NOT get this rule. After the goals check, so a goals-only
        # problem keeps its own sentence. No score (a fixture, cricket) → no
        # limit. The shootout never counts: team_score is the match's score.
        if (
            entry.team_score is not None
            and MatchService._has_goals_and_assists(entry.sport_id)
        ):
            assists = MatchService._stat_logged(entry, stats, rules.ASSISTS_STAT)
            if logged + assists > entry.team_score:
                raise ValidationError(GOALS_AND_ASSISTS_OVER_SCORE)

        details = len(stored_goals if goals is None else goals)
        if details > logged:
            raise ValidationError(
                "There are more goal details than goals. Remove one, or add "
                "the goal first."
            )

    @staticmethod
    def _check_plan(account, *, video_url, stored_video, goals, stored_goals):
        """
        The two switches, for NEW values only. A video link is new when it
        isn't the stored one; goal details are new when a (method, minute) is
        there that wasn't. Clearing or keeping what is there is always allowed.
        """
        if video_url and video_url != stored_video:
            entitlements.require(account, FeatureKey.PERSON_MATCH_VIDEO_LINK)
        if goals and Counter(goals) - Counter(stored_goals):
            entitlements.require(account, FeatureKey.PERSON_MATCH_GOAL_DETAILS)

    @staticmethod
    def _write_photos(entry, wanted) -> list:
        """
        Make the entry's photos exactly ``wanted``, in that order. Returns the
        object keys no longer used. (The caller mirrors the first one onto the
        entry's old columns, in the save it makes anyway.)
        """
        stored = {photo.public_id: photo for photo in entry.photos.all()}
        keep = {public_id for _, public_id in wanted}
        dropped = [key for key in stored if key not in keep]
        if dropped:
            entry.photos.filter(public_id__in=dropped).delete()

        for order, (url, public_id) in enumerate(wanted):
            photo = stored.get(public_id)
            if photo is None:
                MatchPhoto.objects.create(
                    match_entry=entry, url=url, public_id=public_id, order=order
                )
            elif photo.order != order or photo.url != url:
                photo.order, photo.url = order, url
                photo.save(update_fields=["order", "url"])

        return dropped

    @staticmethod
    def _write_goals(entry, goals) -> None:
        entry.goals.all().delete()
        MatchGoal.objects.bulk_create([
            MatchGoal(match_entry=entry, method=method, minute=minute, order=order)
            for order, (method, minute) in enumerate(goals)
        ])

    @staticmethod
    def _reject_visibility(payload) -> None:
        """
        ``MatchEntry.visibility`` ships in the schema but is not part of the v1
        API (see the field's comment). A client sending it believes its diary
        can be shared; answering 201 and storing PRIVATE anyway would let that
        belief survive all the way to a player thinking their coach can read
        this.
        """
        if "visibility" in payload:
            raise ValidationError(
                "Match visibility cannot be set yet — every entry in your "
                "diary is private."
            )

    # =================================================================
    # STATS
    # =================================================================

    @staticmethod
    def _clean_stat_value(stat_field, raw, index) -> Decimal:
        """
        One stat's number, held to the catalog's own rules.

        ``value_type`` is what makes the shared DecimalField column safe: an
        INTEGER field rejects 2.5 here rather than storing it and letting the
        season total come out in half-goals.
        """
        if raw in (None, ""):
            raise ValidationError(
                f"stats[{index}]: {stat_field.name} needs a value."
            )

        try:
            value = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError(
                f"stats[{index}]: {stat_field.name} must be a number."
            )

        # Decimal("nan") and Decimal("inf") parse cleanly and would reach the DB.
        if not value.is_finite():
            raise ValidationError(
                f"stats[{index}]: {stat_field.name} must be a number."
            )

        if value < 0:
            raise ValidationError(
                f"stats[{index}]: {stat_field.name} cannot be negative."
            )

        if value > MatchService.MAX_STAT_VALUE:
            raise ValidationError(
                f"stats[{index}]: {stat_field.name} cannot be more than "
                f"{MatchService.MAX_STAT_VALUE}."
            )

        if stat_field.value_type == SportMatchStatField.ValueType.INTEGER:
            if value != value.to_integral_value():
                raise ValidationError(
                    f"stats[{index}]: {stat_field.name} must be a whole number."
                )

        return value.quantize(Decimal("0.01"))

    @staticmethod
    def _resolve_stats(sport, raw_stats) -> list:
        """
        Turn ``[{"stat_field": <id>, "value": <number>}, ...]`` into
        ``[(SportMatchStatField, Decimal), ...]``, proving every field is real,
        belongs to ``sport``, and is still being recorded.

        One query however many stats were sent.

        A repeated ``stat_field`` is a 400 rather than last-one-wins: the
        unique constraint means only one of them could survive anyway, and a
        client that sends "Goals: 1" and "Goals: 2" has a bug worth seeing —
        silently keeping the second is how a player ends up disputing their own
        season total.
        """
        if raw_stats in (None, ""):
            return []

        if not isinstance(raw_stats, (list, tuple)):
            raise ValidationError(
                "Stats must be a list of {stat_field, value} objects."
            )

        wanted = []
        seen = set()

        for index, item in enumerate(raw_stats):
            if not isinstance(item, dict):
                raise ValidationError(
                    f"stats[{index}]: expected an object with a stat_field "
                    f"and a value."
                )

            raw_id = item.get("stat_field")
            if not is_valid_uuid(raw_id):
                raise ValidationError(
                    f"stats[{index}]: '{raw_id}' is not a valid stat field id."
                )

            field_id = uuid.UUID(str(raw_id))
            if field_id in seen:
                raise ValidationError(
                    f"stats[{index}]: the same stat cannot be sent twice."
                )
            seen.add(field_id)

            wanted.append((index, field_id, item.get("value")))

        fields = {
            field.id: field
            for field in SportMatchStatField.objects.filter(id__in=seen)
        }

        resolved = []

        for index, field_id, raw_value in wanted:
            field = fields.get(field_id)

            if field is None:
                raise ValidationError(
                    f"stats[{index}]: that stat no longer exists."
                )

            if field.sport_id != sport.id:
                raise ValidationError(
                    f"stats[{index}]: {field.name} is not a {sport.name} stat."
                )

            if not field.is_active:
                raise ValidationError(
                    f"stats[{index}]: {field.name} is no longer being recorded."
                )

            resolved.append(
                (field, MatchService._clean_stat_value(field, raw_value, index))
            )

        return resolved

    @staticmethod
    def _write_stats(entry, stats) -> None:
        """
        Replace-on-update for the entry's stats: drop what is there and
        bulk_create the incoming set, the same shape
        ``RecruitmentService._sync_positions`` uses for its nested children. On
        a create the delete is a no-op, so both paths share one code path and
        cannot drift.

        Only ever called when the caller actually sent a ``stats`` key — an
        absent key means "leave them alone", not "delete them all".
        """
        entry.stats.all().delete()

        if stats:
            MatchEntryStat.objects.bulk_create([
                MatchEntryStat(
                    match_entry=entry,
                    stat_field=field,
                    value=value,
                )
                for field, value in stats
            ])

    # =================================================================
    # THE SCHEDULED/PLAYED INVARIANT
    # =================================================================

    @staticmethod
    def _assert_scheduled_is_blank(entry, stat_count, goal_count) -> None:
        """
        A fixture has not happened yet, so it cannot carry a score, a result,
        minutes, a rating, stats, or anything else about how it went. Where,
        when, against whom, in what competition, notes and photos are fine.

        The DB holds this too (``match_entry_scheduled_has_no_result``), and
        deliberately: a row saying a future match was won is worse than a
        rejected write. This check exists so the client gets a sentence instead
        of an IntegrityError, and so it also covers stats, which live in
        another table and are past the constraint's reach.
        """
        if entry.status != MatchEntry.Status.SCHEDULED:
            return

        offenders = []
        if entry.result and entry.result != MatchEntry.Result.NA:
            offenders.append("a result")
        if entry.team_score is not None or entry.opponent_score is not None:
            offenders.append("a score")
        if (
            entry.decided_on_penalties
            or entry.team_penalties is not None
            or entry.opponent_penalties is not None
        ):
            offenders.append("penalties")
        if entry.minutes_played is not None:
            offenders.append("minutes played")
        if entry.self_rating is not None:
            offenders.append("a rating")
        if stat_count:
            offenders.append("stats")
        if goal_count:
            offenders.append("goal details")
        if entry.appearance:
            offenders.append("started or came on")
        if entry.is_captain:
            offenders.append("a captain mark")
        if entry.is_player_of_match:
            offenders.append("a player of the match award")
        if entry.video_url:
            offenders.append("a video link")

        if offenders:
            raise ValidationError(
                f"A scheduled match cannot have {', '.join(offenders)}. "
                f"Add those when you mark it as played."
            )

    # =================================================================
    # CREATE
    # =================================================================

    @staticmethod
    def create_match(actor, **payload) -> MatchEntry:
        """:meth:`create_or_get`, for callers that only want the entry."""
        return MatchService.create_or_get(actor, **payload)[0]

    @staticmethod
    def create_or_get(actor, **payload) -> tuple:
        """
        Log one match — either one already played, or a fixture to come.
        Returns ``(entry, created)``.

        ``payload`` accepts: ``sport`` (required), ``date`` (required),
        ``status``, ``kickoff_time``, ``opponent_name``, ``match_type``,
        ``minutes_played``, ``position``, ``self_rating``, ``notes``,
        ``career_entry``, ``team_name``, ``venue_type``, ``match_format``,
        ``competition_name``, ``venue``, ``appearance``, ``is_captain``,
        ``is_player_of_match``, ``video_url``, ``timezone``, ``client_ref``,
        the score (``team_score`` + ``opponent_score``, required when played;
        ``decided_on_penalties`` with ``team_penalties`` +
        ``opponent_penalties``), ``photos`` as ``[{url, public_id}]`` (or the
        older ``photo_url`` + ``photo_public_id``), ``goals`` as ``[{method,
        minute}]``, and ``stats`` as ``[{"stat_field": <id>, "value": n}]``.
        ``result`` is still accepted and only counts without a score.

        ``client_ref`` MAKES A RETRY SAFE. An entry this player already made
        with that ref is returned as it is, with ``created`` False — a deleted
        one included: a phone resending a match must not bring back one the
        player has deleted since. The unique constraint settles two requests
        racing with the same ref.

        The entry, its stats, photos and goal details are written in one
        transaction, so a rejected stat leaves no half-logged match behind. A
        played entry then moves the streak inside that same transaction.
        """
        user = MatchService.require_player(actor)
        MatchService._reject_visibility(payload)

        client_ref = MatchService._clean_client_ref(payload.get("client_ref"))
        if client_ref is not None:
            existing = MatchEntry.objects.filter(
                user=user, client_ref=client_ref
            ).first()
            if existing is not None:
                return existing, False

        sport = MatchService._resolve_sport(payload.get("sport"))
        stats = MatchService._resolve_stats(sport, payload.get("stats"))
        goals = MatchService._clean_goals(payload.get("goals"))
        photos = MatchService._wanted_photos(user, payload, []) or []

        entry = MatchEntry(
            user=user,
            sport=sport,
            status=MatchService._clean_choice(
                payload.get("status"),
                MatchEntry.Status,
                "Status",
                MatchEntry.Status.PLAYED,
            ),
            date=MatchService._clean_date(payload.get("date")),
            kickoff_time=MatchService._clean_time(payload.get("kickoff_time")),
            opponent_name=MatchService._clean_text(
                payload.get("opponent_name"), "opponent_name", "Opponent name"
            ),
            match_type=MatchService._clean_choice(
                payload.get("match_type"),
                MatchEntry.MatchType,
                "Match type",
                # The model's default (friendly), not a second opinion of it.
                MatchEntry._meta.get_field("match_type").default,
            ),
            result=MatchService._clean_choice(
                payload.get("result"),
                MatchEntry.Result,
                "Result",
                MatchEntry.Result.NA,
            ),
            minutes_played=MatchService._clean_minutes(
                payload.get("minutes_played")
            ),
            position=MatchService._resolve_position(
                sport, payload.get("position")
            ),
            self_rating=MatchService._clean_self_rating(
                payload.get("self_rating")
            ),
            notes=(payload.get("notes") or "").strip(),
            career_entry=MatchService._resolve_career_entry(
                user, payload.get("career_entry")
            ),
            video_url=MatchService._clean_video_url(payload.get("video_url")),
            timezone=MatchService._clean_timezone(payload.get("timezone")),
            client_ref=client_ref,
        )
        MatchService._apply_details(entry, payload)

        MatchService._assert_scheduled_is_blank(entry, len(stats), len(goals))
        MatchService._settle_score(entry)
        MatchService._check_goals(entry, stats, goals, [])

        account = entitlements.account_for_user(user)
        MatchService._check_plan(
            account,
            video_url=entry.video_url, stored_video="",
            goals=goals, stored_goals=[],
        )
        MatchService._check_photo_limit(account, photos, [])
        if photos:
            entry.photo_url, entry.photo_public_id = photos[0]

        try:
            with transaction.atomic():
                entry.save()

                if stats:
                    MatchService._write_stats(entry, stats)
                if goals:
                    MatchService._write_goals(entry, goals)
                if photos:
                    MatchService._write_photos(entry, photos)

                if entry.status == MatchEntry.Status.PLAYED:
                    MatchService.recompute_streak(user)
        except IntegrityError:
            # Two sends of one offline entry, at the same moment: the other
            # request won the unique constraint, so its row is the answer.
            winner = (
                MatchEntry.objects.filter(user=user, client_ref=client_ref).first()
                if client_ref is not None else None
            )
            if winner is None:
                raise
            return winner, False

        return entry, True

    # =================================================================
    # UPDATE
    # =================================================================

    @staticmethod
    @transaction.atomic
    def update_match(actor, match_id, **payload) -> MatchEntry:
        """
        Edit one of the player's own matches. PATCH semantics — only the keys
        actually present in ``payload`` are touched.

        The path this mainly serves is promoting a fixture: one call carrying
        ``status="played"`` alongside the result, minutes, rating and stats.
        That is the whole reason a fixture and a report are one row.

        Two rules are worth knowing before you send a PATCH:

          * ``stats`` is replace-on-update. Sending the key replaces the whole
            set; leaving it out leaves the existing stats alone. There is no
            way to edit one stat in place, because the client always holds the
            full form anyway.
          * Moving a played match back to scheduled is REJECTED, not applied.
            It would have to throw away the result, minutes, rating and stats
            already logged, and silently deleting a player's own record of a
            match is worse than an error telling them to delete the match.

        Changing the sport is allowed while the entry has no stats; once it
        does, the new sport's catalog cannot describe them, so the client has
        to resend ``stats`` (an empty list is fine) in the same PATCH. The
        position is dropped when the sport moves and no new one was sent — the
        old one belongs to a sport this match is no longer about.

        A match logged before scores existed is readable for ever, but the
        first edit of one has to add its score, like any other played match.

        The row is locked for the whole write: the save below writes every
        column, and the reminder job may be stamping one of them.
        """
        user = MatchService.require_player(actor)
        MatchService._reject_visibility(payload)

        entry = MatchService._get_owned_match(user, match_id, lock=True)

        if not payload:
            raise ValidationError("Nothing to update.")

        was_played = entry.status == MatchEntry.Status.PLAYED
        previous_time = (entry.date, entry.kickoff_time)
        stored_video = entry.video_url
        stored_goals = [(goal.method, goal.minute) for goal in entry.goals.all()]
        stored_photos = [
            (photo.url, photo.public_id) for photo in entry.photos.all()
        ]

        # ── sport, and everything that hangs off it ───────────────────
        sport = entry.sport
        sport_changed = False

        if "sport" in payload:
            sport = MatchService._resolve_sport(payload["sport"])
            sport_changed = sport.id != entry.sport_id

        replace_stats = "stats" in payload
        stats = (
            MatchService._resolve_stats(sport, payload["stats"])
            if replace_stats
            else None
        )

        if sport_changed and not replace_stats and entry.stats.exists():
            raise ValidationError(
                "Changing the sport would leave stats that do not belong to "
                "it. Send stats again (or an empty list) with the new sport."
            )

        if "position" in payload:
            entry.position = MatchService._resolve_position(
                sport, payload["position"]
            )
        elif sport_changed:
            entry.position = None

        entry.sport = sport

        # ── status ───────────────────────────────────────────────────
        if "status" in payload:
            status = MatchService._clean_choice(
                payload["status"],
                MatchEntry.Status,
                "Status",
                entry.status,
            )

            if was_played and status == MatchEntry.Status.SCHEDULED:
                raise ValidationError(
                    "A match you have already played cannot be moved back to "
                    "scheduled — the result, minutes, rating and stats you "
                    "logged would have to be thrown away. Delete the match "
                    "instead, or change its date."
                )

            entry.status = status

        # ── plain fields ─────────────────────────────────────────────
        if "date" in payload:
            entry.date = MatchService._clean_date(payload["date"])

        if "kickoff_time" in payload:
            entry.kickoff_time = MatchService._clean_time(payload["kickoff_time"])

        if "opponent_name" in payload:
            entry.opponent_name = MatchService._clean_text(
                payload["opponent_name"], "opponent_name", "Opponent name"
            )

        if "match_type" in payload:
            entry.match_type = MatchService._clean_choice(
                payload["match_type"],
                MatchEntry.MatchType,
                "Match type",
                entry.match_type,
            )

        if "result" in payload:
            entry.result = MatchService._clean_choice(
                payload["result"],
                MatchEntry.Result,
                "Result",
                MatchEntry.Result.NA,
            )

        if "minutes_played" in payload:
            entry.minutes_played = MatchService._clean_minutes(
                payload["minutes_played"]
            )

        if "self_rating" in payload:
            entry.self_rating = MatchService._clean_self_rating(
                payload["self_rating"]
            )

        if "notes" in payload:
            entry.notes = (payload["notes"] or "").strip()

        if "career_entry" in payload:
            entry.career_entry = MatchService._resolve_career_entry(
                user, payload["career_entry"]
            )

        if "video_url" in payload:
            entry.video_url = MatchService._clean_video_url(payload["video_url"])

        MatchService._apply_details(entry, payload)

        goals = (
            MatchService._clean_goals(payload["goals"])
            if "goals" in payload else None
        )
        photos = MatchService._wanted_photos(user, payload, stored_photos)

        # The merged state, not the payload: a fixture stays clean whether the
        # offending value arrived in this PATCH or was somehow already there.
        MatchService._assert_scheduled_is_blank(
            entry,
            len(stats) if replace_stats else entry.stats.count(),
            len(stored_goals if goals is None else goals),
        )
        MatchService._settle_score(entry)
        MatchService._check_goals(entry, stats, goals, stored_goals)

        account = entitlements.account_for_user(user)
        MatchService._check_plan(
            account,
            video_url=entry.video_url, stored_video=stored_video,
            goals=goals, stored_goals=stored_goals,
        )
        if photos is not None:
            MatchService._check_photo_limit(account, photos, stored_photos)
            entry.photo_url, entry.photo_public_id = (
                photos[0] if photos else ("", "")
            )

        if (entry.date, entry.kickoff_time) != previous_time:
            MatchService._rearm_reminder(entry)

        # Full save: too many fields are conditionally touched for
        # update_fields to be worth the risk of forgetting one.
        entry.save()

        if replace_stats:
            MatchService._write_stats(entry, stats)
        if goals is not None:
            MatchService._write_goals(entry, goals)
        dropped = (
            MatchService._write_photos(entry, photos) if photos is not None else []
        )

        # Covers every case the streak cares about: a fixture promoted to
        # played, a played entry's date moved, and a played entry edited at
        # all (cheap enough, and one query decides the whole thing).
        if was_played or entry.status == MatchEntry.Status.PLAYED:
            MatchService.recompute_streak(user)

        # Those images are now unreferenced. enqueue defers to commit itself,
        # so a storage outage cannot fail an edit that has already committed —
        # and the delete retries instead of orphaning the object.
        if dropped:
            enqueue(delete_keys, (dropped,))

        return entry

    @staticmethod
    def _rearm_reminder(entry) -> None:
        """
        A fixture moved to a time whose reminder is still ahead earns its own,
        as a moved trial does. Moving one that is already due changes nothing:
        the player was asked once.
        """
        from apps.matches.services.reminder_jobs import due_at

        if (
            entry.status == MatchEntry.Status.SCHEDULED
            and entry.result_reminder_sent_at is not None
            and due_at(entry) > timezone.now()
        ):
            entry.result_reminder_sent_at = None

    # =================================================================
    # DELETE
    # =================================================================

    @staticmethod
    def delete_match(actor, match_id) -> MatchEntry:
        """
        Soft delete one match, consistent with posts, messages and highlights.

        The row survives with ``is_deleted``; its photos do not. There is no
        undelete, so the object would otherwise sit in the bucket forever — the
        consequence is that a soft-deleted row keeps a ``photo_url`` pointing
        at nothing, which is correct exactly as long as nothing ever reads a
        deleted entry back.

        The cleanup is deferred to after commit and never allowed to raise: a
        storage failure must not fail — or roll back — the delete.
        """
        user = MatchService.require_player(actor)
        entry = MatchService._get_owned_match(user, match_id)

        public_ids = list(entry.photos.values_list("public_id", flat=True))

        entry.is_deleted = True
        entry.save(update_fields=["is_deleted", "updated_at"])

        MatchService.recompute_streak(user)

        if public_ids:
            enqueue(delete_keys, (public_ids,))

        return entry

    # =================================================================
    # STREAKS
    # =================================================================

    @staticmethod
    def recompute_streak(user) -> MatchDiarySettings:
        """
        Recompute the player's streak and write it to their diary settings.

        The streak is now the SHARED activity streak (``apps/streaks``): weeks
        with a played match OR a training session. For a player who only uses
        the diary nothing changes — the same rule, the same weeks, the same
        numbers. ``StreakService.recompute`` holds the rule (match weeks by
        the MATCH DATE, a week counts once, played and not deleted only, the
        grace week, the longest run recomputed so a delete can bring it down).

        Then the diary's own row, created here if this is the player's first
        write, gets ``last_logged_at`` and the streak's two numbers. Returns
        the diary settings, as it always did.

        Last, AFTER COMMIT, what a training session's save also does: the
        player's challenges are evaluated, then the badges a match can move
        (the diary's own counters and the shared streak). Neither ever breaks
        the match write (both ``*_safely``); the match responses don't change,
        the in-app notification tells the player.
        """
        streak = StreakService.recompute(user)

        settings, _ = MatchDiarySettings.objects.get_or_create(user=user)

        settings.current_streak_weeks = streak.current_weeks
        settings.longest_streak_weeks = streak.longest_weeks
        settings.last_logged_at = timezone.now()
        # auto_now only fires for fields listed in update_fields.
        settings.save(update_fields=[
            "current_streak_weeks",
            "longest_streak_weeks",
            "last_logged_at",
            "updated_at",
        ])

        transaction.on_commit(lambda: MatchService._evaluate_badges(user))

        return settings

    @staticmethod
    def _evaluate_badges(user) -> None:
        # Imported here: matches never imports badges at module level.
        from apps.badges.counters import MATCH_COUNTERS
        from apps.badges.services.badge_service import BadgeService
        from apps.badges.services.challenge_service import ChallengeService

        ChallengeService.evaluate_safely(user)
        BadgeService.evaluate_safely(user, counters=list(MATCH_COUNTERS))

    # The week arithmetic moved to StreakService; these stay as thin wrappers
    # (tests/test_streaks.py calls _longest_streak directly).

    @staticmethod
    def _iso_week(day) -> tuple:
        """``date`` → the ``(iso_year, iso_week)`` pair the streak counts in."""
        return StreakService.iso_week(day)

    @staticmethod
    def _monday_of(week):
        """``(iso_year, iso_week)`` → that week's Monday, for date arithmetic."""
        return StreakService.monday_of(week)

    @staticmethod
    def _current_streak(weeks, today=None) -> int:
        """How many weeks back the run reaches from ``today`` (default: now)."""
        return StreakService.current_streak(
            weeks, today if today is not None else timezone.localdate()
        )

    @staticmethod
    def _longest_streak(weeks) -> int:
        """The longest run of consecutive active weeks anywhere in the history."""
        return StreakService.longest_streak(weeks)
