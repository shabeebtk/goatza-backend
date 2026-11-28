"""Active trials, the applicant download, messaging many, and analytics history."""

import datetime
from unittest import mock

from apps.billing.catalog import FeatureKey as K
from apps.billing.tests.base import BillingTestBase
from apps.recruitments.models import (
    AnnouncementDelivery,
    Recruitment,
    RecruitmentAnnouncement,
    RecruitmentApplication,
    TrialSession,
)
from apps.recruitments.services.recruitment_service import RecruitmentService

FUTURE = datetime.date(2030, 6, 15)
PAST = datetime.date(2020, 6, 15)


class RecruitmentTestBase(BillingTestBase):

    def trial(self, day=FUTURE, status=Recruitment.Status.ACTIVE, **fields):
        fields.setdefault("recruitment_type", "open_trial")
        row = Recruitment.objects.create(
            organization=fields.pop("organization", self.org),
            sport=self.football,
            title=fields.pop("title", "Trial"),
            status=status,
            visibility=Recruitment.Visibility.PUBLIC,
            **fields,
        )
        if day:
            TrialSession.objects.create(recruitment=row, date=day)
            RecruitmentService._sync_trial_window(row)
            row.refresh_from_db()
        return row

    def create(self, **fields):
        body = {
            "title": "State Trials",
            "short_description": "Open trials.",
            "recruitment_type": "open_trial",
            "sport_id": str(self.football.id),
            "positions": [],
            "sessions": [{"date": "2030-06-15"}],
            **fields,
        }
        return self.client.post(
            "/recruitments/create", body, format="json",
            **self._org_headers(self.owner),
        )

    def set_status(self, row, status):
        return self.client.patch(
            f"/recruitments/{row.id}/status", {"status": status}, format="json",
            **self._org_headers(self.owner),
        )

    def live_count(self):
        return Recruitment.objects.filter(
            organization=self.org, status=Recruitment.Status.ACTIVE
        ).count()


