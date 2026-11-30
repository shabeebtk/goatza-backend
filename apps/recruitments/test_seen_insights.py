"""
"Seen by the club" (RecruitmentApplication.first_viewed_at) and application
insights (Pro, person.application_insights): what stamps and what never does,
My applications, the insights endpoint, and the club's list staying the same
whoever has Pro.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User, UserProfile
from apps.billing.tests.base import BillingTestBase
from apps.billing.tests.payments_base import PaymentsTestBase
from apps.recruitments.models import (
    Recruitment,
    RecruitmentAgeCategory,
    RecruitmentApplication,
    RecruitmentPosition,
    TrialSession,
)
from apps.recruitments.services.application_insights_service import (
    application_insights,
    get_own_application,
)
from apps.recruitments.services.recruitment_service import RecruitmentService
from apps.sports.models import SportPosition, UserSport, UserSportPosition
from core.actor import Actor

KOCHI = (9.9312, 76.2673)
NEAR = (9.9700, 76.2800)
MY_URL = "/recruitments/applications/my"


class _SeenMixin:
    """The academy's paid trial in Kochi, and p1, p2, p3 applying in that
    order (p3 then withdraws)."""

    def setUp(self):
        super().setUp()
        self.keeper = SportPosition.objects.create(
            sport=self.football, name="Goalkeeper"
        )
        now = timezone.now()
        self.trial = Recruitment.objects.create(
            organization=self.org, sport=self.football, title="Kochi Trial",
            recruitment_type="open_trial", status=Recruitment.Status.ACTIVE,
            visibility=Recruitment.Visibility.PUBLIC,
            latitude=KOCHI[0], longitude=KOCHI[1], published_at=now,
            application_deadline=now + timedelta(days=10),
            is_paid=True, fee_amount=Decimal("100.00"),
        )
        TrialSession.objects.create(recruitment=self.trial, date=date(2030, 7, 12))
        RecruitmentService._sync_trial_window(self.trial)
        RecruitmentPosition.objects.create(
            recruitment=self.trial, position=self.striker, is_primary=True
        )
        RecruitmentAgeCategory.objects.create(
            recruitment=self.trial, title="Senior",
            min_birth_year=1990, max_birth_year=2005,
        )
        self.trial.refresh_from_db()

        # p1 matches: football, a striker, near Kochi, born 1995.
        UserProfile.objects.filter(user=self.p1).update(
            latitude=NEAR[0], longitude=NEAR[1]
        )
        UserSport.objects.create(user=self.p1, sport=self.football, is_primary=True)
        UserSportPosition.objects.create(
            user=self.p1, sport=self.football, position=self.striker,
            is_primary=True,
        )
        # p2 doesn't: cricket, no location, born 1980.
        UserSport.objects.create(user=self.p2, sport=self.cricket, is_primary=True)
        UserProfile.objects.filter(user=self.p2).update(birthdate=date(1980, 1, 1))
        # Fresh rows, as a real request loads them: the fixture's instances
        # still hold the profiles they were created with.
        self.p1 = User.objects.get(pk=self.p1.pk)
        self.p2 = User.objects.get(pk=self.p2.pk)

        self.a1 = self._apply(self.p1)
        self.a2 = self._apply(self.p2)
        self.a3 = self._apply(self.p3, status="withdrawn")

    def _apply(self, user, status="applied"):
        return RecruitmentApplication.objects.create(
            recruitment=self.trial, applicant=user, shared_name=user.username,
            shared_phone="9999999999", status=status,
        )

    def org_call(self, method, path, data=None):
        headers = self._org_headers(self.owner)
        call = getattr(self.client, method)
        if method == "get":
            return call(path, data or {}, **headers)
        return call(path, data or {}, format="json", **headers)

    def stamp(self, application):
        application.refresh_from_db()
        return application.first_viewed_at

    def pro(self, user):
        self.go_live()
        self.grant(user, "player_pro")


class SeenStampTests(_SeenMixin, BillingTestBase):

    def test_the_detail_get_stamps_once_and_never_overwrites(self):
        response = self.org_call(
            "get", f"/recruitments/applications/{self.a1.id}/details"
        )
        self.assertEqual(response.status_code, 200, response.data)
        first = self.stamp(self.a1)
        self.assertIsNotNone(first)

        self.org_call("get", f"/recruitments/applications/{self.a1.id}/details")
        self.assertEqual(self.stamp(self.a1), first)

    def test_a_status_change_stamps(self):
        earlier = timezone.now() - timedelta(days=3)
        RecruitmentApplication.objects.filter(pk=self.a2.pk).update(
            first_viewed_at=earlier
        )
        response = self.org_call(
            "post", f"/recruitments/applications/{self.a1.id}/status",
            {"status": "trial_confirmed"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(self.stamp(self.a1))

        self.org_call(
            "post", f"/recruitments/applications/{self.a2.id}/status",
            {"status": "trial_confirmed"},
        )
        self.assertEqual(self.stamp(self.a2), earlier)

    def test_a_bulk_status_change_stamps_the_changed_ones(self):
        response = self.org_call(
            "post", f"/recruitments/{self.trial.id}/applications/bulk-status",
            {"application_ids": [str(self.a1.id), str(self.a2.id)],
             "status": "trial_confirmed"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(self.stamp(self.a1))
        self.assertIsNotNone(self.stamp(self.a2))
        self.assertIsNone(self.stamp(self.a3))

    def test_a_fee_mark_stamps(self):
        response = self.org_call(
            "patch", f"/recruitments/applications/{self.a1.id}/fee",
            {"fee_paid": True},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(self.stamp(self.a1))

        response = self.org_call(
            "post", f"/recruitments/{self.trial.id}/applications/bulk-fee",
            {"application_ids": [str(self.a2.id)], "fee_paid": True},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNotNone(self.stamp(self.a2))

    def test_the_list_export_messaging_and_announcements_never_stamp(self):
        base = f"/recruitments/{self.trial.id}"
        self.assertEqual(
            self.org_call("get", f"{base}/applications").status_code, 200
        )
        self.org_call("get", f"{base}/applications/export")
        self.org_call(
            "post", f"{base}/applications/message",
            {"application_ids": [str(self.a1.id)], "body": "See you there"},
        )
        self.org_call(
            "post", f"{base}/announcements",
            {"title": "Venue", "body": "Moved to ground 2",
             "audience": "all_applicants"},
        )
        for application in (self.a1, self.a2, self.a3):
            self.assertIsNone(self.stamp(application))

    def test_the_players_own_reads_never_stamp(self):
        self.client.force_authenticate(user=self.p1)
        self.client.get(MY_URL)
        self.client.get(f"/recruitments/applications/{self.a1.id}/insights")
        self.client.get(f"/recruitments/applications/{self.a1.id}/details")
        self.assertIsNone(self.stamp(self.a1))


class MyApplicationsInsightTests(_SeenMixin, BillingTestBase):

    def my_row(self, user, application):
        self.client.force_authenticate(user=user)
        response = self.client.get(MY_URL)
        self.assertEqual(response.status_code, 200, response.data)
        rows = {row["id"]: row for row in response.data["data"]["results"]}
        return rows[str(application.id)]

    def test_locked_hides_the_stamp(self):
        RecruitmentApplication.objects.filter(pk=self.a1.pk).update(
            first_viewed_at=timezone.now()
        )
        row = self.my_row(self.p1, self.a1)
        self.assertIsNone(row["seen_by_club_at"])
        self.assertTrue(row["insights_locked"])

    def test_pro_shows_the_stamp(self):
        RecruitmentApplication.objects.filter(pk=self.a1.pk).update(
            first_viewed_at=timezone.now()
        )
        self.pro(self.p1)
        row = self.my_row(self.p1, self.a1)
        self.assertIsNotNone(row["seen_by_club_at"])
        self.assertFalse(row["insights_locked"])

        unopened = self.my_row(self.p2, self.a2)
        self.assertIsNone(unopened["seen_by_club_at"])
        self.assertTrue(unopened["insights_locked"])


class InsightsEndpointTests(_SeenMixin, BillingTestBase):

    def insights(self, user, application):
        self.client.force_authenticate(user=user)
        return self.client.get(
            f"/recruitments/applications/{application.id}/insights"
        )

    def test_the_locked_shape(self):
        response = self.insights(self.p2, self.a2)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {
            "locked": True, "applicants_count": 2, "seen_by_club_at": None,
            "applied_rank": None, "match": None,
        })

    def test_unlocked_numbers_and_a_matching_player(self):
        seen = timezone.now() - timedelta(hours=2)
        RecruitmentApplication.objects.filter(pk=self.a1.pk).update(
            first_viewed_at=seen
        )
        self.pro(self.p1)

        data = self.insights(self.p1, self.a1).data["data"]
        self.assertFalse(data["locked"])
        self.assertEqual(data["applicants_count"], 2)
        self.assertEqual(data["applied_rank"], 1)
        self.assertIsNotNone(data["seen_by_club_at"])

        match = data["match"]
        self.assertEqual(match["sport_match"], "primary")
        self.assertIs(match["position_match"], True)
        self.assertEqual(match["your_positions"], ["Striker"])
        self.assertEqual(match["wanted_positions"], ["Striker"])
        self.assertIsInstance(match["distance_km"], int)
        self.assertLessEqual(match["distance_km"], 6)
        self.assertFalse(match["is_remote"])
        self.assertIs(match["age_eligible"], True)
        self.assertEqual(match["age_category"], "Senior")
        self.assertEqual(match["based_on"], "profile_today")

    def test_a_non_matching_player(self):
        self.pro(self.p2)
        data = self.insights(self.p2, self.a2).data["data"]
        self.assertEqual(data["applied_rank"], 2)
        self.assertIsNone(data["seen_by_club_at"])

        match = data["match"]
        self.assertEqual(match["sport_match"], "none")
        self.assertIsNone(match["position_match"])
        self.assertEqual(match["your_positions"], [])
        self.assertIsNone(match["distance_km"])
        self.assertIs(match["age_eligible"], False)
        self.assertIsNone(match["age_category"])

    def test_someone_elses_application_and_a_deleted_trial_are_404(self):
        self.pro(self.p1)
        self.assertEqual(self.insights(self.p1, self.a2).status_code, 404)

        Recruitment.objects.filter(pk=self.trial.pk).update(is_deleted=True)
        self.assertEqual(self.insights(self.p1, self.a1).status_code, 404)

    def test_an_org_actor_is_refused(self):
        response = self.org_call(
            "get", f"/recruitments/applications/{self.a1.id}/insights"
        )
        self.assertEqual(response.status_code, 403)

    def test_the_query_ceiling(self):
        actor = Actor(actor_type="user", user=self.p1)

        def run():
            application = get_own_application(self.p1, self.a1.id)
            return application_insights(actor, application)

        run()  # warms the entitlement cache
        with CaptureQueriesContext(connection) as locked:
            self.assertTrue(run()["locked"])
        self.assertLessEqual(len(locked), 1)

        self.pro(self.p1)
        run()
        with CaptureQueriesContext(connection) as unlocked:
            self.assertFalse(run()["locked"])
        self.assertLessEqual(len(unlocked), 11)


class ClubListUnchangedByProTests(_SeenMixin, BillingTestBase):

    def test_order_and_payload_are_identical_with_or_without_pro(self):
        self.go_live()
        url = f"/recruitments/{self.trial.id}/applications"

        before = self.org_call("get", url).data["data"]
        self.grant(self.p2, "player_pro")
        self.p2.refresh_from_db()
        self.assertTrue(self.p2.is_pro)
        after = self.org_call("get", url).data["data"]

        self.assertEqual(before, after)
        self.assertEqual(
            [row["id"] for row in after["results"]],
            [row["id"] for row in before["results"]],
        )


class ProBySubscriptionTests(_SeenMixin, PaymentsTestBase):
    """A paid subscription unlocks exactly what a grant does."""

    def test_insights_and_profile_viewers_unlock_with_a_subscription(self):
        self.make_sub(owner=self.p1)

        self.client.force_authenticate(user=self.p1)
        data = self.client.get(
            f"/recruitments/applications/{self.a1.id}/insights"
        ).data["data"]
        self.assertFalse(data["locked"])

        response = self.client.get("/profile-views")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["data"]["locked"])
        self.assertFalse(self.client.get(MY_URL).data["data"]["results"][0]["insights_locked"])
