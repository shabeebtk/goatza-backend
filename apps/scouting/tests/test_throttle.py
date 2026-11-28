"""
The scouting write throttle: ``scouting_writes`` (120/hour per user) on every
POST / PATCH under /scouting/; reads are never counted.

The rate is lowered to 2/hour here so the test doesn't send 121 requests.
Every request counts, a refused one included (a 404 remove still spends one).
"""

import uuid
from unittest.mock import patch

from django.conf import settings

from apps.scouting.tests.base import ScoutingTestBase
from apps.scouting.throttles import ScoutingWriteThrottle

LOW_RATE = {"scouting_writes": "2/hour"}


class ScoutingWriteThrottleTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        patcher = patch.object(ScoutingWriteThrottle, "THROTTLE_RATES", LOW_RATE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def remove_missing(self, user=None):
        return self.post(user or self.scout, f"entries/{uuid.uuid4()}/remove")

    def test_the_scope_is_configured_at_120_an_hour(self):
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["scouting_writes"],
            "120/hour",
        )

    def test_writes_past_the_rate_are_429_throttled(self):
        self.assertEqual(self.add(self.p1).status_code, 201)
        self.assertEqual(self.remove_missing().status_code, 404)

        response = self.add(self.p2)

        self.assertEqual(response.status_code, 429, response.data)
        self.assertEqual(response.data["data"]["code"], "throttled")
        self.assertIn("retry_after", response.data["data"])

    def test_patch_counts_too(self):
        self.pro()
        entry = self.entry(self.p1)
        self.assertEqual(self.edit(entry, {"rating": 3}).status_code, 200)
        self.assertEqual(self.edit(entry, {"rating": 4}).status_code, 200)

        self.assertEqual(self.edit(entry, {"rating": 5}).status_code, 429)

    def test_reads_are_never_counted(self):
        for _ in range(4):
            self.assertEqual(self.get(self.scout, "overview").status_code, 200)

        self.assertEqual(self.add(self.p1).status_code, 201)
        self.assertEqual(self.add(self.p2).status_code, 201)
        self.assertEqual(self.add(self.p3).status_code, 429)
        # Still readable once writes are spent.
        self.assertEqual(self.get(self.scout, "overview").status_code, 200)

    def test_the_bucket_is_per_user(self):
        self.remove_missing()
        self.remove_missing()
        self.assertEqual(self.remove_missing().status_code, 429)

        self.assertEqual(self.add(self.p1, user=self.coach).status_code, 201)
