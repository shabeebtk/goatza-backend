"""
Fixtures for the boosts tests. Nothing is faked but time (``now=``) and, where
a test says so, the cache.

``BoostsTestBase`` = CreditsTestBase (an academy in Kochi with owner / coach /
staff, three adult players, plans live, ``credits_open`` on) + the boost
prices + ``boosts_open`` on + places: the academy's branch is in Kochi, the
three players live ~4.5 km away and play Football.
"""

from datetime import date, timedelta

from django.core.cache import cache
from django.utils import timezone

from apps.accounts.models import User, UserProfile
from apps.billing.entitlements import account_for_org, account_for_user
from apps.boosts.catalog import seed_prices
from apps.boosts.models import Boost, BoostPrice
from apps.boosts.selectors import delivery
from apps.boosts.services import boost_service
from apps.credits.tests.base import CreditsTestBase
from apps.posts.models import Post
from apps.recruitments.models import (
    Recruitment,
    RecruitmentApplication,
    RecruitmentPosition,
    TrialSession,
)
from apps.recruitments.services.recruitment_service import RecruitmentService
from apps.sports.models import UserSport, UserSportPosition
from apps.squads.tests.base import make_user, org_actor
from core.actor import Actor

KOCHI = (9.9312, 76.2673)
NEAR = (9.9700, 76.2800)           # ~4.5 km from KOCHI
THRISSUR = (10.5276, 76.2144)      # ~66 km
BANGALORE = (12.9716, 77.5946)     # ~360 km
TRIAL_DAY = date(2030, 7, 12)


class BoostsTestBase(CreditsTestBase):

    def setUp(self):
        super().setUp()
        seed_prices(BoostPrice)
        self.switch(boosts_open=True)
        self.branch.latitude, self.branch.longitude = KOCHI
        self.branch.save()
        for player in (self.p1, self.p2, self.p3):
            self.place(player, NEAR)
            self.plays(player)

    # ---- people and places ----

    def place(self, user, point):
        latitude, longitude = point if point else (None, None)
        UserProfile.objects.filter(user=user).update(
            latitude=latitude, longitude=longitude
        )
        user.refresh_from_db()

    def plays(self, user, sport=None, primary=True, positions=()):
        UserSport.objects.create(
            user=user, sport=sport or self.football, is_primary=primary
        )
        for index, position in enumerate(positions):
            UserSportPosition.objects.create(
                user=user, sport=position.sport, position=position,
                is_primary=(index == 0),
            )

    def person_at(self, username, point=NEAR, role=User.Role.PLAYER, sport=True,
                  **fields):
        user = make_user(username, role=role, **fields)
        self.place(user, point)
        if sport:
            self.plays(user)
        return user

    def actor(self, user):
        return Actor(actor_type="user", user=user)

    def club_actor(self, member=None):
        return org_actor(member or self.owner_member)

    def account(self, owner):
        if isinstance(owner, User):
            return account_for_user(owner)
        return account_for_org(owner)

    # ---- things to boost ----

    def trial(self, *, positions=(), at=KOCHI, day=TRIAL_DAY, organization=None,
              **overrides):
        now = timezone.now()
        latitude, longitude = at if at else (None, None)
        data = dict(
            organization=organization or self.org,
            sport=self.football,
            title="Kochi Open Trial",
            recruitment_type="open_trial",
            status=Recruitment.Status.ACTIVE,
            visibility=Recruitment.Visibility.PUBLIC,
            latitude=latitude,
            longitude=longitude,
            published_at=now,
            application_deadline=now + timedelta(days=10),
        )
        data.update(overrides)
        trial = Recruitment.objects.create(**data)
        if day:
            TrialSession.objects.create(recruitment=trial, date=day)
        RecruitmentService._sync_trial_window(trial)
        for index, position in enumerate(positions):
            RecruitmentPosition.objects.create(
                recruitment=trial, position=position, is_primary=(index == 0)
            )
        trial.refresh_from_db()
        return trial

    def post(self, author, content="A post", **fields):
        fields.setdefault("visibility", Post.Visibility.PUBLIC)
        fields.setdefault("sport", self.football)
        if isinstance(author, User):
            fields["author_user"] = author
        else:
            fields["author_org"] = author
        return Post.objects.create(content=content, **fields)

    def apply(self, trial, user):
        return RecruitmentApplication.objects.create(
            recruitment=trial, applicant=user, shared_name=user.username,
            shared_phone="9999999999", status="applied",
        )

    # ---- boosts ----

    def start(self, target_type, target, *, by=None, days=7, credits=2000,
              now=None, **options):
        """Start a boost through the service, as ``by`` (a person, or an org
        member; the academy's owner by default for an org's target), after
        giving the paying account enough credits."""
        actor = self._actor_for(target_type, target, by)
        payer = self.account(actor.organization if actor.is_org else actor.user)
        if credits:
            self.give(payer, credits, now=now)
        with self.captureOnCommitCallbacks(execute=True):
            boost = boost_service.start(
                actor, target_type=target_type, target_id=str(target.pk),
                days=days, now=now, **options,
            )
        delivery.forget_candidates()
        return Boost.objects.get(pk=boost.pk)

    def _actor_for(self, target_type, target, by):
        if hasattr(by, "organization_id") and hasattr(by, "role"):
            return self.club_actor(by)          # an OrganizationMember
        if isinstance(by, User):
            return self.actor(by)
        if target_type in ("trial", "page"):
            return self.club_actor()
        if target_type == "post" and target.author_org_id:
            return self.club_actor()
        if target_type == "post":
            return self.actor(target.author_user)
        return self.actor(target)

    def fresh(self):
        """Forget the candidates entry and every frequency count."""
        cache.clear()

    # ---- requests ----

    def api(self, user, method, path, data=None, org=None, **params):
        """A boosts request (``path`` under /boosts/, or a full path)."""
        url = path if path.startswith("/") else f"/boosts/{path}".rstrip("/")
        headers = {}
        if org is not None:
            headers = self._org_headers(user, org)
        else:
            self.client.force_authenticate(user=user)
        with self.captureOnCommitCallbacks(execute=True):
            if method == "get":
                return self.client.get(url, params, **headers)
            return getattr(self.client, method)(
                url, data if data is not None else {}, format="json", **headers
            )
