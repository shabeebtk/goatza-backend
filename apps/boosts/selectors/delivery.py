"""
Choosing what to promote: the ONE source of every Promoted slot.

Plans rule 6: a boost never touches organic ranking, search, an applicant list
or a profile. The views call ``promoted_for`` AFTER their organic page is
built and add what it returns beside the results, under "promoted"; nothing
here reads or reorders an organic list.

WHICH TYPES A SURFACE TAKES (``SURFACE_TYPES``): the home feed takes all four
(a trial for players, a page for persons, a profile for clubs, coaches and
scouts: the boost's "who" decides that, below); Recruitments' discover takes
trials; Explore players takes profiles of players; Explore organizations takes
pages.

A VIEWER QUALIFIES FOR A BOOST when all of these hold, cheapest first:
  * the viewer's kind is in the boost's "who" (audience.viewer_kinds);
  * the viewer has a centre (PlayerContextSelector.viewer_center) inside the
    boost's radius of one of its points; no centre → no promoted at all; a
    remote trial skips the distance;
  * the sport matches (persons: UserSport; organizations: OrganizationSport)
    unless the boost's same_sport is off or it knows no sport;
  * it isn't their own: the paying account, the target's owner, or an
    organization they're an active member of (and, acting as an org, the
    person behind it);
  * no block either way with the target's owner;
  * the target still passes eligibility.target_ok, re-checked on the few
    rows left by then;
  * a trial: the viewer's PlayerContext passes TrialMatchService's rule 4
    (eligible, the sport, the positions: trial_match_service.fits) and they
    haven't applied.

FREQUENCY, counted in the cache at SERVE time, per viewer per IST day: one
boost at most PER_BOOST_DAILY_CAP (3) times, PROMOTED_DAILY_CAP (12) promoted
items in all; the feed asks for one per page. FAILS CLOSED: with the cache
degraded (or a count that can't be read or written) NOTHING is promoted.
Missing counts must never turn into a viewer seeing the same boost forty
times; an empty slot costs nobody anything.

PACING: among the qualifying boosts, the one served least today relative to
what it paid for per day (served today ÷ (credits ÷ days)) goes first, ties
broken by a hash seeded per viewer and day, so two equal boosts take turns
across viewers instead of one always winning.

THE CANDIDATES are the active boosts, read from a 60-second cache entry
(``CacheKeys.boosts_active``): with no entry (or no cache) the database is
read, which is bounded (MAX_ACTIVE). Each one's ``ends_at`` is checked again
here, so an ended boost is never shown, however old the entry. The switch
(``boosts_open``, the cached billing catalog) is read only once a candidate
is left for this viewer, so a surface with nothing to promote reads nothing
of billing (Plans rule 6).

QUERIES: a handful per call whatever the number of boosts: the switch (the
cached catalog), the candidates (cached), the viewer's centre, sports and
memberships, the blocks (cached), then one load per target type for at most
SHORTLIST rows, with the organic lists' own prefetches, and what their
serializers need.
"""

import hashlib
import logging
from collections import namedtuple

from django.core.cache import cache
from django.db.models import F, FilteredRelation, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing.catalog import ORGANIZATION, PERSON
from apps.boosts.days import boost_day
from apps.boosts.models import Boost, TargetType
from apps.boosts.services import audience as audiences
from apps.boosts.services import eligibility
from apps.organization.models import (
    Organization,
    OrganizationMember,
    OrganizationSport,
)
from apps.sports.models import SportPosition, UserSport
from services.geo import haversine
from utils.cache import cache_is_degraded
from utils.cache_keys import CacheKeys

logger = logging.getLogger(__name__)

SURFACE_FEED = "feed"
SURFACE_DISCOVER = "discover"
SURFACE_EXPLORE_PLAYERS = "explore_players"
SURFACE_EXPLORE_ORGS = "explore_orgs"

SURFACE_TYPES = {
    SURFACE_FEED: (
        TargetType.POST, TargetType.TRIAL, TargetType.PAGE, TargetType.PROFILE,
    ),
    SURFACE_DISCOVER: (TargetType.TRIAL,),
    SURFACE_EXPLORE_PLAYERS: (TargetType.PROFILE,),
    SURFACE_EXPLORE_ORGS: (TargetType.PAGE,),
}

PER_BOOST_DAILY_CAP = 3
PROMOTED_DAILY_CAP = 12
CANDIDATES_TTL_SECONDS = 60
# Two days, so a counter outlives its IST day whatever hour it started.
COUNTER_TTL_SECONDS = 2 * 24 * 60 * 60
# The most active boosts one candidates read holds, soonest-ending first.
MAX_ACTIVE = 1000
# The most targets one call loads and checks: the slots need at most two.
SHORTLIST = 6

