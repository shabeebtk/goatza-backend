"""
Trial alerts (Pro Phase 3A, Stage 2): PlayerContextSelector.build_many, the
TrialMatchService rule chain, the first-publish trigger, the matching task,
the evening digest, the settings endpoint and the two notification types.
"""

import os
import uuid
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User, UserProfile
from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.connections.models import Follow
from apps.legal.testing import accept_current_terms
from apps.moderation.models import Block
from apps.notifications.models import Notification
from apps.notifications.services.grouping_service import (
    NotificationGroupingService,
)
from apps.notifications.services.notification_service import (
    NotificationService,
    build_notification_payload,
)
from apps.organization.models import (
    Organization,
    OrganizationMember,
    OrganizationProfile,
)
from apps.recruitments.models import (
    Recruitment,
    RecruitmentAgeCategory,
    RecruitmentApplication,
    RecruitmentPosition,
    TrialAlert,
    TrialAlertSettings,
    TrialSession,
)
from apps.recruitments.selectors.player_context_selectors import (
    PlayerContextSelector,
)
from apps.recruitments.services.recruitment_service import RecruitmentService
from apps.recruitments.services.trial_alert_service import (
    INSTANT_DAILY_CAP,
    TrialAlertService,
    alert_day,
)
from apps.recruitments.services.trial_match_service import (
    REFUSED_DEADLINE,
    REFUSED_NOT_ACTIVE,
    REFUSED_PRIVATE,
    REFUSED_TRIAL_OVER,
    TrialMatchService,
    refusal_reason,
)
from apps.recruitments.tasks import match_trial_alerts
from apps.sports.models import Sport, SportPosition, UserSport, UserSportPosition
from core.actor import Actor
from services.geo import haversine

KOCHI = (9.9312, 76.2673)
NEAR = (9.9700, 76.2800)           # ~4.5 km from KOCHI
MID = (10.1500, 76.3900)           # ~28 km
THRISSUR = (10.5276, 76.2144)      # ~66 km
BANGALORE = (12.9716, 77.5946)     # ~360 km
TRIAL_DAY = date(2030, 7, 12)

FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def km(point):
    return haversine.distance_between(*point, *KOCHI)


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class _AlertTestCase(PlansMixin, APITestCase):
    """A club in Kochi, its sport and positions, and factories for players
    and trials. Has no tests of its own."""

    def setUp(self):
        super().setUp()
        self.sport = Sport.objects.create(name="Alertball", icon_name="mdi:soccer")
        self.cricket = Sport.objects.create(
            name="Alertcricket", icon_name="mdi:cricket"
        )
        self.striker = SportPosition.objects.create(sport=self.sport, name="Striker")
        self.keeper = SportPosition.objects.create(
            sport=self.sport, name="Goalkeeper"
        )
        self.bowler = SportPosition.objects.create(sport=self.cricket, name="Bowler")

        self.owner = self._user(
            "alert_owner", role=User.Role.ORG_USER, at=None, sport=None, api=True
        )
        self.org = Organization.objects.create(
            name="Kochi FC", username="kochifc_alerts",
            type=Organization.Type.CLUB,
        )
        OrganizationProfile.objects.create(organization=self.org)
        self.member = OrganizationMember.objects.create(
            organization=self.org, user=self.owner,
            role=OrganizationMember.Role.OWNER,
        )
        self.org_actor = Actor(
            actor_type="organization",
            organization=self.org,
            organization_member=self.member,
        )

    # ---- factories ----

    def _user(self, username, *, role=User.Role.PLAYER, at=NEAR,
              sport="primary", positions=(), birth_year=None, gender="",
              profile=True, api=False):
        user = User.objects.create_user(
            email=f"{username}@example.com", password="pass1234",
            username=username, role=role,
        )
        if api:
            accept_current_terms(user)
        if profile:
            latitude, longitude = at if at else (None, None)
            UserProfile.objects.create(
                user=user, name=username.replace("_", " ").title(),
                latitude=latitude, longitude=longitude,
                birthdate=date(birth_year, 6, 1) if birth_year else None,
                gender=gender,
            )
        if sport:
            UserSport.objects.create(
                user=user, sport=self.sport, is_primary=(sport == "primary")
            )
        for index, position in enumerate(positions):
            UserSportPosition.objects.create(
                user=user, sport=position.sport, position=position,
                is_primary=(index == 0),
            )
        return user

    def _trial(self, *, positions=(), categories=(), at=KOCHI, day=TRIAL_DAY,
               organization=None, **overrides):
        now = timezone.now()
        latitude, longitude = at if at else (None, None)
        data = dict(
            organization=organization or self.org,
            sport=self.sport,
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
        for index, category in enumerate(categories):
            RecruitmentAgeCategory.objects.create(
                recruitment=trial, display_order=index, **category
            )
        trial.refresh_from_db()
        return trial

    def _find(self, trial, **kwargs):
        return TrialMatchService.find(trial, timezone.now(), **kwargs)

    def _ids(self, matches):
        return {match.user_id for match in matches}

    def _apply(self, trial, user):
        return RecruitmentApplication.objects.create(
            recruitment=trial, applicant=user, shared_name=user.username,
            shared_phone="9999999999", status="applied",
        )

    def _pro(self, user):
        self.go_live()
        self.grant(user, "player_pro")
        user.refresh_from_db()
        self.assertTrue(user.is_pro)


# =====================================================================
# Part B — build_many
# =====================================================================

class BuildManyTests(_AlertTestCase):

    def test_build_many_equals_resolve_for_varied_users(self):
        other_org = Organization.objects.create(
            name="Other FC", username="otherfc_alerts",
            type=Organization.Type.CLUB,
        )
        full = self._user(
            "full_profile", positions=(self.striker, self.keeper),
            birth_year=2008, gender="male",
        )
        UserSport.objects.create(user=full, sport=self.cricket)
        Follow.objects.create(follower_user=full, following_org=self.org)
        Follow.objects.create(follower_user=full, following_org=other_org)

        no_profile = self._user("no_profile", profile=False, sport=None)

        half_located = self._user("half_located", at=None, sport="other")
        UserProfile.objects.filter(user=half_located).update(latitude=10.0)

        two_sports = self._user("two_sports", sport="other", gender="female")
        UserSport.objects.create(user=two_sports, sport=self.cricket)
        # A PERSON follow is not an org follow.
        Follow.objects.create(follower_user=two_sports, following_user=full)

        empty = self._user("empty", at=None, sport=None)

        users = [full, no_profile, half_located, two_sports, empty]
        contexts = PlayerContextSelector.build_many([u.id for u in users])

        self.assertEqual(len(contexts), 5)
        for user in users:
            fresh = User.objects.get(pk=user.pk)
            expected = PlayerContextSelector.resolve(
                Actor(actor_type="user", user=fresh)
            )
            self.assertEqual(contexts[user.id], expected, user.username)

        self.assertEqual(
            contexts[full.id].followed_org_ids, frozenset({self.org.id, other_org.id})
        )
        self.assertIsNone(contexts[half_located.id].center)

    def test_four_queries_whatever_the_count_and_unknown_ids_left_out(self):
        users = [
            self._user(f"many_{index}", positions=(self.striker,))
            for index in range(6)
        ]
        missing = uuid.uuid4()

        with CaptureQueriesContext(connection) as queries:
            contexts = PlayerContextSelector.build_many(
                [u.id for u in users] + [missing]
            )

        self.assertEqual(len(queries), 4)
        self.assertEqual(set(contexts), {u.id for u in users})
        self.assertEqual(PlayerContextSelector.build_many([]), {})


# =====================================================================
# Part C — the rule chain
# =====================================================================

class TrialMatchRefusalTests(_AlertTestCase):
    """Rule 1: a trial that is not accepting matches nobody."""

    def setUp(self):
        super().setUp()
        self.player = self._user("refusal_player")

    def test_an_open_public_trial_matches(self):
        trial = self._trial()
        self.assertIsNone(refusal_reason(trial, timezone.now()))
        self.assertEqual(self._ids(self._find(trial)), {self.player.id})

    def test_a_draft_or_closed_trial_matches_nobody(self):
        for status in (Recruitment.Status.DRAFT, Recruitment.Status.CLOSED):
            trial = self._trial(status=status)
            self.assertEqual(refusal_reason(trial, timezone.now()), REFUSED_NOT_ACTIVE)
            self.assertEqual(self._find(trial), [])

    def test_a_deleted_trial_matches_nobody(self):
        trial = self._trial(is_deleted=True)
        self.assertEqual(self._find(trial), [])

    def test_a_passed_deadline_matches_nobody(self):
        trial = self._trial(
            application_deadline=timezone.now() - timedelta(hours=1)
        )
        self.assertEqual(refusal_reason(trial, timezone.now()), REFUSED_DEADLINE)
        self.assertEqual(self._find(trial), [])

    def test_no_deadline_is_open(self):
        trial = self._trial(application_deadline=None)
        self.assertEqual(self._ids(self._find(trial)), {self.player.id})

    def test_a_trial_that_is_over_matches_nobody(self):
        trial = self._trial(day=date(2020, 7, 12), application_deadline=None)
        self.assertEqual(refusal_reason(trial, timezone.now()), REFUSED_TRIAL_OVER)
        self.assertEqual(self._find(trial), [])

    def test_a_private_trial_matches_nobody(self):
        trial = self._trial(visibility=Recruitment.Visibility.PRIVATE)
        self.assertEqual(refusal_reason(trial, timezone.now()), REFUSED_PRIVATE)
        self.assertEqual(self._find(trial), [])

    def test_followers_only_matches_only_followers(self):
        trial = self._trial(visibility=Recruitment.Visibility.FOLLOWERS_ONLY)
        self.assertEqual(self._find(trial), [])

        Follow.objects.create(follower_user=self.player, following_org=self.org)
        self.assertEqual(self._ids(self._find(trial)), {self.player.id})

    def test_a_full_trial_matches_nobody(self):
        trial = self._trial(max_applications=1, applications_count=1)
        self.assertEqual(self._find(trial), [])

    def test_a_suspended_club_matches_nobody(self):
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=True)
        self.assertEqual(self._find(self._trial()), [])


