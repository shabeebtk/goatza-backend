"""
Squads, members, branches, programs, photos and featured players: Free is
refused with the plan's 403, a grant goes up to its own number, the code's
ceiling still answers with its OLD code and sentence, and with plans off none
of it happened.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from apps.billing.catalog import FeatureKey as K
from apps.billing.tests.base import BillingTestBase
from apps.organization.models import (
    OrganizationInvite,
    OrganizationLocation,
    OrganizationMember,
)
from apps.organization.services.organization_member_service import (
    OrganizationMemberService,
)
from apps.orgpages import constants as C
from apps.orgpages.models import FacilityPhoto, FeaturedPlayer, Program
from apps.orgpages.tests.base import make_user, program_body
from apps.squads.models import Squad
from apps.squads.services.squad_service import SquadService

MEMBER_SERVICE = "apps.organization.services.organization_member_service"


class OrgTestBase(BillingTestBase):

    def org_call(self, method, path, data=None, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(
                path, data or {}, format="json",
                **self._org_headers(user or self.owner),
            )

    def post(self, path, data=None, user=None):
        return self.org_call("post", path, data, user)


class SquadLimitTests(OrgTestBase):

    def setUp(self):
        super().setUp()
        self._patch("apps.squads.services.squad_service.enqueue")

    def create(self, name):
        return self.post(
            "/squads/create", {"name": name, "sport_id": str(self.football.id)}
        )

    def fill(self, count):
        for index in range(count):
            Squad.objects.create(
                organization=self.org, sport=self.football, name=f"Squad {index}"
            )

    def test_free_is_refused_at_its_number(self):
        self.go_live()
        self.fill(1)
        self.assertEqual(self.create("Second").status_code, 201)

        data = self.assert_plan_limit(
            self.create("Third"), K.ORG_SQUADS, limit=2, used=2,
            message="Your plan includes 2 squads.",
        )
        self.assertEqual(data["feature_name"], "Squads")
        self.assertEqual(data["audience"], "organization")
        self.assertEqual(data["upgrade"]["value"], 50)
        self.assertTrue(data["pricing_visible"])
        self.assertFalse(data["subscriptions_open"])

    def test_over_the_limit_keeps_everything_and_only_stops_adding(self):
        self.fill(5)
        self.go_live()
        self.assert_plan_limit(self.create("Sixth"), K.ORG_SQUADS, limit=2, used=5)
        self.assertEqual(
            Squad.objects.filter(organization=self.org, is_deleted=False).count(), 5
        )
        # And what it has still works.
        squad = Squad.objects.filter(organization=self.org).first()
        response = self.org_call(
            "patch", f"/squads/{squad.id}/update", {"name": "Renamed"}
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_a_deleted_squad_gives_its_place_back(self):
        self.fill(2)
        self.go_live()
        Squad.objects.filter(organization=self.org).update(is_deleted=True)
        self.assertEqual(self.create("New").status_code, 201)

    def test_a_grant_goes_further_and_the_ceiling_still_answers(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.fill(3)
        self.assertEqual(self.create("Fourth").status_code, 201)

        with patch.object(SquadService, "MAX_SQUADS_PER_ORG", 4):
            response = self.create("Fifth")
        self.assert_error(response, "squad_limit")
        self.assertEqual(response.data["message"], "You can have up to 4 squads.")

    def test_plans_off_is_unchanged(self):
        self.grant(self.org, "club_pro")
        self.fill(3)
        self.assertEqual(self.create("Fourth").status_code, 201)
        with patch.object(SquadService, "MAX_SQUADS_PER_ORG", 4):
            response = self.create("Fifth")
        self.assert_error(response, "squad_limit")
        self.assertEqual(response.data["message"], "You can have up to 4 squads.")

    def test_permission_comes_before_the_plan(self):
        self.go_live()
        self.fill(2)
        response = self.post(
            "/squads/create",
            {"name": "X", "sport_id": str(self.football.id)},
            user=self.staff,
        )
        self.assert_error(response, "forbidden", 403)


class MemberLimitTests(OrgTestBase):
    """The base org has an owner, a coach and a staff member: three already."""

    def setUp(self):
        super().setUp()
        self.mail = self._patch(f"{MEMBER_SERVICE}.send_org_invite_email")
        self._patch(f"{MEMBER_SERVICE}.safe_group_send")

    def invite(self, user):
        return self.post(
            "/organizations/members/invite",
            {"user_id": str(user.id), "role": "staff"},
        )

    def open_invite(self, user):
        return OrganizationInvite.objects.create(
            organization=self.org,
            role="staff",
            invited_by=self.owner_member,
            invited_user=user,
            token_hash=uuid.uuid4().hex,
            expires_at=timezone.now() + timedelta(days=14),
        )

    def accept(self, invite, user):
        self.client.force_authenticate(user=user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                f"/organizations/invites/{invite.id}/accept", {}, format="json"
            )

    def test_free_is_refused_and_an_open_invite_takes_a_place(self):
        self.go_live()
        self.assert_plan_limit(
            self.invite(self.p1), K.ORG_MEMBERS, limit=3, used=3,
            message=(
                "Your plan includes 3 members, counting invites still waiting "
                "for an answer."
            ),
        )

        self.set_value("club_free", K.ORG_MEMBERS, limit=4)
        self.assertEqual(self.invite(self.p1).status_code, 201)
        self.assert_plan_limit(self.invite(self.p2), K.ORG_MEMBERS, limit=4, used=4)

        # Cancelled, so the place is free again.
        OrganizationInvite.objects.update(status="cancelled")
        self.assertEqual(self.invite(self.p2).status_code, 201)

    def test_an_expired_invite_does_not_take_a_place(self):
        self.go_live()
        self.set_value("club_free", K.ORG_MEMBERS, limit=4)
        invite = self.open_invite(self.p1)
        OrganizationInvite.objects.filter(id=invite.id).update(
            expires_at=timezone.now() - timedelta(days=1)
        )
        self.assertEqual(self.invite(self.p2).status_code, 201)

    def test_an_email_invite_is_held_to_it_too(self):
        self.go_live()
        response = self.post(
            "/organizations/members/invite",
            {"email": "someone@else.example", "role": "staff"},
        )
        self.assert_plan_limit(response, K.ORG_MEMBERS, limit=3, used=3)

    def test_a_grant_goes_further_and_the_ceiling_still_answers(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.assertEqual(self.invite(self.p1).status_code, 201)

        # Three members and one open invite at a ceiling of four: the cap has
        # never counted invites, so it says yes to the invite below it...
        with patch(f"{MEMBER_SERVICE}.MAX_ACTIVE_MEMBERS", 4):
            self.assertEqual(self.invite(self.p2).status_code, 201)
        # ...and no once the members alone are at it.
        with patch(f"{MEMBER_SERVICE}.MAX_ACTIVE_MEMBERS", 3):
            response = self.invite(self.p3)
        self.assert_error(response, "member_limit")
        self.assertEqual(
            response.data["message"], "An organization can have up to 3 members."
        )

    def test_plans_off_is_unchanged(self):
        self.assertEqual(self.invite(self.p1).status_code, 201)
        with patch(f"{MEMBER_SERVICE}.MAX_ACTIVE_MEMBERS", 4):
            # 3 members + 1 open invite == 4, and it is still allowed.
            self.assertEqual(self.invite(self.p2).status_code, 201)
        with patch(f"{MEMBER_SERVICE}.MAX_ACTIVE_MEMBERS", 3):
            self.assert_error(self.invite(self.p3), "member_limit")

    def test_accepting_into_a_full_plan_is_member_limit_not_a_plan_error(self):
        invite = self.open_invite(self.p1)
        self.go_live()

        response = self.accept(invite, self.p1)

        self.assert_error(response, "member_limit")
        self.assertEqual(
            response.data["message"],
            "Bright Academy can't add more members on its current plan. Ask an "
            "owner to make room.",
        )
        self.assertNotIn("upgrade", response.data["data"])
        invite.refresh_from_db()
        self.assertEqual(invite.status, "pending")

        # Room again: the same invite works.
        self.grant(self.org, "club_pro")
        self.assertEqual(self.accept(invite, self.p1).status_code, 200)

    def test_accepting_does_not_count_the_other_open_invites(self):
        self.set_value("club_free", K.ORG_MEMBERS, limit=4)
        first, _ = self.open_invite(self.p1), self.open_invite(self.p2)
        self.go_live()
        self.assertEqual(self.accept(first, self.p1).status_code, 200)

    def test_rejoining_counts_like_joining(self):
        row = OrganizationMember.objects.create(
            organization=self.org, user=self.p1, role="staff"
        )
        OrganizationMember.all_objects.filter(id=row.id).update(status="left")
        invite = self.open_invite(self.p1)
        self.go_live()
        self.assert_error(self.accept(invite, self.p1), "member_limit")

    def test_the_ceiling_sentence_for_the_person_joining_is_unchanged(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        invite = self.open_invite(self.p1)
        with patch(f"{MEMBER_SERVICE}.MAX_ACTIVE_MEMBERS", 3):
            response = self.accept(invite, self.p1)
        self.assert_error(response, "member_limit")
        self.assertEqual(
            response.data["message"],
            "Bright Academy has reached its limit of 3 members.",
        )

    def test_nobody_is_removed_by_a_limit(self):
        for index in range(4):
            OrganizationMember.objects.create(
                organization=self.org, user=make_user(f"extra{index}"), role="staff"
            )
        self.go_live()
        self.assert_plan_limit(self.invite(self.p1), K.ORG_MEMBERS, limit=3, used=7)
        self.assertEqual(
            OrganizationMember.objects.filter(organization=self.org).count(), 7
        )
        self.assertTrue(
            OrganizationMemberService.is_organization_member(self.org, self.staff)
        )


class BranchLimitTests(OrgTestBase):
    """The base org has one branch already."""

    def add(self, **fields):
        return self.post(
            "/organizations/locations/upsert",
            {"name": "Second", "city": "Kochi", "country_code": "IN", **fields},
        )

    def test_free_is_refused_at_one(self):
        self.go_live()
        self.assert_plan_limit(
            self.add(), K.ORG_BRANCHES, limit=1, used=1,
            message="Your plan includes 1 branch.",
        )
        self.assertEqual(OrganizationLocation.objects.count(), 1)

    def test_a_refused_branch_does_not_move_the_primary(self):
        self.go_live()
        self.add(is_primary=True)
        self.branch.refresh_from_db()
        self.assertTrue(self.branch.is_primary)

    def test_editing_one_is_never_checked(self):
        OrganizationLocation.objects.create(
            organization=self.org, name="B", city="Kannur", country_code="IN"
        )
        self.go_live()
        response = self.add(id=str(self.branch.id), name="Renamed")
        self.assertEqual(response.status_code, 200, response.data)
        self.branch.refresh_from_db()
        self.assertEqual(self.branch.name, "Renamed")
        self.assertEqual(OrganizationLocation.objects.count(), 2)

    def test_the_first_branch_is_always_allowed(self):
        self.go_live()
        OrganizationLocation.objects.all().delete()
        self.assertEqual(self.add().status_code, 200)

    def test_a_grant_goes_up_to_its_number(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.set_value("club_pro", K.ORG_BRANCHES, limit=2)
        self.assertEqual(self.add().status_code, 200)
        self.assert_plan_limit(
            self.add(), K.ORG_BRANCHES, limit=2, used=2, plan="club_pro", upgrade=None
        )

    def test_plans_off_is_unchanged(self):
        for _ in range(3):
            self.assertEqual(self.add().status_code, 200)
        self.assertEqual(OrganizationLocation.objects.count(), 4)

    def test_creating_an_org_on_free_still_gets_its_first_branch(self):
        self.go_live()
        self.client.force_authenticate(user=self.p1)
        response = self.client.post(
            "/organizations/create",
            {
                "name": "New Club", "type": "club",
                "location": {"city": "Kochi", "country_code": "IN"},
            },
            format="json",
        )
        self.assertIn(response.status_code, (200, 201), response.data)
        self.assertEqual(
            OrganizationLocation.objects.exclude(organization=self.org).count(), 1
        )


class PageLimitTests(OrgTestBase):

    # ---- programs ----

    def test_programs(self):
        for index in range(5):
            self.make_program(name=f"P{index}")
        self.go_live()
        response = self.org_post(self.owner, "programs", program_body(self.football))
        self.assert_plan_limit(
            response, K.ORG_PROGRAMS, limit=5, used=5,
            message="Your plan includes 5 programs on your page.",
        )
        self.assertEqual(Program.objects.count(), 5)

        self.grant(self.org, "club_pro")
        response = self.org_post(self.owner, "programs", program_body(self.football))
        self.assertEqual(response.status_code, 201, response.data)

        with patch.object(C, "MAX_PROGRAMS", 6):
            response = self.org_post(self.owner, "programs", program_body(self.football))
        self.assert_error(response, "program_limit")
        self.assertEqual(response.data["message"], "You can add up to 6 programs.")

    def test_programs_with_plans_off(self):
        for index in range(5):
            self.make_program(name=f"P{index}")
        response = self.org_post(self.owner, "programs", program_body(self.football))
        self.assertEqual(response.status_code, 201, response.data)
        with patch.object(C, "MAX_PROGRAMS", 6):
            response = self.org_post(self.owner, "programs", program_body(self.football))
        self.assert_error(response, "program_limit")

    # ---- photos, per branch ----

    def _photos(self, count, branch=None):
        for index in range(count):
            key = self.page_key()
            FacilityPhoto.objects.create(
                location=branch or self.branch,
                photo_url=f"https://media.example.com/{key}",
                photo_public_id=key,
                order=index,
            )

    def _add_photo(self, branch=None):
        return self.org_post(
            self.owner, f"facilities/{(branch or self.branch).id}/photos",
            self.photo_body(),
        )

    def test_photos_are_counted_per_branch(self):
        self._photos(4)
        other = OrganizationLocation.objects.create(
            organization=self.org, name="B", city="Kannur", country_code="IN"
        )
        self.go_live()
        self.assert_plan_limit(
            self._add_photo(), K.ORG_FACILITY_PHOTOS, limit=4, used=4,
            message="Your plan includes 4 photos per branch.",
        )
        self.assertEqual(self._add_photo(other).status_code, 201)

        self.grant(self.org, "club_pro")
        self.assertEqual(self._add_photo().status_code, 201)
        with patch.object(C, "MAX_PHOTOS_PER_LOCATION", 5):
            response = self._add_photo()
        self.assert_error(response, "photo_limit")
        self.assertEqual(
            response.data["message"], "A location can have up to 5 photos."
        )

    def test_photos_with_plans_off(self):
        self._photos(5)
        self.assertEqual(self._add_photo().status_code, 201)
        with patch.object(C, "MAX_PHOTOS_PER_LOCATION", 6):
            self.assert_error(self._add_photo(), "photo_limit")

    # ---- featured players ----

    def _feature(self, user):
        self.verified_entry(user)
        return self.org_post(self.owner, "players", {"user_id": str(user.id)})

    def test_featured_players(self):
        self.set_value("club_free", K.ORG_FEATURED_PLAYERS, limit=1)
        self.assertEqual(self._feature(self.p1).status_code, 201)
        self.go_live()
        self.assert_plan_limit(
            self._feature(self.p2), K.ORG_FEATURED_PLAYERS, limit=1, used=1,
            message="Your plan lets you feature 1 player.",
        )
        self.assertEqual(FeaturedPlayer.objects.count(), 1)

        self.grant(self.org, "club_pro")
        self.assertEqual(self._feature(self.p3).status_code, 201)
        with patch.object(C, "MAX_FEATURED_PLAYERS", 2):
            response = self._feature(make_user("devi"))
        self.assert_error(response, "player_limit")
        self.assertEqual(response.data["message"], "You can feature up to 2 players.")

    def test_featured_players_with_plans_off(self):
        self.assertEqual(self._feature(self.p1).status_code, 201)
        with patch.object(C, "MAX_FEATURED_PLAYERS", 1):
            self.assert_error(self._feature(self.p2), "player_limit")
