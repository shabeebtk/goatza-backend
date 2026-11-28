"""Highlights: the two checks, and the held clip that publishes itself later."""

from unittest.mock import patch

from apps.billing.catalog import FeatureKey as K
from apps.billing.tests.base import PlansMixin
from apps.highlights.models import Highlight
from apps.highlights.services.highlight_services import HighlightService
from apps.media.constants import PUBLISH_REJECTED
from apps.media.models import PendingPublication
from apps.media.services.media_job_service import MediaJobService
from apps.media.tests import PROCESSING, READY, MediaTestCase
from apps.notifications.models import Notification

PLAN_SENTENCE = "Your plan includes 10 highlights. Delete one to add another."


class HighlightLimitTests(PlansMixin, MediaTestCase):

    def job(self, **fields):
        fields.setdefault("status", READY)
        fields.setdefault("duration", 30)
        return self._job(purpose="highlights", upload_type="posts", **fields)

    def create(self, job=None):
        return self.client.post(
            "/highlights/create",
            {"media_job_id": str((job or self.job()).id), "title": "worldie"},
            format="json",
        )

    def fill(self, count, user=None):
        Highlight.objects.bulk_create([
            Highlight(
                user=user or self.author,
                file_url="https://media.goatza.test/x.mp4",
                public_id=f"x{index}",
                order=index,
            )
            for index in range(count)
        ])

    # ---- plans off ----

    def test_plans_off_is_todays_ten_with_todays_sentence(self):
        self.fill(9)
        self.assertEqual(self.create().status_code, 201)

        response = self.create()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            response.data["message"],
            "You already have 10 highlights. Delete one to add another.",
        )
        self.assertNotIn("code", response.data["data"])

    def test_plans_off_a_held_clip_is_refused_up_front_the_same_way(self):
        self.fill(10)
        response = self.create(self.job(status=PROCESSING))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            response.data["message"],
            "You already have 10 highlights. Delete one to add another.",
        )
        self.assertFalse(PendingPublication.objects.exists())

    # ---- live ----

    def test_free_is_refused_by_its_plan(self):
        self.fill(10)
        self.go_live()
        data = self.assert_plan_limit(
            self.create(), K.PERSON_HIGHLIGHTS, limit=10, used=10,
            plan="player_free", upgrade="player_pro", message=PLAN_SENTENCE,
        )
        self.assertEqual(data["audience"], "person")
        self.assertEqual(data["upgrade"]["value"], 30)
        self.assertEqual(Highlight.objects.count(), 10)

    def test_free_is_refused_before_a_clip_is_held(self):
        self.fill(10)
        self.go_live()
        self.assert_plan_limit(
            self.create(self.job(status=PROCESSING)), K.PERSON_HIGHLIGHTS,
            limit=10, used=10, plan="player_free", upgrade="player_pro",
        )
        self.assertFalse(PendingPublication.objects.exists())

    def test_the_check_counts_for_itself_not_through_the_meter(self):
        # usage.used_by is display only (and answers by role); the limit is
        # counted inside HighlightService and still refuses at its number.
        self.fill(10)
        self.go_live()
        with patch(
            "apps.billing.usage.used_by",
            side_effect=AssertionError("used_by is display only"),
        ):
            response = self.create()
        self.assert_plan_limit(
            response, K.PERSON_HIGHLIGHTS, limit=10, used=10,
            plan="player_free", upgrade="player_pro", message=PLAN_SENTENCE,
        )
        self.assertEqual(Highlight.objects.count(), 10)

    def test_pro_goes_to_thirty_where_the_ceiling_answers(self):
        self.fill(29)
        self.go_live()
        self.grant(self.author, "player_pro")
        self.assertEqual(self.create().status_code, 201)

        response = self.create()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            response.data["message"],
            "You already have 30 highlights. Delete one to add another.",
        )

    def test_the_ceiling_holds_whatever_a_plan_says(self):
        self.go_live()
        self.set_value("player_free", K.PERSON_HIGHLIGHTS, limit=None)
        with patch.object(HighlightService, "HARD_MAX_HIGHLIGHTS", 2):
            self.fill(2)
            response = self.create()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("You already have 2 highlights.", response.data["message"])

    def test_going_back_to_free_keeps_every_clip(self):
        self.fill(20)
        self.go_live()
        self.assert_plan_limit(
            self.create(), K.PERSON_HIGHLIGHTS, limit=10, used=20,
            plan="player_free", upgrade="player_pro",
        )
        self.assertEqual(
            Highlight.objects.filter(user=self.author, is_deleted=False).count(), 20
        )

    # ---- the held clip ----

    def test_a_held_clip_fails_with_the_plans_sentence_and_nothing_crashes(self):
        self.fill(9)
        self.go_live()
        job = self.job(status=PROCESSING)
        self.assertEqual(self.create(job).status_code, 202)
        publication = PendingPublication.objects.get()

        # The rail fills while the worker converts.
        self.fill(1)
        self._make_ready(job, duration=30)
        with self.assertNoLogs(
            "apps.media.services.publication_service", level="ERROR"
        ):
            MediaJobService.finish(job)

        publication.refresh_from_db()
        self.assertEqual(publication.status, PendingPublication.Status.FAILED)
        self.assertEqual(publication.error_code, PUBLISH_REJECTED)
        self.assertEqual(publication.error_message, PLAN_SENTENCE)
        self.assertEqual(Highlight.objects.count(), 10)
        self.assertTrue(
            Notification.objects.filter(
                type=Notification.Type.PUBLICATION_FAILED
            ).exists()
        )

    def test_a_held_clip_with_room_still_publishes(self):
        self.go_live()
        job = self.job(status=PROCESSING)
        self.assertEqual(self.create(job).status_code, 202)
        self._make_ready(job, duration=30)
        MediaJobService.finish(job)
        self.assertEqual(
            PendingPublication.objects.get().status,
            PendingPublication.Status.PUBLISHED,
        )