Viewer = namedtuple("Viewer", "key is_org role user_id org_id")


# ---------------------------------------------------------------------
# The viewer
# ---------------------------------------------------------------------

def viewer_key(actor):
    """"u:<id>" for a person, "o:<id>" for an org: BoostView.viewer_key."""
    if actor.is_org:
        return f"o:{actor.organization.id}"
    return f"u:{actor.user.id}"


def _viewer(actor):
    if actor.is_org:
        return Viewer(viewer_key(actor), True, None, None, str(actor.organization.id))
    return Viewer(viewer_key(actor), False, actor.user.role, str(actor.user.id), None)


def _kind_matches(viewer, row):
    roles, orgs = audiences.viewer_kinds(
        row["type"], row["audience"].get("who") or audiences.WHO_DEFAULT[row["type"]]
    )
    if viewer.is_org:
        return orgs
    return viewer.role in roles


def _viewer_sports(viewer):
    if viewer.is_org:
        rows = OrganizationSport.objects.filter(organization_id=viewer.org_id)
    else:
        rows = UserSport.objects.filter(user_id=viewer.user_id)
    return {str(sport_id) for sport_id in rows.values_list("sport_id", flat=True)}


def _sport_matches(sports, row):
    wanted = row["audience"].get("sport_ids") or []
    if not row["audience"].get("same_sport", True) or not wanted:
        return True
    return bool(sports & set(wanted))


def acting_person_id(actor):
    """The person behind an org actor (an org Actor carries its membership,
    not ``user``), or None."""
    member = getattr(actor, "organization_member", None)
    return str(member.user_id) if member is not None else None


def _own_keys(actor, viewer):
    """The accounts whose boosts are this viewer's own."""
    if viewer.is_org:
        own = {(ORGANIZATION, viewer.org_id)}
        person = acting_person_id(actor)
        if person:
            own.add((PERSON, person))
        return own
    own = {(PERSON, viewer.user_id)}
    own |= {
        (ORGANIZATION, str(org_id))
        for org_id in OrganizationMember.objects.filter(
            user_id=viewer.user_id, status=OrganizationMember.Status.ACTIVE,
        ).values_list("organization_id", flat=True)
    }
    return own


def _blocked_keys(actor):
    from apps.moderation.services.block_services import BlockService

    blocked = BlockService.blocked_ids(actor)
    return (
        {(PERSON, str(i)) for i in blocked.get("user_ids", ())}
        | {(ORGANIZATION, str(i)) for i in blocked.get("org_ids", ())}
    )


# ---------------------------------------------------------------------
# The candidates
# ---------------------------------------------------------------------

def _owner(values):
    target_type = values["target_type"]
    if target_type == TargetType.TRIAL:
        return ORGANIZATION, str(values["recruitment__organization_id"])
    if target_type == TargetType.POST:
        if values["post__author_user_id"]:
            return PERSON, str(values["post__author_user_id"])
        return ORGANIZATION, str(values["post__author_org_id"])
    if target_type == TargetType.PAGE:
        return ORGANIZATION, str(values["page_org_id"])
    return PERSON, str(values["profile_user_id"])


_TARGET_COLUMN = {
    TargetType.TRIAL: "recruitment_id",
    TargetType.POST: "post_id",
    TargetType.PAGE: "page_org_id",
    TargetType.PROFILE: "profile_user_id",
}


def _read_active(now):
    rows = (
        Boost.objects.filter(status=Boost.Status.ACTIVE, ends_at__gt=now)
        .order_by("ends_at")
        .values(
            "id", "target_type", "recruitment_id", "recruitment__organization_id",
            "post_id", "post__author_user_id", "post__author_org_id",
            "page_org_id", "profile_user_id", "user_id", "organization_id",
            "audience", "ends_at", "credits", "days",
        )[:MAX_ACTIVE]
    )
    out = []
    for values in rows:
        account = (
            (PERSON, str(values["user_id"])) if values["user_id"]
            else (ORGANIZATION, str(values["organization_id"]))
        )
        out.append({
            "id": str(values["id"]),
            "type": values["target_type"],
            "target_id": str(values[_TARGET_COLUMN[values["target_type"]]]),
            "account": account,
            "owner": _owner(values),
            "audience": values["audience"] or {},
            "ends_at": values["ends_at"],
            "credits": values["credits"],
            "days": values["days"],
        })
    return out


