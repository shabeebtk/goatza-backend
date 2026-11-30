"""
Who a boost is shown to, and about how many accounts that is.

THE AUDIENCE of a boost is a distance around a centre, a sport and a kind of
viewer ("who"):

  * DISTANCE — ``radius_km`` ∈ {25, 50, 100, 250}, default 50.
  * CENTRE — where the thing is:
      trial   → where the trial is, by the rule TrialMatchService uses (its
                live centres with coordinates, else its own pin). A REMOTE
                trial has no centre and its audience is distance-free.
      post    → the post's pin, else its author's (a person's profile
                location; an organization's primary location);
      page    → the organization's primary location;
      profile → the person's profile location.
    No centre (and not a remote trial) → 400 ``no_location``.
  * SPORT (``same_sport``, default on) —
      trial   → always its sport (off is refused);
      post    → its sport, else the author's primary sport;
      page    → any of the organization's sports;
      profile → the person's primary sport.
    Off, or no sport known, means any sport.
  * WHO —
      trial   → "players" (fixed);
      post    → everyone | players | coaches_scouts | clubs (default everyone);
      page    → everyone | players (default everyone);
      profile → "clubs_coaches_scouts" (fixed).
    Viewer kinds: players = persons with role player; coaches_scouts =
    persons with role coach or scout; clubs = organization actors (club /
    team / academy); everyone = all persons, and organizations too for a post
    (a page is never shown to an organization: Stage 2's surfaces).

THE ESTIMATE is how many accounts the audience covers right now: persons by
role + sport + profile location (a bounding box, then haversine), and
organizations by sport + primary location; for a TRIAL, exactly
``TrialMatchService.find`` at the chosen radius. It never counts the owner
(the person, or the organization and its active members), anyone in a block
with the owner, or an inactive or deletion-requested account. Bounded
queries; capped at 20,000. ``round_people`` is what is shown.
"""

from dataclasses import dataclass, field

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.boosts import errors
from apps.boosts.models import TargetType
from apps.moderation.models import Block
from apps.organization.models import (
    OrganizationLocation,
    OrganizationMember,
    OrganizationSport,
)
from apps.recruitments.services.trial_match_service import TrialMatchService
from apps.sports.models import Sport, UserSport
from services.geo import haversine

RADIUS_CHOICES = (25, 50, 100, 250)
DEFAULT_RADIUS_KM = 50
MAX_ESTIMATE = 20_000
# Rows read per side before the haversine filter: a 250 km box around a big
# city can hold more than the cap, and the count is capped anyway.
_ROW_LIMIT = 40_000

EVERYONE = "everyone"
PLAYERS = "players"
COACHES_SCOUTS = "coaches_scouts"
CLUBS = "clubs"
CLUBS_COACHES_SCOUTS = "clubs_coaches_scouts"

WHO_CHOICES = {
    TargetType.TRIAL: (PLAYERS,),
    TargetType.POST: (EVERYONE, PLAYERS, COACHES_SCOUTS, CLUBS),
    TargetType.PAGE: (EVERYONE, PLAYERS),
    TargetType.PROFILE: (CLUBS_COACHES_SCOUTS,),
}
WHO_DEFAULT = {
    TargetType.TRIAL: PLAYERS,
    TargetType.POST: EVERYONE,
    TargetType.PAGE: EVERYONE,
    TargetType.PROFILE: CLUBS_COACHES_SCOUTS,
}

ALL_ROLES = (
    User.Role.PLAYER, User.Role.COACH, User.Role.SCOUT, User.Role.ORG_USER,
)

INVALID_RADIUS_MESSAGE = "Choose a distance: 25, 50, 100 or 250 km."
TRIAL_SPORT_MESSAGE = "A trial is always shown to players of its own sport."
INVALID_WHO_MESSAGE = "Choose who should see it."
REMOTE_LABEL = "Remote"


