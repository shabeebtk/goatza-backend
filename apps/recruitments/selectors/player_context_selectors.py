# recruitments/selectors/player_context_selectors.py
"""
Everything the recruitment ranker needs to know about the viewer, resolved
ONCE per request (spec §4).

The whole point of this module is the "once". Every signal in §3 — sport,
positions, distance, follows — is a property of the viewer, not of the
recruitment, so resolving it per candidate row would turn a few hundred cheap
Python comparisons into a few hundred round trips.
"""

from dataclasses import dataclass

from apps.accounts.models import User
from apps.sports.models import UserSport, UserSportPosition
from apps.connections.models import Follow
from apps.connections.services.follow_services import FollowService
from apps.feed.services.explore_services import ExploreService

# Profile fields the score actually reads. Named individually (not as one
# generic "complete your profile" nudge) because the client tells the player
# WHICH one is missing, and an honest prompt has to know.
FIELD_SPORT = "sport"
FIELD_POSITIONS = "positions"
FIELD_BIRTHDATE = "birthdate"
FIELD_LOCATION = "location"


@dataclass(frozen=True)
class PlayerContext:
    """
    A resolved viewer. Also valid — and deliberately so — for an org actor or
    an anonymous caller, where every personalized field is simply empty and the
    scorer degrades to the non-personalized signals on its own.
    """

    user_id: str | None = None
    primary_sport_id: str | None = None
    sport_ids: frozenset = frozenset()
    position_ids: frozenset = frozenset()
    birth_year: int | None = None
    gender: str = ""
    latitude: float | None = None
    longitude: float | None = None
    followed_org_ids: frozenset = frozenset()

    @property
    def center(self):
        """(lat, lng) for the distance annotation, or None when unlocatable."""
        if self.latitude is None or self.longitude is None:
            return None
        return (self.latitude, self.longitude)

    @property
    def is_personalized(self):
        """
        Whether a match score means anything for this viewer.

        Sport is the load-bearing signal: it is worth +40 of a ~100 point scale,
        and without it every candidate scores within a few points of every
        other, so "ranked by match" would be a lie. The endpoint still answers —
        ordered by freshness / deadline / distance — and the client shows the
        profile-completion prompt.
        """
        return bool(self.sport_ids)

    @property
    def missing_fields(self):
        """Which of the four scored profile fields this viewer hasn't filled."""
        missing = []
        if not self.sport_ids:
            missing.append(FIELD_SPORT)
        if not self.position_ids:
            missing.append(FIELD_POSITIONS)
        if self.birth_year is None:
            missing.append(FIELD_BIRTHDATE)
        if self.center is None:
            missing.append(FIELD_LOCATION)
        return missing