class ActiveTrialTests(RecruitmentTestBase):

    def test_free_is_refused_at_two(self):
        self.go_live()
        self.assertEqual(self.create().status_code, 200)
        self.assertEqual(self.create().status_code, 200)

        self.assert_plan_limit(
            self.create(), K.ORG_ACTIVE_TRIALS, limit=2, used=2,
            message=(
                "Your plan includes 2 trials at a time. Close one to open another."
            ),
        )
        # Rolled back whole: nothing half-made is left behind.
        self.assertEqual(Recruitment.objects.count(), 2)

    def test_every_type_counts(self):
        self.trial(day=None, recruitment_type="player_looking")
        self.trial()
        self.go_live()
        self.assert_plan_limit(self.create(), K.ORG_ACTIVE_TRIALS, limit=2, used=2)

    def test_what_does_not_count(self):
        self.trial(day=PAST)                                    # over
        self.trial(status=Recruitment.Status.CLOSED)
        self.trial(status=Recruitment.Status.DRAFT)
        self.trial(is_deleted=True)
        self.go_live()
        self.assertEqual(self.create().status_code, 200)
        self.assertEqual(self.create().status_code, 200)
        self.assert_plan_limit(self.create(), K.ORG_ACTIVE_TRIALS, limit=2, used=2)

    def test_a_draft_is_never_refused(self):
        self.trial(), self.trial()
        self.go_live()
        response = self.create(status="draft")
        self.assertEqual(response.status_code, 200, response.data)

    def test_publishing_a_draft_is_checked(self):
        self.trial(), self.trial()
        draft = self.trial(status=Recruitment.Status.DRAFT)
        self.go_live()
        self.assert_plan_limit(
            self.set_status(draft, "active"), K.ORG_ACTIVE_TRIALS, limit=2, used=2
        )
        draft.refresh_from_db()
        self.assertEqual(draft.status, Recruitment.Status.DRAFT)
        self.assertIsNone(draft.published_at)

    def test_reopening_a_closed_one_is_checked(self):
        first, _ = self.trial(), self.trial()
        closed = self.trial(status=Recruitment.Status.CLOSED)
        self.go_live()
        self.assert_plan_limit(
            self.set_status(closed, "active"), K.ORG_ACTIVE_TRIALS, limit=2, used=2
        )
        # Closing one makes the room the sentence promises.
        self.assertEqual(self.set_status(first, "closed").status_code, 200)
        self.assertEqual(self.set_status(closed, "active").status_code, 200)

    def test_closing_and_cancelling_are_never_checked(self):
        rows = [self.trial() for _ in range(4)]
        self.go_live()
        self.assertEqual(self.set_status(rows[0], "closed").status_code, 200)
        self.assertEqual(self.set_status(rows[1], "cancelled").status_code, 200)

    def test_editing_one_that_is_on_is_never_checked(self):
        rows = [self.trial(title=f"T{index}") for index in range(4)]
        self.go_live()
        response = self.client.patch(
            f"/recruitments/{rows[0].id}/update",
            {
                "title": "Renamed",
                "short_description": "x",
                "recruitment_type": "open_trial",
                "sport_id": str(self.football.id),
                "positions": [],
                "sessions": [{"date": "2030-06-15"}],
                # Not a way in: an update has never been able to change it.
                "status": "active",
            },
            format="json",
            **self._org_headers(self.owner),
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_over_the_limit_keeps_every_trial(self):
        for _ in range(4):
            self.trial()
        self.go_live()
        self.assert_plan_limit(self.create(), K.ORG_ACTIVE_TRIALS, limit=2, used=4)
        self.assertEqual(self.live_count(), 4)

    def test_a_grant_has_no_limit(self):
        for _ in range(4):
            self.trial()
        self.go_live()
        self.grant(self.org, "club_pro")
        self.assertEqual(self.create().status_code, 200)

    def test_plans_off_is_unchanged(self):
        for _ in range(4):
            self.trial()
        closed = self.trial(status=Recruitment.Status.CLOSED)
        self.assertEqual(self.create().status_code, 200)
        self.assertEqual(self.set_status(closed, "active").status_code, 200)

    def test_an_invalid_transition_still_says_so_first(self):
        self.trial(), self.trial()
        cancelled = self.trial(status=Recruitment.Status.CANCELLED)
        self.go_live()
        response = self.set_status(cancelled, "active")
        self.assertEqual(response.status_code, 400, response.data)


class EndedTrialUpdateTests(RecruitmentTestBase):
    """An ended ACTIVE trial whose new dates put it back on is checked."""

    def setUp(self):
        super().setUp()
        self.live = [self.trial(title="Live 1"), self.trial(title="Live 2")]
        self.ended = self.trial(day=PAST, title="Ended")
        self.assertTrue(self.ended.is_trial_over)

    def update(self, row, day, title=None):
        session = row.sessions.get()
        return self.client.patch(
            f"/recruitments/{row.id}/update",
            {
                "title": title or row.title,
                "short_description": "x",
                "recruitment_type": "open_trial",
                "sport_id": str(self.football.id),
                "positions": [],
                "sessions": [{"id": str(session.id), "date": day.isoformat()}],
            },
            format="json",
            **self._org_headers(self.owner),
        )

    def spy(self):
        return mock.patch.object(
            RecruitmentService, "_require_active_room",
            wraps=RecruitmentService._require_active_room,
        )

    def test_putting_an_ended_one_back_on_is_refused_and_rolled_back(self):
        before = (self.ended.event_date, self.ended.trial_end_date)
        self.go_live()

        self.assert_plan_limit(
            self.update(self.ended, FUTURE, title="Moved"),
            K.ORG_ACTIVE_TRIALS, limit=2, used=2,
        )

        self.ended.refresh_from_db()
        self.assertEqual(
            (self.ended.event_date, self.ended.trial_end_date), before
        )
        self.assertEqual(self.ended.title, "Ended")
        self.assertEqual(self.ended.sessions.get().date, PAST)
        self.assertTrue(self.ended.is_trial_over)

    def test_a_grant_has_room(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        response = self.update(self.ended, FUTURE)
        self.assertEqual(response.status_code, 200, response.data)
        self.ended.refresh_from_db()
        self.assertFalse(self.ended.is_trial_over)

    def test_plans_off_is_unchanged(self):
        response = self.update(self.ended, FUTURE)
        self.assertEqual(response.status_code, 200, response.data)
        self.ended.refresh_from_db()
        self.assertFalse(self.ended.is_trial_over)

    def test_editing_an_ended_one_that_stays_ended_is_not_checked(self):
        self.go_live()
        with self.spy() as check:
            response = self.update(self.ended, PAST, title="Renamed")
        self.assertEqual(response.status_code, 200, response.data)
        check.assert_not_called()
        self.ended.refresh_from_db()
        self.assertEqual(self.ended.title, "Renamed")

    def test_moving_a_live_one_further_out_is_not_checked(self):
        self.go_live()
        with self.spy() as check:
            response = self.update(
                self.live[0], FUTURE + datetime.timedelta(days=30)
            )
        self.assertEqual(response.status_code, 200, response.data)
        check.assert_not_called()


class ApplicantToolTests(RecruitmentTestBase):

    def setUp(self):
        super().setUp()
        self.row = self.trial()
        self.applications = [
            RecruitmentApplication.objects.create(
                recruitment=self.row, applicant=player,
                shared_name=player.username, shared_phone="9999999999",
            )
            for player in (self.p1, self.p2)
        ]

    def export(self, user=None):
        return self.client.get(
            f"/recruitments/{self.row.id}/applications/export", {"scope": "all"},
            **self._org_headers(user or self.owner),
        )

    def message(self, applications):
        return self.client.post(
            f"/recruitments/{self.row.id}/applications/message",
            {"application_ids": [str(a.id) for a in applications], "body": "Hello"},
            format="json",
            **self._org_headers(self.owner),
        )

    def announce(self):
        return self.client.post(
            f"/recruitments/{self.row.id}/announcements",
            {
                "title": "Venue moved", "body": "Gate 3.",
                "audience": RecruitmentAnnouncement.Audience.ALL_APPLICANTS,
            },
            format="json",
            **self._org_headers(self.owner),
        )

    # ---- download ----

    def test_the_download_is_a_plan_feature(self):
        self.assertEqual(self.export().status_code, 200)

        self.go_live()
        response = self.export()
        self.assert_plan_required(response, K.ORG_APPLICANT_EXPORT)
        self.assertEqual(
            response.data["message"],
            "Downloading the applicant list isn't included in your plan.",
        )

        self.grant(self.org, "club_pro")
        self.assertEqual(self.export().status_code, 200)

    def test_the_members_own_permission_comes_first(self):
        self.go_live()
        response = self.export(user=self.coach)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.data["message"], "Only owners can download applicants."
        )

    # ---- messages ----

    def test_messaging_several_is_a_plan_feature(self):
        self.assertEqual(self.message(self.applications).status_code, 200)
        sent = AnnouncementDelivery.objects.count()

        self.go_live()
        response = self.message(self.applications)
        self.assert_plan_required(response, K.ORG_BULK_MESSAGES)
        self.assertEqual(AnnouncementDelivery.objects.count(), sent)

        self.grant(self.org, "club_pro")
        self.assertEqual(self.message(self.applications).status_code, 200)

    def test_one_at_a_time_is_always_allowed(self):
        self.go_live()
        response = self.message(self.applications[:1])
        self.assertEqual(response.status_code, 200, response.data)

    def test_an_announcement_is_never_gated(self):
        self.go_live()
        response = self.announce()
        self.assertIn(response.status_code, (200, 201), response.data)
        self.assertEqual(RecruitmentAnnouncement.objects.count(), 1)


class AnalyticsTests(RecruitmentTestBase):

    def dashboard(self, **params):
        response = self.client.get(
            "/organizations/dashboard", params, **self._org_headers(self.owner)
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_free_asked_for_90_gets_7(self):
        self.go_live()
        data = self.dashboard(range=90)
        self.assertEqual(data["range"], 7)
        self.assertEqual(data["range_limit"]["max_days"], 7)
        self.assertEqual(data["range_limit"]["upgrade"]["plan_key"], "club_pro")
        self.assertEqual(data["range_limit"]["upgrade"]["value"], 90)
        # The default range is 30, so it is clamped too.
        self.assertEqual(self.dashboard()["range"], 7)

    def test_pro_gets_90(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        data = self.dashboard(range=90)
        self.assertEqual(data["range"], 90)
        self.assertEqual(data["range_limit"], {"max_days": 90, "upgrade": None})
        self.assertEqual(self.dashboard(range=30)["range"], 30)

    def test_plans_off_is_unchanged(self):
        for asked in (7, 30, 90):
            data = self.dashboard(range=asked)
            self.assertEqual(data["range"], asked)
            self.assertEqual(data["range_limit"], {"max_days": 90, "upgrade": None})
        self.assertEqual(self.dashboard()["range"], 30)
        self.assertEqual(self.dashboard(range="junk")["range"], 30)

    def test_a_number_between_the_ranges_takes_the_one_below(self):
        self.go_live()
        self.set_value("club_free", K.ORG_ANALYTICS_DAYS, limit=45)
        self.assertEqual(self.dashboard(range=90)["range"], 30)

    def test_less_than_the_shortest_still_reads(self):
        self.go_live()
        self.set_value("club_free", K.ORG_ANALYTICS_DAYS, limit=0)
        data = self.dashboard(range=90)
        self.assertEqual((data["range"], data["range_limit"]["max_days"]), (7, 7))

    def test_no_limit_reads_everything(self):
        self.go_live()
        self.set_value("club_free", K.ORG_ANALYTICS_DAYS, limit=None)
        self.assertEqual(self.dashboard(range=90)["range"], 90)