def viewer_kinds(target_type, who):
    """``(person roles, organizations too?)`` a "who" covers."""
    if who == PLAYERS:
        return (User.Role.PLAYER,), False
    if who == COACHES_SCOUTS:
        return (User.Role.COACH, User.Role.SCOUT), False
    if who == CLUBS:
        return (), True
    if who == CLUBS_COACHES_SCOUTS:
        return (User.Role.COACH, User.Role.SCOUT), True
    # everyone: every person; organizations for a post only.
    return ALL_ROLES, target_type == TargetType.POST


@dataclass
class Audience:
    radius_km: int
    points: list = field(default_factory=list)   # [(lat, lng)], [] when remote
    remote: bool = False
    same_sport: bool = True
    sport_ids: list = field(default_factory=list)  # [] = any sport
    who: str = EVERYONE
    center_label: str = ""
    sport_name: str | None = None

    def as_json(self) -> dict:
        first = self.points[0] if self.points else (None, None)
        return {
            "radius_km": self.radius_km,
            "center_lat": first[0],
            "center_lng": first[1],
            "points": [[lat, lng] for lat, lng in self.points],
            "remote": self.remote,
            "same_sport": self.same_sport,
            "sport_ids": [str(sport_id) for sport_id in self.sport_ids],
            "sport_id": str(self.sport_ids[0]) if self.sport_ids else None,
            "who": self.who,
            "center_label": self.center_label,
            "sport_name": self.sport_name,
        }

    @classmethod
    def from_json(cls, data: dict) -> "Audience":
        points = [tuple(point) for point in data.get("points") or []]
        if not points and data.get("center_lat") is not None:
            points = [(data["center_lat"], data["center_lng"])]
        return cls(
            radius_km=int(data.get("radius_km") or DEFAULT_RADIUS_KM),
            points=points,
            remote=bool(data.get("remote")),
            same_sport=bool(data.get("same_sport", True)),
            sport_ids=list(data.get("sport_ids") or []),
            who=data.get("who") or EVERYONE,
            center_label=data.get("center_label") or "",
            sport_name=data.get("sport_name"),
        )

    def covers_point(self, lat, lng) -> bool:
        """Within the radius of any of its points (always, when remote)."""
        if self.remote:
            return True
        if lat is None or lng is None:
            return False
        return any(
            haversine.distance_between(lat, lng, point_lat, point_lng) <= self.radius_km
            for point_lat, point_lng in self.points
        )


# ---------------------------------------------------------------------
# The options a request sends
# ---------------------------------------------------------------------

def _as_bool(value, default=True):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def parse_options(target_type, *, radius_km=None, same_sport=None, who=None):
    """``(radius_km, same_sport, who)``, checked; else 400 ``invalid``."""
    if radius_km in (None, ""):
        radius = DEFAULT_RADIUS_KM
    else:
        try:
            radius = int(radius_km)
        except (TypeError, ValueError):
            raise errors.invalid(INVALID_RADIUS_MESSAGE)
    if radius not in RADIUS_CHOICES:
        raise errors.invalid(INVALID_RADIUS_MESSAGE)

    same = _as_bool(same_sport, True)
    if target_type == TargetType.TRIAL and not same:
        raise errors.invalid(TRIAL_SPORT_MESSAGE)

    chosen = (str(who).strip() if who else "") or WHO_DEFAULT[target_type]
    if chosen not in WHO_CHOICES[target_type]:
        raise errors.invalid(INVALID_WHO_MESSAGE)
    return radius, same, chosen


# ---------------------------------------------------------------------
# Centre and sport
# ---------------------------------------------------------------------

def _person_point(user):
    profile = getattr(user, "profile", None)
    if profile is None or profile.latitude is None or profile.longitude is None:
        return None, ""
    label = (profile.city or profile.location_name or "").strip()
    return (profile.latitude, profile.longitude), label


