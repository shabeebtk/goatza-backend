"""
Shared fixtures for the scouting tests.

A scout and a coach (the two roles that may use scouting), three adult players
who play Football as midfielders, and the plan catalog (``PlansMixin``: plans
start OFF, ``go_live`` switches them on, ``grant(user, "player_pro")`` makes
an account Pro). Everything goes through the real views and services.
"""

import datetime

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User, UserProfile
from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.moderation.services.block_services import BlockService
from apps.organization.models import (
    Organization,
    OrganizationMember,
    OrganizationProfile,
)
from apps.scouting.models import Watchlist, WatchlistEntry
from apps.scouting.services.access import ensure_default_list
from apps.sports.models import Sport, SportPosition, UserSport, UserSportPosition
from apps.squads.tests.base import ADULT, MEDIA, child_birthdate, make_user
from core.actor import Actor

__all__ = [
    "K", "MEDIA", "ScoutingTestBase", "child_birthdate", "make_user",
    "scouting_fixtures",
]

K = FeatureKey

PLAN_LIMIT_MESSAGE = (
    "Your plan includes 25 players on your watchlists. Remove one to add "
    "another."
)


class ScoutingFixtures:
    """The helpers, without a TestCase: shared by the transaction test too."""

    def make_scouting_world(self):
        self.football = Sport.objects.create(name="Football", icon_name="mdi:soccer")
        self.midfielder = SportPosition.objects.create(
            sport=self.football, name="Midfielder"
        )
        self.scout = make_user("sam_scout", "Sam Scout", role=User.Role.SCOUT)
        self.coach = make_user("cara_coach", "Cara Coach", role=User.Role.COACH)
        self.p1 = self.make_player("asha", "Asha Player", city="Kochi")
        self.p2 = self.make_player("bilal", "Bilal Player", city="Thrissur")
        self.p3 = self.make_player("chen", "Chen Player", city="Kannur")

    def give_sport(self, user, position=True):
        UserSport.objects.create(user=user, sport=self.football, is_primary=True)
        if position:
            UserSportPosition.objects.create(
                user=user, sport=self.football, position=self.midfielder,
                is_primary=True,
            )

    def make_player(self, username, name=None, *, sport=True, city="Kochi", **kwargs):
        user = make_user(username, name, **kwargs)
        UserProfile.objects.filter(user=user).update(city=city)
        user.profile.city = city
        if sport:
            self.give_sport(user)
        return user

    def many_players(self, count, prefix="pl", *, names=None, with_sport=True):
        """
        ``count`` visible players in two bulk inserts (no terms, no consent:
        they are only ever the subject of an entry, never a requester).
        """
        users = User.objects.bulk_create([
            User(
                email=f"{prefix}{index}@example.com",
                username=f"{prefix}{index:03d}",
                role=User.Role.PLAYER,
            )
            for index in range(count)
        ])
        UserProfile.objects.bulk_create([
            UserProfile(
                user=user,
                name=(names[index] if names else f"Zed {index:03d}"),
                birthdate=ADULT,
                city="Kochi",
            )
            for index, user in enumerate(users)
        ])
        if with_sport:
            UserSport.objects.bulk_create([
                UserSport(user=user, sport=self.football, is_primary=True)
                for user in users
            ])
            UserSportPosition.objects.bulk_create([
                UserSportPosition(
                    user=user, sport=self.football, position=self.midfielder,
                    is_primary=True,
                )
                for user in users
            ])
        return users

    def default_list(self, owner=None):
        return ensure_default_list(owner or self.scout)

    def make_list(self, name, owner=None, order=1):
        owner = owner or self.scout
        ensure_default_list(owner)
        return Watchlist.objects.create(owner=owner, name=name, order=order)

    def entry(self, player, watchlist=None, owner=None, **fields):
        owner = owner or self.scout
        watchlist = watchlist or ensure_default_list(owner)
        return WatchlistEntry.objects.create(
            watchlist=watchlist, owner=owner, player=player, **fields
        )

    def bulk_entries(self, players, watchlist=None, owner=None, start=None):
        """One entry per player, added one minute apart (newest last)."""
        owner = owner or self.scout
        watchlist = watchlist or ensure_default_list(owner)
        start = start or timezone.now() - datetime.timedelta(days=1)
        return WatchlistEntry.objects.bulk_create([
            WatchlistEntry(
                watchlist=watchlist, owner=owner, player=player,
                added_at=start + datetime.timedelta(minutes=index),
            )
            for index, player in enumerate(players)
        ])

    def block(self, blocker, target):
        BlockService.block(Actor(actor_type="user", user=blocker), target_user=target)

    def unblock(self, blocker, target):
        BlockService.unblock(Actor(actor_type="user", user=blocker), target_user=target)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MEDIA_PUBLIC_BASE_URL=MEDIA,
    FRONTEND_BASE_URL="https://goatza.test",
)
class ScoutingTestBase(ScoutingFixtures, PlansMixin, APITestCase):

    def setUp(self):
        super().setUp()
        self.make_scouting_world()

    # ---- plans ----

    def free(self):
        """Plans live; the scout has no plan of their own (Free)."""
        self.go_live()

    def pro(self, user=None):
        self.go_live()
        self.grant(user or self.scout, "player_pro")

    # ---- requests (as the person, X-Actor: user) ----

    def get(self, user, path, **params):
        self.client.force_authenticate(user=user)
        return self.client.get(f"/scouting/{path}", params)

    def post(self, user, path, data=None):
        self.client.force_authenticate(user=user)
        return self.client.post(f"/scouting/{path}", data or {}, format="json")

    def patch(self, user, path, data):
        self.client.force_authenticate(user=user)
        return self.client.patch(f"/scouting/{path}", data, format="json")

    def add(self, player, user=None, list_id=None):
        body = {"username": player.username if isinstance(player, User) else player}
        if list_id is not None:
            body["list_id"] = str(list_id)
        return self.post(user or self.scout, "entries", body)

    def edit(self, entry, data, user=None):
        return self.patch(user or self.scout, f"entries/{entry.id}", data)

    def entries(self, watchlist=None, user=None, **params):
        user = user or self.scout
        watchlist = watchlist or ensure_default_list(user)
        return self.get(user, f"lists/{watchlist.id}/entries", **params)

    def as_org(self, user, org, method, path, data=None):
        self.client.force_authenticate(user=user)
        headers = {
            "HTTP_X_ACTOR_TYPE": "organization",
            "HTTP_X_ACTOR_ID": str(org.id),
        }
        if method == "get":
            return self.client.get(f"/scouting/{path}", **headers)
        return getattr(self.client, method)(
            f"/scouting/{path}", data or {}, format="json", **headers
        )

    def make_org(self, owner):
        org = Organization.objects.create(
            name="Scout FC", username="scoutfc", type=Organization.Type.CLUB
        )
        OrganizationProfile.objects.create(organization=org, logo=f"{MEDIA}/logo.webp")
        OrganizationMember.objects.create(
            organization=org, user=owner, role=OrganizationMember.Role.OWNER
        )
        return org

    # ---- assertions ----

    def assert_error(self, response, code, status_code=400, field=None):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertFalse(response.data["success"])
        self.assertEqual(response.data["data"]["code"], code, response.data)
        if field:
            self.assertIn(field, response.data["data"]["errors"], response.data)

    def assert_needs_pro(self, response):
        return self.assert_plan_required(
            response, K.PERSON_SCOUT_TOOLS, plan="player_free", upgrade="player_pro"
        )

    def ids(self, response):
        return [row["id"] for row in response.data["data"]["results"]]


def scouting_fixtures():
    return ScoutingFixtures()
