"""
Shared fixtures for the training tests. Real views and services throughout;
only R2 and the clock are ever mocked.
"""

import datetime
import uuid
from io import StringIO

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.billing.tests.base import PlansMixin
from apps.organization.models import Organization, OrganizationMember, OrganizationProfile
from apps.sports.models import Sport, UserSport
from apps.squads.tests.base import MEDIA, make_user
from apps.training import catalog
from apps.training.models import (
    Exercise,
    RoutineItem,
    TrainingCategory,
    TrainingRoutine,
    TrainingSettings,
)

BASE = "/training"


def session_url(session_id=None, suffix=""):
    if session_id is None:
        return f"{BASE}/sessions"
    return f"{BASE}/sessions/{session_id}{suffix}"


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MEDIA_PUBLIC_BASE_URL=MEDIA,
    FRONTEND_BASE_URL="https://goatza.test",
)
class TrainingTestBase(PlansMixin, APITestCase):

    def setUp(self):
        super().setUp()
        self.football = Sport.objects.create(name="Football", icon_name="mdi:soccer")
        self.cricket = Sport.objects.create(name="Cricket", icon_name="mdi:cricket")
        call_command("seed_training_catalog", stdout=StringIO())

        self.player = self.make_player("asha")
        self.ball_mastery = TrainingCategory.objects.get(key="ball_mastery")
        self.strength = TrainingCategory.objects.get(key="strength")
        self.speed = TrainingCategory.objects.get(key="speed_agility")
        self.shooting = TrainingCategory.objects.get(key="shooting")

        self.toe_taps = self.library("toe-taps", "Toe taps", self.ball_mastery,
                                     catalog_measure="count_in_time", sports=[self.football],
                                     default_seconds=30)
        self.squats = self.library("squats", "Squats", self.strength, catalog_measure="reps",
                                   default_reps=12)
        self.goblet = self.library("goblet", "Goblet squat", self.strength,
                                   catalog_measure="weight_reps", default_reps=8)
        self.sprint = self.library("sprint", "Sprint", self.speed,
                                   catalog_measure="distance_time", default_distance_m=20)
        self.shots = self.library("shots", "Shots on target", self.shooting,
                                  catalog_measure="made_attempts", sports=[self.football],
                                  default_attempts=10)
        self.pro_drill = self.library("pro-drill", "Pro drill", self.ball_mastery,
                                      catalog_measure="reps", access=catalog.PRO,
                                      sports=[self.football], default_reps=10,
                                      steps=["One", "Two"], cues=["Look up"])

        self.today = timezone.localdate()
        self.auth(self.player)

    # ---- people ----

    def make_player(self, username, *, sport=None, **fields):
        user = make_user(username, **fields)
        UserSport.objects.create(user=user, sport=sport or self.football, is_primary=True)
        return user

    def make_org(self, owner, username="fc_test"):
        org = Organization.objects.create(name="FC Test", username=username, type="club")
        OrganizationProfile.objects.get_or_create(organization=org)
        member = OrganizationMember.objects.create(
            organization=org, user=owner, role=OrganizationMember.Role.OWNER
        )
        return org, member

    def auth(self, user, org=None):
        self.client.force_authenticate(user)
        if org is not None:
            self.client.credentials(HTTP_X_ACTOR_TYPE="organization", HTTP_X_ACTOR_ID=str(org.id))
        else:
            self.client.credentials()

    # ---- library ----

    def library(self, slug, name, category, *, catalog_measure, sports=(), access=catalog.FREE,
                published=True, **fields):
        for field in catalog.required_targets(catalog_measure):
            fields.setdefault(f"default_{field}", catalog.FALLBACK_TARGETS[field])
        exercise = Exercise(
            slug=slug, name=name, category=category, measure=catalog_measure,
            level="beginner", access=access, is_published=published, **fields,
        )
        exercise.save()
        if sports:
            exercise.sports.set(sports)
        return exercise

    def official_routine(self, slug, name, exercises, *, access=catalog.FREE, sports=()):
        routine = TrainingRoutine(slug=slug, name=name, access=access, is_published=True,
                                  level="beginner")
        routine.save()
        if sports:
            routine.sports.set(sports)
        for order, exercise in enumerate(exercises):
            RoutineItem.objects.create(
                routine=routine, exercise=exercise, order=order, sets=3,
                reps=10 if "reps" in catalog.required_targets(exercise.measure) else None,
                seconds=30 if "seconds" in catalog.required_targets(exercise.measure) else None,
                distance_m=20 if "distance_m" in catalog.required_targets(exercise.measure) else None,
                attempts=10 if "attempts" in catalog.required_targets(exercise.measure) else None,
            )
        return routine

    # ---- sessions ----

    def session_body(self, exercises, *, client_id=None, local_date=None, started_at=None,
                     minutes=30, **extra):
        started_at = started_at or (timezone.now() - datetime.timedelta(minutes=minutes + 5))
        ended_at = started_at + datetime.timedelta(minutes=minutes)
        body = {
            "client_id": str(client_id or uuid.uuid4()),
            "source": "live",
            "started_at": started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "duration_seconds": minutes * 60,
            "local_date": (local_date or self.today).isoformat(),
            "timezone": "Asia/Kolkata",
            "exercises": [
                {"exercise_id": str(exercise.id), "sets": sets}
                for exercise, sets in exercises
            ],
        }
        body.update(extra)
        return body

    def log(self, exercises, *, user=None, **kwargs):
        """POST a session through the real view; returns the response."""
        if user is not None:
            self.auth(user)
        return self.client.post(session_url(), self.session_body(exercises, **kwargs), format="json")

    def logged(self, exercises, **kwargs):
        response = self.log(exercises, **kwargs)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["data"]

    def settings_for(self, user=None, **values):
        settings, _ = TrainingSettings.objects.get_or_create(user=user or self.player)
        for key, value in values.items():
            setattr(settings, key, value)
        settings.save()
        return settings

    # ---- answers ----

    def assert_error(self, response, status, code, field=None):
        self.assertEqual(response.status_code, status, response.data)
        data = response.data["data"]
        self.assertEqual(data["code"], code, data)
        if field is not None:
            self.assertIn(field, data["errors"], data)


def make_coach(username):
    return make_user(username, role=User.Role.COACH)
