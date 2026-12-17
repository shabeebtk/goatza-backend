"""POST /profile-views/record: who is recorded, once a day, with the right
snapshot, and never a refusal the caller can learn from."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings

from apps.moderation.models import Block
from apps.organization.models import Organization, OrganizationMember
from apps.profileviews.days import view_day
from apps.profileviews.models import ProfileView, ProfileViewSettings, ViewerKind
from apps.profileviews.tests.base import ProfileViewTestBase
from apps.profileviews.views.profile_view_views import RecordProfileViewAPIView


class RecordTests(ProfileViewTestBase):

    def assert_recorded(self, response, expected=True):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIs(response.data["data"]["recorded"], expected)

    def test_a_person_records_with_their_snapshot(self):
        self.assert_recorded(self.record(self.coach, self.p1.username))

        row = ProfileView.objects.get(profile=self.p1)
        self.assertEqual(row.viewer_user, self.coach)
        self.assertIsNone(row.viewer_org)
        self.assertEqual(row.viewer_key, f"u:{self.coach.pk}")
        self.assertEqual(row.viewer_kind, ViewerKind.COACH)
        self.assertEqual(row.place, "Kerala")
        self.assertFalse(row.is_private)
        self.assertFalse(row.viewer_is_minor)
        self.assertEqual(row.day, view_day())

    def test_an_org_records_as_the_org(self):
        self.assert_recorded(self.record(self.owner, self.p1.username, org=self.org))

        row = ProfileView.objects.get(profile=self.p1)
        self.assertEqual(row.viewer_org, self.org)
        self.assertEqual(row.viewer_user, self.owner)
        self.assertEqual(row.viewer_key, f"o:{self.org.pk}")
        self.assertEqual(row.viewer_kind, ViewerKind.ACADEMY)
        self.assertEqual(row.place, "Kerala")
        self.assertFalse(row.is_private)
        self.assertFalse(row.viewer_is_minor)

    def test_a_scout_and_a_minor_player_snapshot(self):
        self.record(self.scout, self.p1.username)
        self.make_minor(self.p2)
        self.record(self.p2, self.p1.username)

        scout_row = ProfileView.objects.get(viewer_user=self.scout)
        self.assertEqual(
            (scout_row.viewer_kind, scout_row.place), (ViewerKind.SCOUT, "Goa")
        )
        minor_row = ProfileView.objects.get(viewer_user=self.p2)
        self.assertEqual(minor_row.viewer_kind, ViewerKind.PLAYER)
        self.assertTrue(minor_row.viewer_is_minor)
        self.assertEqual(minor_row.place, "")

    def test_a_second_view_the_same_day_is_ignored_and_the_next_day_is_new(self):
        self.assert_recorded(self.record(self.coach, self.p1.username))
        self.assert_recorded(self.record(self.coach, self.p1.username))
        self.assertEqual(ProfileView.objects.filter(profile=self.p1).count(), 1)

        tomorrow = view_day() + timedelta(days=1)
        with patch(
            "apps.profileviews.services.record_service.view_day",
            return_value=tomorrow,
        ):
            self.assert_recorded(self.record(self.coach, self.p1.username))
        self.assertEqual(
            sorted(ProfileView.objects.values_list("day", flat=True)),
            [view_day(), tomorrow],
        )

    def test_the_person_and_the_org_are_separate_viewers(self):
        self.record(self.owner, self.p1.username)
        self.record(self.owner, self.p1.username, org=self.org)
        self.assertEqual(ProfileView.objects.filter(profile=self.p1).count(), 2)

    def test_your_own_profile_is_never_recorded(self):
        self.assert_recorded(self.record(self.p1, self.p1.username), False)
        # Acting as their own org is still them.
        self.assert_recorded(
            self.record(self.owner, self.owner.username, org=self.org), False
        )
        self.assertFalse(ProfileView.objects.exists())

    def test_a_block_either_way_is_not_recorded(self):
        Block.objects.create(blocker_user=self.p1, blocked_user=self.coach)
        Block.objects.create(blocker_user=self.scout, blocked_user=self.p1)
        Block.objects.create(blocker_user=self.p2, blocked_org=self.org)

        self.assert_recorded(self.record(self.coach, self.p1.username), False)
        self.assert_recorded(self.record(self.scout, self.p1.username), False)
        self.assert_recorded(
            self.record(self.owner, self.p2.username, org=self.org), False
        )
        self.assertFalse(ProfileView.objects.exists())

    def test_a_suspended_org_is_not_recorded(self):
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=True)
        response = self.record(self.owner, self.p1.username, org=self.org)
        self.assertNotEqual(response.status_code, 500)
        self.assertFalse(ProfileView.objects.exists())

    def test_an_unknown_username_is_200_recorded_false(self):
        self.assert_recorded(self.record(self.coach, "nobody_by_that_name"), False)
        self.assert_recorded(self.record(self.coach, ""), False)
        self.client.force_authenticate(user=self.coach)
        response = self.client.post(
            "/profile-views/record", {"username": 42}, format="json"
        )
        self.assert_recorded(response, False)

    def test_private_browsing_left_on_no_longer_hides_a_new_view(self):
        # "Browse privately" was removed on 16 Dec 2026: someone who switched
        # it on earlier still has the stored True, and is named from now on.
        ProfileViewSettings.objects.create(user=self.coach, private_browsing=True)
        self.assert_recorded(self.record(self.coach, self.p1.username))
        self.assertFalse(ProfileView.objects.get(viewer_user=self.coach).is_private)

    def test_an_inactive_profile_is_not_recorded(self):
        type(self.p1).objects.filter(pk=self.p1.pk).update(is_active=False)
        self.assert_recorded(self.record(self.coach, self.p1.username), False)

    def test_the_throttle_scope_exists(self):
        self.assertEqual(
            RecordProfileViewAPIView.throttle_scope, "profile_view_record"
        )
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertEqual(rates["profile_view_record"], "300/hour")

    def test_a_member_of_another_org_cannot_record_as_it(self):
        other = Organization.objects.create(
            name="Other Club", username="otherclub_pv",
            type=Organization.Type.CLUB,
        )
        OrganizationMember.objects.create(
            organization=other, user=self.p3, role=OrganizationMember.Role.OWNER
        )
        response = self.record(self.coach, self.p1.username, org=other)
        self.assertIn(response.status_code, (403, 404))
        self.assertFalse(ProfileView.objects.exists())