def _org_point(org):
    location = (
        OrganizationLocation.objects
        .filter(organization=org, is_primary=True)
        .values("latitude", "longitude", "city")
        .first()
    )
    if not location or location["latitude"] is None or location["longitude"] is None:
        return None, ""
    return (location["latitude"], location["longitude"]), (location["city"] or "").strip()


def _primary_sport_of_person(user_id):
    return (
        UserSport.objects.filter(user_id=user_id, is_primary=True)
        .values_list("sport_id", flat=True).first()
    )


def _primary_sport_of_org(org_id):
    return (
        OrganizationSport.objects.filter(organization_id=org_id)
        .order_by("-is_primary", "id")
        .values_list("sport_id", flat=True).first()
    )


def _center(target_type, target, now):
    """``(points, remote, label)``."""
    if target_type == TargetType.TRIAL:
        if target.is_remote:
            return [], True, REMOTE_LABEL
        points = TrialMatchService.trial_points(target, now)
        label = (target.city or target.location_name or "").strip()
        return points, False, label

    if target_type == TargetType.POST:
        if target.latitude is not None and target.longitude is not None:
            label = (target.city or target.location_name or "").strip()
            return [(target.latitude, target.longitude)], False, label
        if target.author_user_id:
            point, label = _person_point(target.author_user)
        else:
            point, label = _org_point(target.author_org)
        return ([point] if point else []), False, label

    if target_type == TargetType.PAGE:
        point, label = _org_point(target)
        return ([point] if point else []), False, label

    point, label = _person_point(target)
    return ([point] if point else []), False, label


def _sports(target_type, target):
    """``(sport ids, the sport to name)``."""
    if target_type == TargetType.TRIAL:
        return [target.sport_id], target.sport_id
    if target_type == TargetType.POST:
        sport_id = target.sport_id
        if sport_id is None:
            sport_id = (
                _primary_sport_of_person(target.author_user_id)
                if target.author_user_id
                else _primary_sport_of_org(target.author_org_id)
            )
        return ([sport_id] if sport_id else []), sport_id
    if target_type == TargetType.PAGE:
        ids = list(
            OrganizationSport.objects.filter(organization=target)
            .order_by("-is_primary", "id")
            .values_list("sport_id", flat=True)
        )
        return ids, (ids[0] if ids else None)
    sport_id = _primary_sport_of_person(target.pk)
    return ([sport_id] if sport_id else []), sport_id


def build(target_type, target, *, radius_km, same_sport, who, now=None) -> Audience:
    """The audience for a target and the chosen options. ``no_location``
    when there is nowhere to measure "near" from."""
    now = now or timezone.now()
    points, remote, label = _center(target_type, target, now)
    if not points and not remote:
        raise errors.no_location()

    sport_ids, named = ([], None)
    if same_sport:
        sport_ids, named = _sports(target_type, target)
    sport_name = (
        Sport.objects.filter(pk=named).values_list("name", flat=True).first()
        if named else None
    )
    return Audience(
        radius_km=radius_km,
        points=[(float(lat), float(lng)) for lat, lng in points],
        remote=remote,
        same_sport=bool(same_sport),
        sport_ids=[str(sport_id) for sport_id in sport_ids],
        who=who,
        center_label=label,
        sport_name=sport_name,
    )


# ---------------------------------------------------------------------
# The estimate
# ---------------------------------------------------------------------

def _boxes(audience, field_lat, field_lng):
    in_a_box = Q()
    for lat, lng in audience.points:
        box = haversine.bounding_box(lat, lng, audience.radius_km)
        in_a_box |= Q(**{
            f"{field_lat}__gte": box["min_lat"], f"{field_lat}__lte": box["max_lat"],
            f"{field_lng}__gte": box["min_lng"], f"{field_lng}__lte": box["max_lng"],
        })
    return in_a_box