class PlayerContextSelector:

    @staticmethod
    def viewer_center(actor):
        """
        (lat, lng) FOR THIS VIEWER, or None — the one answer to "where is
        whoever is reading this".

        THE ONE RULE, in one place. Profile lat/lng for a user, primary
        OrganizationLocation for an org, None for anonymous; it is
        ``ExploreService.resolve_location`` with the None-actor case folded
        in, because every caller has to handle an anonymous reader and none
        of them should have to remember to.

        Its readers: ``resolve`` below, the recruitment list endpoint and the
        recruitment detail endpoint. A second spelling of this rule anywhere
        would be a viewer who is near a trial on one screen and not on the
        next.
        """
        if actor is None:
            return None
        return ExploreService.resolve_location(actor)

    @staticmethod
    def resolve(actor):
        """
        Four queries for a player (sports, positions, and the two follow reads
        inside FollowService), two for an org actor, zero for anonymous.

        An org actor keeps its location so "near you" still works from the club's
        primary venue, and keeps its follow graph — both are real signals. It has
        no sports/positions/age/gender, which is what makes it non-personalized.
        """
        if actor is None:
            return PlayerContext()

        # Reused verbatim, through the one helper above — the same "profile
        # lat/lng for a user, primary OrganizationLocation for an org" rule
        # Explore already resolves, and the same one both recruitment
        # endpoints read.
        location = PlayerContextSelector.viewer_center(actor)
        latitude, longitude = location if location else (None, None)

        followed_org_ids = frozenset(
            FollowService.get_following_ids(actor)["org_ids"]
        )

        if not actor.is_user:
            return PlayerContext(
                latitude=latitude,
                longitude=longitude,
                followed_org_ids=followed_org_ids,
            )

        user = actor.user

        primary_sport_id = None
        sport_ids = set()
        for sport_id, is_primary in UserSport.objects.filter(
            user=user
        ).values_list("sport_id", "is_primary"):
            sport_ids.add(sport_id)
            if is_primary:
                primary_sport_id = sport_id

        position_ids = frozenset(
            UserSportPosition.objects
            .filter(user=user)
            .values_list("position_id", flat=True)
        )

        profile = getattr(user, "profile", None)
        birthdate = getattr(profile, "birthdate", None)

        return PlayerContext(
            user_id=user.id,
            primary_sport_id=primary_sport_id,
            sport_ids=frozenset(sport_ids),
            position_ids=position_ids,
            birth_year=birthdate.year if birthdate else None,
            gender=getattr(profile, "gender", "") or "",
            latitude=latitude,
            longitude=longitude,
            followed_org_ids=followed_org_ids,
        )

    @staticmethod
    def build_many(user_ids):
        """
        ``{user_id: PlayerContext}`` for many PERSONS at once, each equal to
        what ``resolve`` builds for that user acting as themselves. FOUR
        QUERIES whatever the count: the users with their profiles, their
        UserSport rows, their UserSportPosition rows, and the orgs they
        follow. ``resolve`` per player would be four queries EACH, which is
        what trial matching (thousands of players for one trial) cannot pay.

        The SAME RULES as ``resolve``, restated over many rows, and a test
        holds the two equal: the location is the profile's lat/lng and only
        when both are set (``ExploreService.resolve_location`` for a person);
        follows are org follows by the user; no profile → no birth year, no
        gender, no location. A user id that does not exist is left out.
        """
        ids = list(user_ids)
        if not ids:
            return {}

        users = list(
            User.objects
            .filter(id__in=ids)
            .select_related("profile")
            .only(
                "id",
                "profile__birthdate",
                "profile__gender",
                "profile__latitude",
                "profile__longitude",
            )
        )
        found = [user.id for user in users]

        sports = {}
        primary = {}
        for user_id, sport_id, is_primary in UserSport.objects.filter(
            user_id__in=found
        ).values_list("user_id", "sport_id", "is_primary"):
            sports.setdefault(user_id, set()).add(sport_id)
            if is_primary:
                primary[user_id] = sport_id

        positions = {}
        for user_id, position_id in UserSportPosition.objects.filter(
            user_id__in=found
        ).values_list("user_id", "position_id"):
            positions.setdefault(user_id, set()).add(position_id)

        follows = {}
        for user_id, org_id in Follow.objects.filter(
            follower_user_id__in=found, following_org__isnull=False
        ).values_list("follower_user_id", "following_org_id"):
            follows.setdefault(user_id, set()).add(org_id)

        contexts = {}
        for user in users:
            profile = getattr(user, "profile", None)
            birthdate = getattr(profile, "birthdate", None)
            latitude = getattr(profile, "latitude", None)
            longitude = getattr(profile, "longitude", None)
            if latitude is None or longitude is None:
                latitude = longitude = None

            contexts[user.id] = PlayerContext(
                user_id=user.id,
                primary_sport_id=primary.get(user.id),
                sport_ids=frozenset(sports.get(user.id, ())),
                position_ids=frozenset(positions.get(user.id, ())),
                birth_year=birthdate.year if birthdate else None,
                gender=getattr(profile, "gender", "") or "",
                latitude=latitude,
                longitude=longitude,
                followed_org_ids=frozenset(follows.get(user.id, ())),
            )
        return contexts