def _cache_call(method, *args, default=None):
    """A cache read or write that never raises (the backend shouldn't, and a
    promoted slot is never worth a failed page)."""
    try:
        return getattr(cache, method)(*args)
    except Exception as exc:  # pragma: no cover - the resilient backend guards
        logger.warning("[BOOSTS] cache %s failed | %s", method, exc)
        return default


def active_candidates(now=None):
    """The active boosts, from the 60-second entry or the database."""
    now = now or timezone.now()
    rows = _cache_call("get", CacheKeys.boosts_active())
    if rows is None:
        rows = _read_active(now)
        _cache_call("set", CacheKeys.boosts_active(), rows, CANDIDATES_TTL_SECONDS)
    return [row for row in rows if row["ends_at"] > now]


def forget_candidates():
    """Drop the candidates entry (a test, or the admin after a stop)."""
    _cache_call("delete", CacheKeys.boosts_active())


# ---------------------------------------------------------------------
# Frequency and pacing
# ---------------------------------------------------------------------

def _counts(viewer, day, rows):
    """(served today in all, {boost: served to this viewer}, {boost: paced})
    or None when the cache can't say (degraded): fail closed."""
    if cache_is_degraded():
        return None
    total_key = CacheKeys.boost_served_total(viewer.key, day)
    served_keys = {row["id"]: CacheKeys.boost_served(viewer.key, day, row["id"]) for row in rows}
    paced_keys = {row["id"]: CacheKeys.boost_paced(row["id"], day) for row in rows}
    values = _cache_call(
        "get_many", [total_key, *served_keys.values(), *paced_keys.values()],
        default=None,
    )
    if values is None or cache_is_degraded():
        return None
    total = int(values.get(total_key) or 0)
    served = {bid: int(values.get(key) or 0) for bid, key in served_keys.items()}
    paced = {bid: int(values.get(key) or 0) for bid, key in paced_keys.items()}
    return total, served, paced


def _count_up(key, delta=1):
    """add-then-incr (Places' counter): an int, or None when unknown."""
    _cache_call("add", key, 0, COUNTER_TTL_SECONDS)
    return _cache_call("incr", key, delta, default=None)


def _record_served(viewer, day, chosen):
    """Count the chosen boosts at serve time. False when a count failed: the
    caller then serves nothing (fail closed)."""
    if cache_is_degraded():
        return False
    for row in chosen:
        if _count_up(CacheKeys.boost_served(viewer.key, day, row["id"])) is None:
            return False
        if _count_up(CacheKeys.boost_paced(row["id"], day)) is None:
            return False
    return _count_up(CacheKeys.boost_served_total(viewer.key, day), len(chosen)) is not None


def _tiebreak(viewer, day, boost_id):
    digest = hashlib.sha256(f"{viewer.key}:{day}:{boost_id}".encode()).hexdigest()
    return int(digest[:12], 16)


def pacing_order(rows, paced, viewer, day):
    """Least served today relative to credits per day first, then the hash."""
    def key(row):
        per_day = row["credits"] / max(row["days"], 1)
        return (paced.get(row["id"], 0) / max(per_day, 1e-9), _tiebreak(viewer, day, row["id"]))
    return sorted(rows, key=key)


# ---------------------------------------------------------------------
# Loading the targets (the organic lists' own querysets) and their payloads
# ---------------------------------------------------------------------

def _load_posts(ids, actor):
    from apps.posts.models import Post
    from apps.posts.serializers.posts_serializers import POST_MENTIONS_PREFETCH
    from apps.posts.services.saved_post_service import annotate_is_saved

    queryset = annotate_is_saved(
        Post.objects.filter(id__in=ids, is_deleted=False)
        .select_related("author_user__profile", "author_org__profile", "sport")
        .prefetch_related("media", POST_MENTIONS_PREFETCH),
        actor,
    )
    return {str(post.id): post for post in queryset}


def _load_trials(ids, actor, context, now):
    """The discover rail's own candidate queryset, then rule 4 and "not
    applied" for this viewer. Each kept row carries ``match``."""
    from apps.recruitments.models import RecruitmentApplication
    from apps.recruitments.selectors.recruitment_selectors import RecruitmentSelector
    from apps.recruitments.services import trial_match_service as matching
    from apps.recruitments.services.match_score_service import MatchScoreService

    if actor.is_org or not ids:
        return {}
    trials = list(
        RecruitmentSelector.discover_candidates(
            context, context.followed_org_ids, now=now, actor=actor
        ).filter(id__in=ids)
    )
    if not trials:
        return {}
    applied = {
        str(rid) for rid in RecruitmentApplication.objects.filter(
            recruitment_id__in=[t.id for t in trials], applicant_id=actor.user.id,
        ).values_list("recruitment_id", flat=True)
    }
    with_positions = {
        t.sport_id for t in trials if any(True for _ in t.positions.all())
    }
    sport_positions = {}
    if with_positions:
        for position_id, sport_id in SportPosition.objects.filter(
            sport_id__in=with_positions
        ).values_list("id", "sport_id"):
            sport_positions.setdefault(sport_id, set()).add(position_id)

    kept = {}
    for trial in trials:
        if str(trial.id) in applied:
            continue
        match = MatchScoreService.score(trial, context, now)
        trial_position_ids = {row.position_id for row in trial.positions.all()}
        if not matching.fits(
            match, context, trial_position_ids, sport_positions.get(trial.sport_id, set())
        ):
            continue
        trial.match = match
        kept[str(trial.id)] = trial
    return kept