class TrialMatchCandidateTests(_AlertTestCase):
    """Rule 2 and 3: who is a candidate, and the radius."""

    def setUp(self):
        super().setUp()
        self.control = self._user("control_player")

    def _matched(self, trial=None, **kwargs):
        return self._ids(self._find(trial or self._trial(), **kwargs))

    def test_only_players(self):
        coach = self._user("a_coach", role=User.Role.COACH)
        scout = self._user("a_scout", role=User.Role.SCOUT)
        matched = self._matched()
        self.assertIn(self.control.id, matched)
        self.assertNotIn(coach.id, matched)
        self.assertNotIn(scout.id, matched)

    def test_inactive_accounts_are_left_out(self):
        gone = self._user("gone_player")
        User.objects.filter(pk=gone.pk).update(is_active=False)
        self.assertNotIn(gone.id, self._matched())

    def test_a_guardian_locked_minor_is_left_out(self):
        pending = self._user("pending_minor")
        withdrawn = self._user("withdrawn_minor")
        User.objects.filter(pk=pending.pk).update(
            guardian_consent_status=User.GuardianConsentStatus.PENDING
        )
        User.objects.filter(pk=withdrawn.pk).update(
            guardian_consent_status=User.GuardianConsentStatus.WITHDRAWN
        )
        matched = self._matched()
        self.assertNotIn(pending.id, matched)
        self.assertNotIn(withdrawn.id, matched)
        self.assertIn(self.control.id, matched)

    def test_only_players_of_the_trials_sport(self):
        cricketer = self._user("cricketer", sport=None)
        UserSport.objects.create(user=cricketer, sport=self.cricket, is_primary=True)
        secondary = self._user("secondary_sport", sport="other")
        matched = self._matched()
        self.assertNotIn(cricketer.id, matched)
        self.assertIn(secondary.id, matched)

    def test_members_of_the_posting_club_are_left_out(self):
        coach = self._user("club_member")
        OrganizationMember.objects.create(
            organization=self.org, user=coach, role=OrganizationMember.Role.COACH
        )
        former = self._user("former_member")
        OrganizationMember.objects.create(
            organization=self.org, user=former,
            role=OrganizationMember.Role.COACH,
            status=OrganizationMember.Status.LEFT,
        )
        matched = self._matched()
        self.assertNotIn(coach.id, matched)
        self.assertIn(former.id, matched)

    def test_a_block_either_way_leaves_them_out(self):
        blocked_by_club = self._user("blocked_by_club")
        blocked_the_club = self._user("blocked_the_club")
        Block.objects.create(blocker_org=self.org, blocked_user=blocked_by_club)
        Block.objects.create(blocker_user=blocked_the_club, blocked_org=self.org)
        matched = self._matched()
        self.assertNotIn(blocked_by_club.id, matched)
        self.assertNotIn(blocked_the_club.id, matched)
        self.assertIn(self.control.id, matched)

    def test_someone_who_applied_is_left_out(self):
        trial = self._trial()
        applied = self._user("already_applied")
        self._apply(trial, applied)
        matched = self._matched(trial)
        self.assertNotIn(applied.id, matched)
        self.assertIn(self.control.id, matched)

    def test_alerts_off_is_left_out_unless_settings_are_ignored(self):
        off = self._user("alerts_off")
        TrialAlertSettings.objects.create(user=off, enabled=False)
        on = self._user("alerts_on")
        TrialAlertSettings.objects.create(user=on, enabled=True, radius_km=25)
        trial = self._trial()

        matched = self._matched(trial)
        self.assertNotIn(off.id, matched)
        self.assertIn(on.id, matched)
        self.assertIn(off.id, self._matched(trial, respect_alert_settings=False))

    def test_the_players_radius_decides(self):
        mid_25 = self._user("mid_25", at=MID)
        TrialAlertSettings.objects.create(user=mid_25, radius_km=25)
        mid_default = self._user("mid_default", at=MID)
        far_default = self._user("far_default", at=THRISSUR)
        far_100 = self._user("far_100", at=THRISSUR)
        TrialAlertSettings.objects.create(user=far_100, radius_km=100)
        bangalore = self._user("bangalore", at=BANGALORE)
        TrialAlertSettings.objects.create(user=bangalore, radius_km=100)

        matched = self._matched()
        self.assertNotIn(mid_25.id, matched)
        self.assertIn(mid_default.id, matched)
        self.assertNotIn(far_default.id, matched)
        self.assertIn(far_100.id, matched)
        self.assertNotIn(bangalore.id, matched)

    def test_a_radius_override_applies_to_everyone(self):
        mid_25 = self._user("mid_override", at=MID)
        TrialAlertSettings.objects.create(user=mid_25, radius_km=25)
        far = self._user("far_override", at=THRISSUR)

        matched = self._matched(radius_km_override=30)
        self.assertIn(mid_25.id, matched)
        self.assertNotIn(far.id, matched)

    def test_no_location_is_left_out_of_a_local_trial_and_kept_for_a_remote_one(self):
        nowhere = self._user("nowhere", at=None)
        far = self._user("far_remote", at=BANGALORE)

        self.assertNotIn(nowhere.id, self._matched())

        remote = self._find(self._trial(is_remote=True, at=None))
        by_user = {match.user_id: match for match in remote}
        self.assertIn(nowhere.id, by_user)
        self.assertIn(far.id, by_user)
        self.assertIsNone(by_user[nowhere.id].distance_km)
        self.assertIsNone(by_user[nowhere.id].reasons["distance_km"])
        self.assertTrue(by_user[nowhere.id].reasons["is_remote"])

    def test_a_trial_with_no_location_at_all_matches_nobody(self):
        self.assertEqual(self._find(self._trial(at=None)), [])

    def test_a_live_centre_is_where_the_trial_is(self):
        # The trial's own pin is in Bangalore; its one live centre is in
        # Kochi, which is what counts.
        trial = self._trial(at=BANGALORE, day=None)
        TrialSession.objects.create(
            recruitment=trial, date=TRIAL_DAY,
            latitude=KOCHI[0], longitude=KOCHI[1],
        )
        RecruitmentService._sync_trial_window(trial)
        self.assertIn(self.control.id, self._matched(trial))

    def test_results_are_nearest_first_with_rounded_reasons(self):
        mid = self._user("mid_sorted", at=MID)
        matches = self._find(self._trial())
        self.assertEqual(
            [match.user_id for match in matches], [self.control.id, mid.id]
        )
        self.assertEqual(matches[1].reasons["distance_km"], int(round(km(MID))))
        self.assertEqual(matches[1].reasons["sport"], "Alertball")
        self.assertFalse(matches[1].reasons["is_remote"])


