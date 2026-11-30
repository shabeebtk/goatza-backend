"""
Impressions and taps (POST /boosts/events) and the results they make
(GET /boosts/<id> stats).
"""

import json
import uuid
from datetime import timedelta

from django.utils import timezone

from apps.boosts.days import boost_day
from apps.boosts.models import BoostView
from apps.boosts.services import boost_service, event_service
from apps.boosts.tests.base import BoostsTestBase
from apps.recruitments.models import RecruitmentApplication


def body(response):
    return json.loads(json.dumps(response.data, default=str))


class EventsTestBase(BoostsTestBase):

    def setUp(self):
        super().setUp()
        self.boost = self.start("post", self.post(self.p2, "Match day"))

    def send(self, user, *events, org=None):
        return self.api(user, "post", "events", {"events": list(events)}, org=org)

    def event(self, kind="impression", boost=None, surface="feed"):
        return {"boost_id": str((boost or self.boost).pk), "surface": surface, "kind": kind}

    def rows(self, boost=None):
        return BoostView.objects.filter(boost=boost or self.boost)


class EventTests(EventsTestBase):

    def test_an_impression_is_one_row_per_viewer_per_day(self):
        response = self.send(self.p1, self.event(), self.event())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["accepted"], 2)
        self.send(self.p1, self.event())
        row = self.rows().get()
        self.assertEqual(row.viewer_key, f"u:{self.p1.pk}")
        self.assertEqual(row.day, boost_day())
        self.assertFalse(row.tapped)
        self.assertIsNone(row.tapped_at)

    def test_a_tap_marks_the_days_row_and_keeps_the_first_taps_time(self):
        self.send(self.p1, self.event())
        self.send(self.p1, self.event("tap"))
        row = self.rows().get()
        self.assertTrue(row.tapped)
        first = row.tapped_at
        self.assertIsNotNone(first)
        self.send(self.p1, self.event("tap"))
        row.refresh_from_db()
        self.assertEqual(row.tapped_at, first)

    def test_a_tap_with_no_impression_yet_is_both(self):
        self.send(self.p1, self.event("tap"))
        row = self.rows().get()
        self.assertTrue(row.tapped)

    def test_a_new_day_is_a_new_row(self):
        tomorrow = timezone.now() + timedelta(days=1)
        event_service.record(self.actor(self.p1), [self.event()])
        event_service.record(self.actor(self.p1), [self.event()], now=tomorrow)
        self.assertEqual(self.rows().count(), 2)

    def test_an_org_viewer_is_its_own_key(self):
        self.send(self.owner, self.event(), org=self.org)
        self.assertEqual(self.rows().get().viewer_key, f"o:{self.org.pk}")

    def test_the_owners_own_events_are_ignored(self):
        response = self.send(self.p2, self.event(), self.event("tap"))
        self.assertEqual(response.data["data"]["accepted"], 0)
        self.assertFalse(self.rows().exists())

    def test_an_org_boosts_members_acting_as_the_org_are_ignored(self):
        club_boost = self.start("page", self.org)
        response = self.send(self.owner, self.event(boost=club_boost), org=self.org)
        self.assertEqual(response.data["data"]["accepted"], 0)

    def test_unknown_ended_and_malformed_events_are_dropped(self):
        ended = self.start("post", self.post(self.p3, "Old"))
        boost_service.cancel(self.actor(self.p3), ended.pk)
        response = self.send(
            self.p1,
            {"boost_id": str(uuid.uuid4()), "surface": "feed", "kind": "impression"},
            {"boost_id": "not-a-uuid", "surface": "feed", "kind": "impression"},
            {"boost_id": str(self.boost.pk), "surface": "feed", "kind": "like"},
            self.event(boost=ended),
            "nonsense",
            self.event(),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["accepted"], 1)
        self.assertEqual(BoostView.objects.count(), 1)

    def test_at_most_twenty_events_a_call(self):
        response = self.send(self.p1, *[self.event()] * 21)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid")
        self.assertEqual(self.send(self.p1, *[self.event()] * 20).status_code, 200)

    def test_the_events_must_be_a_list(self):
        response = self.api(self.p1, "post", "events", {"events": {"kind": "tap"}})
        self.assertEqual(response.status_code, 400)

    def test_signed_in_only(self):
        self.client.force_authenticate(user=None)
        response = self.client.post("/boosts/events", {"events": []}, format="json")
        self.assertIn(response.status_code, (401, 403))


class StatsTests(EventsTestBase):

    def detail(self, boost, user=None, org=None):
        response = self.api(user or self.p2, "get", str(boost.pk), org=org)
        self.assertEqual(response.status_code, 200, response.data)
        return body(response)["data"]

    def test_impressions_reach_taps_and_daily(self):
        tomorrow = timezone.now() + timedelta(days=1)
        event_service.record(self.actor(self.p1), [self.event()])
        event_service.record(self.actor(self.p1), [self.event("tap")], now=tomorrow)
        event_service.record(self.actor(self.p3), [self.event()])
        stats = self.detail(self.boost)["stats"]
        self.assertEqual(stats["impressions"], 3)
        self.assertEqual(stats["reach"], 2)
        self.assertEqual(stats["taps"], 1)
        self.assertIsNone(stats["applications_from_taps"])
        self.assertEqual(
            stats["daily"],
            [
                {"date": str(boost_day()), "impressions": 2, "taps": 0},
                {"date": str(boost_day(tomorrow)), "impressions": 1, "taps": 1},
            ],
        )

    def test_applications_from_taps_counts_a_tap_before_applying(self):
        trial = self.trial()
        boost = self.start("trial", trial)
        tap = {"boost_id": str(boost.pk), "surface": "discover", "kind": "tap"}
        now = timezone.now()

        # Tapped, then applied: counted.
        event_service.record(self.actor(self.p1), [tap], now=now - timedelta(hours=1))
        self.apply(trial, self.p1)
        # Applied, then tapped: not counted.
        application = self.apply(trial, self.p2)
        RecruitmentApplication.objects.filter(pk=application.pk).update(
            applied_at=now - timedelta(hours=3)
        )
        event_service.record(self.actor(self.p2), [tap], now=now - timedelta(hours=2))
        # Applied without a tap: not counted.
        self.apply(trial, self.p3)

        stats = self.detail(boost, self.owner, org=self.org)["stats"]
        self.assertEqual(stats["applications_from_taps"], 1)
        self.assertEqual(stats["taps"], 2)
        self.assertEqual(stats["pushes_sent"], boost.pushes_sent)

    def test_another_accounts_boost_is_not_found(self):
        response = self.api(self.p1, "get", str(self.boost.pk))
        self.assertEqual(response.status_code, 404)