def _blocked_with(owner_key):
    """``(user ids, org ids)`` subqueries: everyone in a block with the owner."""
    kind, owner_id = owner_key
    side = "user" if kind == PERSON else "org"
    users = Block.objects.filter(
        **{f"blocker_{side}_id": owner_id}, blocked_user__isnull=False
    ).values("blocked_user_id")
    users_back = Block.objects.filter(
        **{f"blocked_{side}_id": owner_id}, blocker_user__isnull=False
    ).values("blocker_user_id")
    orgs = Block.objects.filter(
        **{f"blocker_{side}_id": owner_id}, blocked_org__isnull=False
    ).values("blocked_org_id")
    orgs_back = Block.objects.filter(
        **{f"blocked_{side}_id": owner_id}, blocker_org__isnull=False
    ).values("blocker_org_id")
    return (users, users_back), (orgs, orgs_back)


def _count_persons(audience, roles, owner_key, blocked_users):
    people = User.objects.filter(
        is_active=True,
        deletion_requested_at__isnull=True,
        role__in=roles,
        profile__latitude__isnull=False,
        profile__longitude__isnull=False,
    )
    if audience.sport_ids:
        people = people.filter(sports__sport_id__in=audience.sport_ids)
    if not audience.remote:
        people = people.filter(_boxes(audience, "profile__latitude", "profile__longitude"))

    kind, owner_id = owner_key
    if kind == PERSON:
        people = people.exclude(pk=owner_id)
    else:
        people = people.exclude(
            id__in=OrganizationMember.objects.filter(
                organization_id=owner_id, status=OrganizationMember.Status.ACTIVE
            ).values("user_id")
        )
    for subquery in blocked_users:
        people = people.exclude(id__in=subquery)

    rows = people.distinct().values_list(
        "id", "profile__latitude", "profile__longitude"
    )[:_ROW_LIMIT]
    return sum(1 for _, lat, lng in rows if audience.covers_point(lat, lng))


def _count_orgs(audience, owner_key, blocked_orgs):
    places = OrganizationLocation.objects.filter(
        is_primary=True,
        latitude__isnull=False,
        longitude__isnull=False,
        organization__is_active=True,
        organization__is_suspended=False,
    )
    if audience.sport_ids:
        places = places.filter(organization__sports__sport_id__in=audience.sport_ids)
    if not audience.remote:
        places = places.filter(_boxes(audience, "latitude", "longitude"))

    kind, owner_id = owner_key
    if kind == ORGANIZATION:
        places = places.exclude(organization_id=owner_id)
    for subquery in blocked_orgs:
        places = places.exclude(organization_id__in=subquery)

    rows = places.distinct().values_list(
        "organization_id", "latitude", "longitude"
    )[:_ROW_LIMIT]
    seen = set()
    for org_id, lat, lng in rows:
        if org_id not in seen and audience.covers_point(lat, lng):
            seen.add(org_id)
    return len(seen)


def estimate(target_type, target, audience, *, owner_key, now=None) -> int:
    """How many accounts the audience covers right now, at most 20,000."""
    now = now or timezone.now()
    if target_type == TargetType.TRIAL:
        matches = TrialMatchService.find(
            target, now, radius_km_override=audience.radius_km
        )
        return min(len(matches), MAX_ESTIMATE)

    roles, with_orgs = viewer_kinds(target_type, audience.who)
    blocked_users, blocked_orgs = _blocked_with(owner_key)
    count = 0
    if roles:
        count += _count_persons(audience, roles, owner_key, blocked_users)
    if with_orgs:
        count += _count_orgs(audience, owner_key, blocked_orgs)
    return min(count, MAX_ESTIMATE)


def round_people(count) -> int:
    """
    What the estimate shows: to the nearest 10 below 1,000, else the nearest
    100. Under 10 the exact number: "about 0 people" for three would be a
    lie, and "about 10" an overstatement.
    """
    count = max(0, int(count or 0))
    if count < 10:
        return count
    if count < 1000:
        return (count + 5) // 10 * 10
    return (count + 50) // 100 * 100