class TrialMatchFitTests(_AlertTestCase):
    """Rule 4: eligibility, sport and the position rule."""

    def test_position_rule_drops_only_a_real_mismatch(self):
        trial = self._trial(positions=(self.striker,))
        keeper = self._user("plays_keeper", positions=(self.keeper,))
        striker = self._user("plays_striker", positions=(self.striker, self.keeper))
        other_sport_only = self._user("bowler_only", positions=(self.bowler,))
        no_positions = self._user("no_positions")

        by_user = {m.user_id: m for m in self._find(trial)}
        self.assertNotIn(keeper.id, by_user)
        self.assertIn(striker.id, by_user)
        self.assertEqual(by_user[striker.id].reasons["positions"], ["Striker"])
        # Their only positions are in another sport: not a mismatch here.
        self.assertIn(other_sport_only.id, by_user)
        self.assertIn(no_positions.id, by_user)
        self.assertEqual(by_user[no_positions.id].reasons["positions"], [])

    def test_a_trial_without_positions_keeps_everyone(self):
        keeper = self._user("keeper_open", positions=(self.keeper,))
        self.assertIn(keeper.id, self._ids(self._find(self._trial())))

    def test_ineligible_by_age_is_left_out(self):
        trial = self._trial(categories=[{
            "title": "U17", "min_birth_year": 2010, "max_birth_year": 2012,
        }])
        too_old = self._user("too_old", birth_year=2000)
        fits = self._user("fits_age", birth_year=2011)
        unknown = self._user("unknown_age")

        by_user = {m.user_id: m for m in self._find(trial)}
        self.assertNotIn(too_old.id, by_user)
        self.assertEqual(by_user[fits.id].reasons["age_category"], "U17")
        self.assertIsNone(by_user[unknown.id].reasons["age_category"])

    def test_ineligible_by_gender_is_left_out(self):
        trial = self._trial(gender=Recruitment.Gender.FEMALE)
        male = self._user("male_player", gender="male")
        female = self._user("female_player", gender="female")
        unset = self._user("unset_gender")

        matched = self._ids(self._find(trial))
        self.assertNotIn(male.id, matched)
        self.assertIn(female.id, matched)
        self.assertIn(unset.id, matched)


class TrialMatchLimitTests(_AlertTestCase):

    def test_past_the_limit_the_nearest_are_kept_with_a_warning(self):
        near = self._user("limit_near", at=NEAR)
        mid = self._user("limit_mid", at=MID)
        far = self._user("limit_far", at=THRISSUR)
        TrialAlertSettings.objects.create(user=far, radius_km=100)

        with self.assertLogs(
            "apps.recruitments.services.trial_match_service", "WARNING"
        ) as logs:
            matches = self._find(self._trial(), limit=2)

        self.assertEqual([m.user_id for m in matches], [near.id, mid.id])
        self.assertIn("matched=3 kept=2", logs.output[0])

    def test_a_bounded_number_of_queries_with_50_candidates(self):
        trial = self._trial(
            positions=(self.striker,),
            categories=[{"title": "Open", "min_birth_year": 1990}],
        )
        for index in range(50):
            self._user(
                f"bulk_{index}", positions=(self.striker,), birth_year=2005,
            )

        with CaptureQueriesContext(connection) as queries:
            matches = self._find(trial)

        self.assertEqual(len(matches), 50)
        self.assertLessEqual(len(queries), 10)


# =====================================================================
# Part D1 — the trigger
# =====================================================================

