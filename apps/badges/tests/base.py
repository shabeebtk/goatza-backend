"""
Shared fixtures for the badge tests: the training fixtures (real views and
services, only the clock mocked) plus Goatza's seeded badges.
"""

import datetime
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from apps.badges.models import Badge, BadgeTier, UserBadge
from apps.training.models import TrainingSession
from apps.training.tests.base import TrainingTestBase

BADGES = "/badges"


class BadgesTestBase(TrainingTestBase):

    def setUp(self):
        super().setUp()
        call_command("seed_badges", stdout=StringIO())

    # ---- badges ----

    def make_badge(self, key, counter, tiers, *, param="", sports=(), name=None, order=0,
                   unit="things", unit_singular="thing", is_active=True):
        badge = Badge.objects.create(
            key=key, name=name or key.replace("_", " ").title(), description="Counts things",
            icon="mdi:star", unit=unit, unit_singular=unit_singular, counter=counter,
            param=param, order=order, is_active=is_active,
        )
        if sports:
            badge.sports.set(sports)
        for tier, threshold in tiers.items():
            BadgeTier.objects.create(badge=badge, tier=tier, threshold=threshold)
        return badge

    def row(self, key, user=None):
        return UserBadge.objects.filter(user=user or self.player, badge__key=key).first()

    def earned_keys(self, user=None):
        return set(
            UserBadge.objects.filter(user=user or self.player).values_list("badge__key", flat=True)
        )

    # ---- sessions straight into the table (for counters on hand-made data) ----

    def quick_session(self, minutes=30, *, user=None, deleted=False, local_date=None, pb_count=0):
        """A bare session row (no exercises) through the model, for the counters."""
        import uuid

        started = timezone.now() - datetime.timedelta(hours=2)
        session = TrainingSession(
            user=user or self.player, client_id=uuid.uuid4(), name="Quick",
            started_at=started, ended_at=started + datetime.timedelta(minutes=minutes),
            duration_seconds=minutes * 60, local_date=local_date or self.today,
            timezone="Asia/Kolkata", is_deleted=deleted, pb_count=pb_count,
        )
        session.save()
        return session

    def squat_sets(self, n=1):
        return [(self.squats, [{"reps": 10}] * n)]

    def me(self):
        response = self.client.get(f"{BADGES}/me")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def view_of(self, payload, key):
        return next(badge for badge in payload["badges"] if badge["key"] == key)