def _load_pages(ids, center, org_types=None):
    orgs = Organization.objects.filter(id__in=ids)
    if org_types:
        orgs = orgs.filter(type__in=list(org_types))
    orgs = (
        orgs
        .select_related("profile")
        .annotate(
            primary_loc=FilteredRelation(
                "locations", condition=Q(locations__is_primary=True)
            )
        )
        .annotate(
            city=F("primary_loc__city"),
            primary_lat=F("primary_loc__latitude"),
            primary_lng=F("primary_loc__longitude"),
        )
    )
    out = {}
    for org in orgs:
        org.distance_km = _distance(center, org.primary_lat, org.primary_lng)
        out[str(org.id)] = org
    return out


def _load_profiles(ids, center, surface):
    users = User.objects.filter(id__in=ids).select_related("profile")
    if surface == SURFACE_EXPLORE_PLAYERS:
        # The players rail lists players: a coach's boosted profile is shown
        # in the feed, not here.
        users = users.filter(role=User.Role.PLAYER)
    out = {}
    for user in users:
        profile = getattr(user, "profile", None)
        user.distance_km = _distance(
            center,
            getattr(profile, "latitude", None),
            getattr(profile, "longitude", None),
        )
        out[str(user.id)] = user
    return out


def _distance(center, lat, lng):
    if center is None or lat is None or lng is None:
        return None
    return haversine.distance_between(center[0], center[1], lat, lng)


def _payloads(actor, chosen, targets):
    """{boost_id, type, promoted: True, item} per chosen boost, each item from
    the organic list's serializer with the context it passes there."""
    from apps.connections.services.follow_services import FollowService
    from apps.feed.serializers.explore_serializers import (
        ExploreOrgSerializer,
        ExploreUserSerializer,
    )
    from apps.feed.services.feed_services import FeedService
    from apps.highlights.selectors.highlight_selectors import (
        visible_highlight_counts_for,
    )
    from apps.posts.serializers.posts_serializers import PostListSerializer
    from apps.recruitments.serializers.recruitment_list_serializers import (
        RecruitmentDiscoverItemSerializer,
    )

    by_type = {}
    for row in chosen:
        by_type.setdefault(row["type"], []).append(targets[row["id"]])

    items = {}
    if TargetType.POST in by_type:
        posts = by_type[TargetType.POST]
        reactions = FeedService.get_actor_reactions(actor, [post.id for post in posts])
        for post, data in zip(posts, PostListSerializer(
            posts, many=True, context={"user_reactions": reactions}
        ).data):
            items[str(post.id)] = data
    if TargetType.TRIAL in by_type:
        trials = by_type[TargetType.TRIAL]
        for trial, data in zip(trials, RecruitmentDiscoverItemSerializer(
            trials, many=True, context={"actor": actor}
        ).data):
            items[str(trial.id)] = data
    if TargetType.PAGE in by_type or TargetType.PROFILE in by_type:
        followed = FollowService.get_following_ids(actor)
        follow_context = {
            "followed_user_ids": set(followed["user_ids"]),
            "followed_org_ids": set(followed["org_ids"]),
        }
        if TargetType.PAGE in by_type:
            orgs = by_type[TargetType.PAGE]
            for org, data in zip(orgs, ExploreOrgSerializer(
                orgs, many=True, context=follow_context
            ).data):
                items[str(org.id)] = data
        if TargetType.PROFILE in by_type:
            users = by_type[TargetType.PROFILE]
            context = {
                **follow_context,
                "highlight_counts": visible_highlight_counts_for(
                    [user.id for user in users], actor
                ),
            }
            for user, data in zip(users, ExploreUserSerializer(
                users, many=True, context=context
            ).data):
                items[str(user.id)] = data

    return [
        {
            "boost_id": row["id"],
            "type": row["type"],
            "promoted": True,
            "item": items[row["target_id"]],
        }
        for row in chosen
    ]