class TrialAlertTriggerTests(_AlertTestCase):

    PATCH_TARGET = (
        "apps.recruitments.services.trial_alert_service"
        ".TrialAlertService.match_and_alert"
    )

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.owner)

    def _headers(self):
        return {
            "HTTP_X_ACTOR_TYPE": "organization",
            "HTTP_X_ACTOR_ID": str(self.org.id),
        }

    def _payload(self, **overrides):
        payload = {
            "title": "Alert Trial",
            "short_description": "Open trials.",
            "recruitment_type": "open_trial",
            "sport_id": str(self.sport.id),
            "positions": [],
            "sessions": [{"date": "2030-06-15"}],
        }
        payload.update(overrides)
        return payload

    def _create(self, **overrides):
        return self.client.post(
            "/recruitments/create", self._payload(**overrides),
            format="json", **self._headers(),
        )

    def test_created_active_queues_after_commit(self):
        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self._create()
            self.assertEqual(response.status_code, 200, response.data)
            matched.assert_not_called()

            for callback in callbacks:
                callback()

        recruitment = Recruitment.objects.get(title="Alert Trial")
        matched.assert_called_once_with(str(recruitment.id))

    def test_followers_only_also_queues(self):
        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=True):
                self._create(visibility="followers_only")
        matched.assert_called_once()

    def test_a_private_trial_never_queues(self):
        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=True):
                response = self._create(visibility="private")
        self.assertEqual(response.status_code, 200, response.data)
        matched.assert_not_called()

    def test_a_draft_queues_on_its_first_activation_only(self):
        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=True):
                response = self._create(status="draft")
            self.assertEqual(response.status_code, 200, response.data)
            matched.assert_not_called()

            recruitment = Recruitment.objects.get(title="Alert Trial")
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/recruitments/{recruitment.id}/status",
                    {"status": "active"}, format="json", **self._headers(),
                )
            self.assertEqual(response.status_code, 200, response.data)
        matched.assert_called_once_with(str(recruitment.id))

    def test_a_reopen_never_queues(self):
        trial = self._trial()
        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=True):
                RecruitmentService.change_status(
                    self.org_actor, trial, Recruitment.Status.CLOSED
                )
                trial.refresh_from_db()
                RecruitmentService.change_status(
                    self.org_actor, trial, Recruitment.Status.ACTIVE
                )
        matched.assert_not_called()

    def test_an_edit_never_queues(self):
        with self.captureOnCommitCallbacks(execute=False):
            self._create()
        recruitment = Recruitment.objects.get(title="Alert Trial")

        with patch(self.PATCH_TARGET) as matched:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/recruitments/{recruitment.id}/update",
                    self._payload(title="Alert Trial (edited)",
                                  sessions=[{"date": "2030-06-20"}]),
                    format="json", **self._headers(),
                )
        self.assertEqual(response.status_code, 200, response.data)
        matched.assert_not_called()


# =====================================================================
# Part D2 — the matching task
# =====================================================================

class MatchTrialAlertsTaskTests(_AlertTestCase):

    def setUp(self):
        super().setUp()
        self.pro = self._user("pro_player", positions=(self.striker,))
        self.free = self._user("free_player", at=MID)

    def _run(self, trial):
        match_trial_alerts(str(trial.id))

    def test_a_pro_player_gets_an_instant_push_and_a_free_one_a_digest_row(self):
        self._pro(self.pro)
        trial = self._trial(positions=(self.striker,))

        self._run(trial)

        pro_alert = TrialAlert.objects.get(user=self.pro, recruitment=trial)
        self.assertEqual(pro_alert.channel, TrialAlert.Channel.INSTANT)
        self.assertEqual(pro_alert.state, TrialAlert.State.SENT)
        self.assertIsNotNone(pro_alert.sent_at)

        free_alert = TrialAlert.objects.get(user=self.free, recruitment=trial)
        self.assertEqual(free_alert.channel, TrialAlert.Channel.DIGEST)
        self.assertEqual(free_alert.state, TrialAlert.State.PENDING)
        self.assertEqual(
            free_alert.reasons["distance_km"], int(round(km(MID)))
        )

        notification = Notification.objects.get(
            type=Notification.Type.TRIAL_MATCH
        )
        self.assertEqual(notification.recipient_user, self.pro)
        self.assertEqual(notification.actor_org, self.org)
        self.assertEqual(notification.recruitment, trial)
        line = f"Striker · {int(round(km(NEAR)))} km"
        self.assertEqual(notification.data["reasons_line"], line)
        self.assertEqual(
            notification.dedup_key, f"trial_match:{trial.id}:{self.pro.id}"
        )

        payload = build_notification_payload(notification)
        self.assertEqual(payload["title"], "New trial for you — Kochi Open Trial")
        self.assertEqual(payload["body"], f"Kochi FC · {line}")
        self.assertEqual(payload["url"], f"/recruitments/{trial.id}")
        self.assertFalse(
            Notification.objects.filter(recipient_user=self.free).exists()
        )

    def test_the_11th_instant_of_the_day_goes_to_the_digest(self):
        self._pro(self.pro)
        now = timezone.now()
        for index in range(INSTANT_DAILY_CAP):
            other = self._trial(status=Recruitment.Status.DRAFT, title=f"T{index}")
            TrialAlert.objects.create(
                user=self.pro, recruitment=other,
                channel=TrialAlert.Channel.INSTANT,
                state=TrialAlert.State.SENT, sent_at=now, score=1,
            )

        trial = self._trial()
        self._run(trial)

        alert = TrialAlert.objects.get(user=self.pro, recruitment=trial)
        self.assertEqual(alert.channel, TrialAlert.Channel.DIGEST)
        self.assertEqual(alert.state, TrialAlert.State.PENDING)
        self.assertFalse(
            Notification.objects.filter(type=Notification.Type.TRIAL_MATCH).exists()
        )

    def test_yesterdays_instants_do_not_count_toward_today(self):
        self._pro(self.pro)
        yesterday = timezone.now() - timedelta(days=1, hours=1)
        for index in range(INSTANT_DAILY_CAP):
            other = self._trial(status=Recruitment.Status.DRAFT, title=f"Y{index}")
            TrialAlert.objects.create(
                user=self.pro, recruitment=other,
                channel=TrialAlert.Channel.INSTANT,
                state=TrialAlert.State.SENT, sent_at=yesterday, score=1,
            )

        trial = self._trial()
        self._run(trial)
        alert = TrialAlert.objects.get(user=self.pro, recruitment=trial)
        self.assertEqual(alert.channel, TrialAlert.Channel.INSTANT)

    def test_a_free_player_with_an_override_gets_instant(self):
        self.go_live()
        self.override(
            self.free, FeatureKey.PERSON_INSTANT_TRIAL_ALERTS, enabled=True
        )
        trial = self._trial()
        self._run(trial)

        alert = TrialAlert.objects.get(user=self.free, recruitment=trial)
        self.assertEqual(alert.channel, TrialAlert.Channel.INSTANT)
        self.assertEqual(alert.state, TrialAlert.State.SENT)
        self.assertTrue(
            Notification.objects.filter(
                type=Notification.Type.TRIAL_MATCH, recipient_user=self.free
            ).exists()
        )

    def test_without_plans_live_everyone_gets_the_digest(self):
        trial = self._trial()
        self._run(trial)
        self.assertEqual(
            set(TrialAlert.objects.values_list("channel", flat=True)),
            {TrialAlert.Channel.DIGEST},
        )

    def test_a_redelivery_creates_no_rows_and_no_notifications(self):
        self._pro(self.pro)
        trial = self._trial()

        self._run(trial)
        rows = TrialAlert.objects.count()
        notifications = Notification.objects.count()

        self._run(trial)
        self.assertEqual(TrialAlert.objects.count(), rows)
        self.assertEqual(Notification.objects.count(), notifications)
        self.assertEqual(rows, 2)
        self.assertEqual(notifications, 1)

    def test_a_redelivery_sends_what_the_first_run_never_claimed(self):
        self._pro(self.pro)
        trial = self._trial()
        TrialAlert.objects.create(
            user=self.pro, recruitment=trial,
            channel=TrialAlert.Channel.INSTANT, score=1,
        )

        self._run(trial)

        self.assertEqual(
            TrialAlert.objects.get(user=self.pro).state, TrialAlert.State.SENT
        )
        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.TRIAL_MATCH).count(),
            1,
        )

    def test_a_trial_that_is_gone_is_left_alone(self):
        trial = self._trial()
        trial_id = str(trial.id)
        trial.delete()
        match_trial_alerts(trial_id)
        self.assertFalse(TrialAlert.objects.exists())