# ---------------------------------------------------------------------
# promoted_for
# ---------------------------------------------------------------------

def _boosts_open():
    from apps.billing.selectors.catalog_selectors import get_catalog

    return get_catalog().boosts_open


def promoted_for(actor, surface, *, limit, exclude_ids=(), context=None, now=None,
                 org_types=None):
    """
    Up to ``limit`` promoted items for this viewer on ``surface``, as
    ``[{boost_id, type, promoted: True, item}]``; [] whenever anything is
    missing (switch off, no centre, no cache, nothing qualifies). Never
    raises: a failure is logged and the slot stays empty.

    ``exclude_ids``: target ids already on the organic page (never promoted
    twice on one screen). ``context``: the viewer's PlayerContext when the
    caller already resolved it (discover does), else resolved here only if a
    trial gets that far. ``org_types``: a page is promoted only when its
    organization is one of these (an Explore list of academies shows academies).
    """
    try:
        return _promoted_for(actor, surface, limit, exclude_ids, context, now, org_types)
    except Exception:
        logger.exception("[BOOSTS] promoted_for failed | surface=%s", surface)
        return []


def _promoted_for(actor, surface, limit, exclude_ids, context, now, org_types):
    from apps.recruitments.selectors.player_context_selectors import (
        PlayerContextSelector,
    )

    if actor is None or limit <= 0 or not (actor.is_user or actor.is_org):
        return []
    types = SURFACE_TYPES.get(surface, ())
    now = now or timezone.now()
    excluded = {str(i) for i in exclude_ids}

    viewer = _viewer(actor)
    rows = [
        row for row in active_candidates(now)
        if row["type"] in types
        and row["target_id"] not in excluded
        and _kind_matches(viewer, row)
    ]
    if not rows or not _boosts_open():
        return []

    center = PlayerContextSelector.viewer_center(actor)
    if center is None:
        return []
    rows = [
        row for row in rows
        if audiences.Audience.from_json(row["audience"]).covers_point(*center)
    ]
    if not rows:
        return []

    sports = _viewer_sports(viewer)
    rows = [row for row in rows if _sport_matches(sports, row)]
    if not rows:
        return []

    own = _own_keys(actor, viewer)
    blocked = _blocked_keys(actor)
    rows = [
        row for row in rows
        if row["account"] not in own
        and row["owner"] not in own
        and row["owner"] not in blocked
    ]
    if not rows:
        return []

    day = boost_day(now)
    counts = _counts(viewer, day, rows)
    if counts is None:
        # FAIL CLOSED: no counts, no promoted items (module docstring).
        return []
    total, served, paced = counts
    room = min(limit, PROMOTED_DAILY_CAP - total)
    if room <= 0:
        return []
    rows = [row for row in rows if served.get(row["id"], 0) < PER_BOOST_DAILY_CAP]
    shortlist = pacing_order(rows, paced, viewer, day)[:max(SHORTLIST, room)]
    if not shortlist:
        return []

    targets = _load_targets(actor, surface, shortlist, center, context, now, org_types)
    chosen = [row for row in shortlist if row["id"] in targets][:room]
    if not chosen:
        return []
    if not _record_served(viewer, day, chosen):
        return []
    return _payloads(actor, chosen, targets)


def _load_targets(actor, surface, shortlist, center, context, now, org_types=None):
    """{boost id: target} for the shortlisted boosts whose target loads, still
    passes eligibility and (a trial) fits this viewer."""
    from apps.recruitments.selectors.player_context_selectors import (
        PlayerContextSelector,
    )

    ids = {}
    for row in shortlist:
        ids.setdefault(row["type"], []).append(row["target_id"])

    loaded = {}
    if TargetType.POST in ids:
        loaded[TargetType.POST] = _load_posts(ids[TargetType.POST], actor)
    if TargetType.TRIAL in ids:
        if context is None:
            context = PlayerContextSelector.resolve(actor)
        loaded[TargetType.TRIAL] = _load_trials(ids[TargetType.TRIAL], actor, context, now)
    if TargetType.PAGE in ids:
        loaded[TargetType.PAGE] = _load_pages(ids[TargetType.PAGE], center, org_types)
    if TargetType.PROFILE in ids:
        loaded[TargetType.PROFILE] = _load_profiles(ids[TargetType.PROFILE], center, surface)

    targets = {}
    for row in shortlist:
        target = loaded.get(row["type"], {}).get(row["target_id"])
        if target is None:
            continue
        if not eligibility.target_ok(row["type"], target, now).ok:
            continue
        targets[row["id"]] = target
    return targets