# =====================================================================
# Part D4 — the digest
# =====================================================================

class SendTrialDigestsTests(_AlertTestCase):

    def setUp(self):
        super().setUp()
        self.one = self._user("digest_one")
        self.many = self._user("digest_many")

    def _pending(self, user, trial, minutes_ago=0, **fields):
        alert = TrialAlert.objects.create(
            user=user, recruitment=trial, channel=TrialAlert.Channel.DIGEST,
            score=10, reasons={"sport": "Alertball"}, **fields,
        )
        if minutes_ago:
            TrialAlert.objects.filter(pk=alert.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
        return alert

    def _digests(self):
        call_command("send_trial_digests", stdout=StringIO())

    def _digest_for(self, user):
        return Notification.objects.get(
            type=Notification.Type.TRIAL_DIGEST, recipient_user=user
        )

    def test_one_notification_per_player_with_count_copy_and_links(self):
        single = self._trial(title="Single Trial")
        self._pending(self.one, single)

        oldest = self._trial(title="Oldest Trial")
        middle = self._trial(title="Middle Trial")
        newest = self._trial(title="Newest Trial")
        self._pending(self.many, oldest, minutes_ago=30)
        self._pending(self.many, middle, minutes_ago=20)
        self._pending(self.many, newest, minutes_ago=10)

        self._digests()

        one = self._digest_for(self.one)
        self.assertIsNone(one.actor_user)
        self.assertIsNone(one.actor_org)
        self.assertEqual(one.data["count"], 1)
        payload = build_notification_payload(one)
        self.assertEqual(payload["title"], "A new trial matches you")
        self.assertEqual(payload["body"], "Single Trial · Kochi FC")
        self.assertEqual(payload["url"], f"/recruitments/{single.id}")
        self.assertEqual(payload["actor_name"], "Goatza")
        self.assertEqual(
            one.dedup_key,
            f"trial_digest:{self.one.id}:{alert_day(timezone.now()).isoformat()}",
        )

        many = self._digest_for(self.many)
        self.assertEqual(many.data["count"], 3)
        self.assertEqual(
            many.data["recruitment_ids"],
            [str(newest.id), str(middle.id), str(oldest.id)],
        )
        payload = build_notification_payload(many)
        self.assertEqual(payload["title"], "3 new trials match you")
        self.assertEqual(payload["body"], "Newest Trial — Kochi FC, and 2 more")
        self.assertEqual(payload["url"], "/recruitments/recommended")

        self.assertEqual(
            set(TrialAlert.objects.values_list("state", flat=True)),
            {TrialAlert.State.SENT},
        )
        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.TRIAL_DIGEST).count(),
            2,
        )

    def test_stale_rows_are_skipped(self):
        good = self._trial(title="Still Open")
        self._pending(self.one, good)

        closed = self._trial(title="Closed Now")
        Recruitment.objects.filter(pk=closed.pk).update(
            status=Recruitment.Status.CLOSED
        )
        closed_alert = self._pending(self.many, closed)

        applied_trial = self._trial(title="Applied To")
        applied_user = self._user("digest_applied")
        applied_alert = self._pending(applied_user, applied_trial)
        self._apply(applied_trial, applied_user)

        followers = self._trial(
            title="Followers Only",
            visibility=Recruitment.Visibility.FOLLOWERS_ONLY,
        )
        unfollowed = self._user("digest_unfollowed")
        unfollowed_alert = self._pending(unfollowed, followers)

        off_user = self._user("digest_off")
        off_alert = self._pending(off_user, good)
        TrialAlertSettings.objects.create(user=off_user, enabled=False)

        old_user = self._user("digest_old")
        old_alert = self._pending(old_user, good, minutes_ago=8 * 24 * 60)

        self._digests()

        for alert in (
            closed_alert, applied_alert, unfollowed_alert, off_alert, old_alert
        ):
            alert.refresh_from_db()
            self.assertEqual(alert.state, TrialAlert.State.SKIPPED, alert.user)

        self.assertEqual(
            list(
                Notification.objects
                .filter(type=Notification.Type.TRIAL_DIGEST)
                .values_list("recipient_user_id", flat=True)
            ),
            [self.one.id],
        )

    def test_a_second_run_sends_nothing(self):
        trial = self._trial()
        self._pending(self.one, trial)
        self._digests()

        later = self._trial(title="Later Today")
        late_alert = self._pending(self.one, later)
        self._digests()

        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.TRIAL_DIGEST).count(),
            1,
        )
        # Today's digest already went: this one waits for tomorrow.
        late_alert.refresh_from_db()
        self.assertEqual(late_alert.state, TrialAlert.State.PENDING)

    def test_one_players_failure_does_not_stop_the_rest(self):
        trial = self._trial()
        self._pending(self.one, trial)
        self._pending(self.many, trial)
        real = NotificationService.trial_digest

        def flaky(user, alerts, day):
            if user.pk == self.one.pk:
                raise RuntimeError("boom")
            return real(user, alerts, day)

        with patch.object(
            NotificationService, "trial_digest", side_effect=flaky
        ), self.assertLogs(
            "apps.recruitments.services.trial_alert_service", "ERROR"
        ):
            self._digests()

        self.assertTrue(
            Notification.objects.filter(
                type=Notification.Type.TRIAL_DIGEST, recipient_user=self.many
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(recipient_user=self.one).exists()
        )

    def test_rows_older_than_60_days_are_deleted(self):
        trial = self._trial()
        expired = self._pending(
            self.one, trial, minutes_ago=61 * 24 * 60, state=TrialAlert.State.SENT
        )
        kept = self._pending(
            self.many, trial, minutes_ago=59 * 24 * 60, state=TrialAlert.State.SENT
        )

        self._digests()

        self.assertFalse(TrialAlert.objects.filter(pk=expired.pk).exists())
        self.assertTrue(TrialAlert.objects.filter(pk=kept.pk).exists())


# =====================================================================
# Part D5 — the settings endpoint
# =====================================================================

class TrialAlertSettingsAPITests(_AlertTestCase):

    URL = "/recruitments/alerts/settings"

    def setUp(self):
        super().setUp()
        self.player = self._user("settings_player", api=True)
        self.client.force_authenticate(user=self.player)

    def test_defaults_with_no_row(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {
            "enabled": True,
            "radius_km": 50,
            "radius_choices": [10, 25, 50, 100],
            "delivery": "daily",
            "digest_time_label": "6:30 pm",
        })
        self.assertFalse(TrialAlertSettings.objects.exists())

    def test_patch_writes_and_reads_back(self):
        response = self.client.patch(
            self.URL, {"enabled": False, "radius_km": 25}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["data"]["enabled"])
        self.assertEqual(response.data["data"]["radius_km"], 25)

        row = TrialAlertSettings.objects.get(user=self.player)
        self.assertEqual((row.enabled, row.radius_km), (False, 25))

        response = self.client.patch(self.URL, {"radius_km": 100}, format="json")
        self.assertEqual(response.data["data"]["radius_km"], 100)
        self.assertFalse(response.data["data"]["enabled"])

    def test_an_invalid_radius_is_refused(self):
        for bad in (30, "50", True, None):
            response = self.client.patch(
                self.URL, {"radius_km": bad}, format="json"
            )
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(response.data["data"]["code"], "invalid_radius")
            self.assertIn("radius_km", response.data["data"]["errors"])
        self.assertFalse(TrialAlertSettings.objects.exists())

    def test_an_invalid_enabled_is_refused(self):
        response = self.client.patch(self.URL, {"enabled": "no"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid")

    def test_delivery_follows_the_plan(self):
        self._pro(self.player)
        response = self.client.get(self.URL)
        self.assertEqual(response.data["data"]["delivery"], "instant")

    def test_the_label_follows_the_schedule_settings(self):
        with override_settings(TRIAL_DIGEST_HOUR=9, TRIAL_DIGEST_MINUTE=5):
            response = self.client.get(self.URL)
        self.assertEqual(response.data["data"]["digest_time_label"], "9:05 am")

    def test_an_org_actor_and_a_non_player_are_refused(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(
            self.URL,
            HTTP_X_ACTOR_TYPE="organization", HTTP_X_ACTOR_ID=str(self.org.id),
        )
        self.assertEqual(response.status_code, 403)

        coach = self._user("settings_coach", role=User.Role.COACH, api=True)
        self.client.force_authenticate(user=coach)
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(
            self.client.patch(self.URL, {"enabled": False}, format="json").status_code,
            403,
        )


# =====================================================================
# Part D3 — the two types in the list and the push
# =====================================================================

class TrialAlertNotificationRenderTests(_AlertTestCase):

    def setUp(self):
        super().setUp()
        self.player = self._user("render_player")
        self.trial = self._trial(title="U17 Trial")

    def _group(self, notification):
        notification = Notification.objects.select_related(
            "actor_user", "actor_org", "recruitment"
        ).get(pk=notification.pk)
        return NotificationGroupingService.group_notifications([notification])[0]

    def test_trial_match_renders_in_the_list_and_the_push(self):
        notification = NotificationService.trial_match(
            actor_org=self.org, recipient_user=self.player,
            recruitment=self.trial,
            reasons={"positions": ["Striker"], "distance_km": 12,
                     "is_remote": False, "age_category": "U17",
                     "sport": "Alertball"},
        )
        self.assertEqual(notification.data["reasons_line"], "Striker · 12 km · U17")

        row = self._group(notification)
        self.assertEqual(
            row["text"],
            "New trial for you — U17 Trial · Kochi FC · Striker · 12 km · U17",
        )
        self.assertEqual(row["url"], f"/recruitments/{self.trial.id}")
        self.assertEqual(row["actors"][0]["name"], "Kochi FC")

        payload = build_notification_payload(notification)
        self.assertEqual(payload["actor_type"], "organization")
        self.assertEqual(payload["url"], f"/recruitments/{self.trial.id}")

    def test_a_second_trial_match_for_the_same_pair_is_not_written(self):
        reasons = {"is_remote": True, "age_category": "U17"}
        first = NotificationService.trial_match(
            actor_org=self.org, recipient_user=self.player,
            recruitment=self.trial, reasons=reasons,
        )
        self.assertEqual(first.data["reasons_line"], "Remote · U17")
        self.assertIsNone(NotificationService.trial_match(
            actor_org=self.org, recipient_user=self.player,
            recruitment=self.trial, reasons=reasons,
        ))

    def test_trial_digest_renders_as_goatza_for_one_and_for_many(self):
        alert = TrialAlert.objects.create(
            user=self.player, recruitment=self.trial,
            channel=TrialAlert.Channel.DIGEST, score=1,
        )
        alert = TrialAlert.objects.select_related(
            "recruitment__organization"
        ).get(pk=alert.pk)
        today = alert_day(timezone.now())

        single = NotificationService.trial_digest(self.player, [alert], today)
        row = self._group(single)
        self.assertEqual(row["text"], "A new trial matches you: U17 Trial · Kochi FC")
        self.assertEqual(row["actors"], [])
        self.assertEqual(row["url"], f"/recruitments/{self.trial.id}")

        other = self._user("render_other")
        second = self._trial(title="Senior Trial")
        alerts = [
            TrialAlert.objects.select_related("recruitment__organization").get(
                pk=TrialAlert.objects.create(
                    user=other, recruitment=recruitment,
                    channel=TrialAlert.Channel.DIGEST, score=1,
                ).pk
            )
            for recruitment in (second, self.trial)
        ]
        many = NotificationService.trial_digest(other, alerts, today)
        row = self._group(many)
        self.assertEqual(
            row["text"],
            "2 new trials match you: Senior Trial — Kochi FC, and 1 more",
        )
        self.assertEqual(row["url"], "/recruitments/recommended")
        payload = build_notification_payload(many)
        self.assertEqual(payload["title"], "2 new trials match you")
        self.assertEqual(payload["actor_name"], "Goatza")


# =====================================================================
# Part D6 — the account purge
# =====================================================================

class AccountPurgeTrialAlertTests(_AlertTestCase):

    def test_the_purge_deletes_the_users_alerts_and_settings(self):
        leaver = self._user("alert_leaver")
        stayer = self._user("alert_stayer")
        trial = self._trial()
        for user in (leaver, stayer):
            TrialAlert.objects.create(
                user=user, recruitment=trial,
                channel=TrialAlert.Channel.DIGEST, score=1,
            )
            TrialAlertSettings.objects.create(user=user, radius_km=25)
        User.objects.filter(pk=leaver.pk).update(
            is_active=False,
            deletion_requested_at=timezone.now() - timedelta(days=60),
        )

        with patch.dict(os.environ, {"ACCOUNT_PURGE_AFTER_DAYS": "30"}):
            call_command("purge_deleted_accounts", stdout=StringIO())

        self.assertFalse(TrialAlert.objects.filter(user=leaver).exists())
        self.assertFalse(TrialAlertSettings.objects.filter(user=leaver).exists())
        self.assertTrue(TrialAlert.objects.filter(user=stayer).exists())
        self.assertTrue(TrialAlertSettings.objects.filter(user=stayer).exists())
