"""ChallengeService: join, leave, evaluate (through the real views where a player would)."""

import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.accounts.models import User
from apps.badges import counters
from apps.badges.errors import CHALLENGE_COMPLETED_MESSAGE, CHALLENGE_NOT_FOUND_MESSAGE
from apps.badges.models import ChallengeEntry, UserBadge
from apps.badges.services import challenge_service
from apps.badges.services.challenge_service import ChallengeService, merge_new_badges
from apps.badges.tests.challenges_base import ChallengesTestBase
from apps.badges.throttles import BadgeWriteThrottle
from apps.notifications.models import Notification
from apps.squads.tests.base import make_user
from apps.training.models import TrainingSession
from apps.training.tests.base import session_url


class JoinTests(ChallengesTestBase):

    def test_joining_a_live_challenge(self):
        self.make_challenge()
        data = self.joined("kickoff")
        view = data["challenge"]
        self.assertTrue(view["joined"])
        self.assertIsNotNone(view["joined_at"])
        self.assertIsNone(view["completed_at"])
        self.assertEqual(view["participants"], 1)
        self.assertEqual(view["value"], 0)
        self.assertEqual(data["new_badges"], [])
        self.assertEqual(ChallengeEntry.objects.filter(user=self.player).count(), 1)

    def test_an_upcoming_one_may_be_joined_early(self):
        self.make_challenge(start=3, end=10)
        self.sessions_on(0)
        view = self.joined("kickoff")["challenge"]
        self.assertTrue(view["joined"])
        self.assertEqual(view["starts_in_days"], 3)
        self.assertEqual(view["value"], 0)

    def test_a_late_join_counts_the_sessions_from_the_start(self):
        challenge = self.make_challenge(start=-5, target=5)
        self.sessions_on(-6, -5, -3, 0)
        view = self.joined("kickoff")["challenge"]
        self.assertEqual(view["value"], 3)  # -5, -3, 0; -6 is before the start
        self.assertIsNone(self.entry(challenge).completed_at)

    def test_joining_twice_is_the_same_entry(self):
        challenge = self.make_challenge()
        first = self.joined("kickoff")["challenge"]
        second = self.joined("kickoff")["challenge"]
        self.assertEqual(first["joined_at"], second["joined_at"])
        self.assertEqual(ChallengeEntry.objects.filter(challenge=challenge).count(), 1)

    def test_over_unpublished_outside_their_sports_or_unknown_is_not_found(self):
        self.make_challenge("over", start=-10, end=-1)
        self.make_challenge("hidden", published=False)
        self.make_challenge("cricket-only", sports=[self.cricket])
        for slug in ("over", "hidden", "cricket-only", "no-such-thing"):
            response = self.join(slug)
            self.assert_error(response, 404, "not_found")
            self.assertEqual(response.data["data"]["errors"]["non_field_errors"],
                             CHALLENGE_NOT_FOUND_MESSAGE)
        self.assertFalse(ChallengeEntry.objects.exists())

    def test_one_for_their_sport_or_every_sport_joins(self):
        self.make_challenge("football-only", sports=[self.football])
        self.make_challenge("everyone")
        self.joined("football-only")
        self.joined("everyone")

    def test_joining_past_the_target_completes_it_at_once_with_the_badge(self):
        challenge = self.make_challenge(target=3)
        self.sessions_on(-2, -1, 0)
        data = self.joined("kickoff")
        self.assertIsNotNone(data["challenge"]["completed_at"])
        self.assertEqual(data["challenge"]["value"], 3)
        self.assertEqual(
            [(badge["key"], badge["tier"]) for badge in data["new_badges"]],
            [("challenge_kickoff", "gold")],
        )
        self.assertEqual(data["new_badges"][0]["area"], "challenges")
        entry = self.entry(challenge)
        self.assertEqual(entry.value_at_completion, 3)
        self.assertTrue(self.has_badge(challenge))
        # only the challenge's badge was evaluated: "First session" waits for a save
        self.assertIsNone(self.row("first_session"))

    def test_coaches_and_org_actors_are_refused(self):
        self.make_challenge()
        coach = make_user("coach_c", role=User.Role.COACH)
        self.assert_error(self.join("kickoff", user=coach), 403, "players_only")
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        self.assert_error(self.join("kickoff"), 403, "switch_to_personal")

    def test_join_and_leave_are_throttled(self):
        self.make_challenge()
        with patch.object(BadgeWriteThrottle, "get_rate", return_value="2/hour"):
            self.join("kickoff")
            self.leave("kickoff")
            response = self.join("kickoff")
            self.assert_error(response, 429, "throttled")
            self.assertEqual(self.client.get("/badges/challenges").status_code, 200)


class LeaveTests(ChallengesTestBase):

    def test_leaving_deletes_an_uncompleted_entry(self):
        challenge = self.make_challenge()
        self.joined("kickoff")
        response = self.leave("kickoff")
        self.assertEqual(response.status_code, 200, response.data)
        view = response.data["data"]["challenge"]
        self.assertFalse(view["joined"])
        self.assertIsNone(view["value"])
        self.assertEqual(view["participants"], 0)
        self.assertIsNone(self.entry(challenge))

    def test_a_completed_challenge_cannot_be_left(self):
        challenge = self.make_challenge(target=1)
        self.sessions_on(0)
        self.joined("kickoff")
        response = self.leave("kickoff")
        self.assert_error(response, 400, "invalid")
        self.assertEqual(response.data["data"]["errors"]["non_field_errors"],
                         CHALLENGE_COMPLETED_MESSAGE)
        self.assertIsNotNone(self.entry(challenge))

    def test_no_entry_is_not_found(self):
        self.make_challenge()
        self.assert_error(self.leave("kickoff"), 404, "not_found")
        self.assert_error(self.leave("no-such-thing"), 404, "not_found")

    def test_the_sessions_still_count_after_joining_again(self):
        self.make_challenge(target=5)
        self.sessions_on(-1, 0)
        self.joined("kickoff")
        self.leave("kickoff")
        self.assertEqual(self.joined("kickoff")["challenge"]["value"], 2)


class EvaluateTests(ChallengesTestBase):

    def test_it_completes_exactly_at_the_target(self):
        challenge = self.make_challenge(target=3)
        self.joined("kickoff")
        self.logged(self.squat_sets())
        self.logged(self.squat_sets())
        self.assertIsNone(self.entry(challenge).completed_at)
        third = self.logged(self.squat_sets())
        entry = self.entry(challenge)
        self.assertIsNotNone(entry.completed_at)
        self.assertEqual(entry.value_at_completion, 3)
        self.assertIn("challenge_kickoff", [badge["key"] for badge in third["new_badges"]])

    def test_sessions_before_the_start_or_after_the_end_do_not_count(self):
        challenge = self.make_challenge(start=-6, end=-2, target=2)
        self.enter(challenge)
        self.sessions_on(-7, -1, 0)
        results, new_badges = ChallengeService.evaluate(self.player)
        self.assertEqual([(r["challenge"].slug, r["value"], r["completed_now"]) for r in results],
                         [("kickoff", 0, False)])
        self.assertEqual(new_badges, [])
        self.sessions_on(-6)
        results, _ = ChallengeService.evaluate(self.player)
        self.assertEqual(results[0]["value"], 1)

    def test_a_session_logged_late_for_the_last_day_still_completes_it(self):
        challenge = self.make_challenge(start=-5, end=-1, target=2)
        self.enter(challenge)
        self.sessions_on(-4)
        saved = self.logged(self.squat_sets(), local_date=self.day(-1))
        self.assertIsNotNone(self.entry(challenge).completed_at)
        self.assertIn("challenge_kickoff", [badge["key"] for badge in saved["new_badges"]])
        self.assertEqual(saved["challenges"], [])  # over: not live today

    def test_a_challenge_that_has_not_started_is_not_evaluated(self):
        challenge = self.make_challenge(start=2, end=9, target=1)
        self.joined("kickoff")
        self.logged(self.squat_sets())
        results, _ = ChallengeService.evaluate(self.player)
        self.assertEqual(results, [])
        self.assertIsNone(self.entry(challenge).completed_at)

    def test_only_joined_challenges(self):
        challenge = self.make_challenge(target=1)
        self.logged(self.squat_sets())
        self.assertIsNone(self.entry(challenge))
        self.assertFalse(self.has_badge(challenge))

    def test_it_is_never_un_completed(self):
        challenge = self.make_challenge(target=2)
        self.joined("kickoff")
        first = self.logged(self.squat_sets())
        self.logged(self.squat_sets())
        completed_at = self.entry(challenge).completed_at
        self.assertIsNotNone(completed_at)

        for session in TrainingSession.objects.filter(user=self.player):
            self.client.post(session_url(session.id, "/delete"))
        self.assertEqual(counters.value(self.player, "training_sessions"), 0)
        ChallengeService.evaluate(self.player)
        response = self.client.patch(session_url(first["session"]["id"]), {"name": "x"},
                                     format="json")
        self.assertEqual(response.status_code, 404)  # deleted
        self.logged(self.squat_sets(), local_date=self.day(-30))  # outside, another save

        entry = self.entry(challenge)
        self.assertEqual(entry.completed_at, completed_at)
        self.assertEqual(entry.value_at_completion, 2)
        self.assertTrue(self.has_badge(challenge))
        self.assertEqual(counters.value(self.player, "challenge_completed", "kickoff"), 1)

    def test_the_badge_is_earned_in_the_same_request_and_notified(self):
        challenge = self.make_challenge(target=1)
        self.joined("kickoff")
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.logged(self.squat_sets())
        keys = [badge["key"] for badge in saved["new_badges"]]
        self.assertIn("challenge_kickoff", keys)
        self.assertTrue(self.has_badge(challenge))
        notification = Notification.objects.filter(
            type="badge_earned", data__badge_key="challenge_kickoff"
        ).first()
        self.assertIsNotNone(notification)
        self.assertEqual(notification.data["tier"], "gold")

    def test_an_unpublished_challenge_is_frozen_until_published_again(self):
        challenge = self.make_challenge(target=1)
        self.joined("kickoff")
        challenge.is_published = False
        challenge.save()
        self.logged(self.squat_sets())
        self.assertIsNone(self.entry(challenge).completed_at)
        challenge.is_published = True
        challenge.save()
        self.logged(self.squat_sets())
        self.assertIsNotNone(self.entry(challenge).completed_at)
        self.assertEqual(self.entry(challenge).value_at_completion, 2)

    def test_a_raising_counter_never_breaks_a_session_save(self):
        self.make_challenge(target=1)
        self.joined("kickoff")
        with patch.object(counters, "value", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.badges.services.challenge_service", "ERROR") as logs:
                response = self.log(self.squat_sets())
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["challenges"], [])
        self.assertEqual(response.data["data"]["new_badges"], [])
        self.assertIn(str(self.player.id), "\n".join(logs.output))
        self.assertTrue(TrainingSession.objects.filter(user=self.player).exists())
        self.assertFalse(ChallengeEntry.objects.filter(completed_at__isnull=False).exists())

    def test_evaluate_safely_never_raises(self):
        with patch.object(ChallengeService, "evaluate", side_effect=RuntimeError("boom")):
            with self.assertLogs(challenge_service.logger, "ERROR"):
                self.assertEqual(ChallengeService.evaluate_safely(self.player), ([], []))

    def test_a_coach_is_never_evaluated(self):
        coach = make_user("coach_e", role=User.Role.COACH)
        self.assertEqual(ChallengeService.evaluate(coach), ([], []))

    def test_only_narrows_the_evaluation(self):
        one = self.make_challenge("one", target=1)
        two = self.make_challenge("two", target=1)
        self.enter(one)
        self.enter(two)
        self.sessions_on(0)
        results, _ = ChallengeService.evaluate(self.player, only=[two])
        self.assertEqual([result["challenge"].slug for result in results], ["two"])
        self.assertIsNone(self.entry(one).completed_at)
        self.assertIsNotNone(self.entry(two).completed_at)

    def test_merge_new_badges_keeps_the_first_of_each_key(self):
        self.assertEqual(
            merge_new_badges([{"key": "a", "n": 1}], [{"key": "b"}, {"key": "a", "n": 2}], []),
            [{"key": "a", "n": 1}, {"key": "b"}],
        )


class SessionAnswerTests(ChallengesTestBase):

    def test_the_answer_lists_live_joined_challenges(self):
        challenge = self.make_challenge(target=3)
        self.make_challenge("not-joined")
        upcoming = self.make_challenge("upcoming", start=2, end=9)
        self.joined("kickoff")
        self.joined("upcoming")
        saved = self.logged(self.squat_sets())
        self.assertEqual(saved["challenges"], [{
            "id": str(challenge.id), "slug": "kickoff", "name": "Kickoff",
            "icon": "mdi:rocket-launch-outline", "value": 1, "target": 3,
            "unit": "sessions", "unit_singular": "session",
            "ends_on": challenge.ends_on.isoformat(), "completed": False,
            "completed_now": False,
        }])
        self.assertTrue(self.entry(upcoming))

    def test_completed_now_only_on_the_completing_save(self):
        self.make_challenge(target=2)
        self.joined("kickoff")
        first = self.logged(self.squat_sets())["challenges"][0]
        second = self.logged(self.squat_sets())["challenges"][0]
        third = self.logged(self.squat_sets())["challenges"][0]
        self.assertEqual((first["value"], first["completed"], first["completed_now"]), (1, False, False))
        self.assertEqual((second["value"], second["completed"], second["completed_now"]), (2, True, True))
        self.assertEqual((third["value"], third["completed"], third["completed_now"]), (3, True, False))

    def test_a_patch_can_complete_a_challenge(self):
        challenge = self.make_challenge(counter="training_hours", target=1)
        self.joined("kickoff")
        # Started two hours ago: lengthening it to an hour must still end in
        # the past, or the edit is refused ("The end can't be in the future.").
        started = timezone.now() - datetime.timedelta(hours=2)
        saved = self.logged(self.squat_sets(), minutes=40, started_at=started)
        self.assertEqual(saved["challenges"][0]["value"], 0)
        response = self.client.patch(
            session_url(saved["session"]["id"]), {"duration_seconds": 3600}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(
            (data["challenges"][0]["value"], data["challenges"][0]["completed_now"]), (1, True)
        )
        self.assertIn("challenge_kickoff", [badge["key"] for badge in data["new_badges"]])
        self.assertIsNotNone(self.entry(challenge).completed_at)

    def test_a_resend_answers_no_challenges(self):
        self.make_challenge(target=1)
        self.joined("kickoff")
        body = self.session_body(self.squat_sets())
        first = self.client.post(session_url(), body, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertTrue(first.data["data"]["challenges"][0]["completed_now"])
        again = self.client.post(session_url(), body, format="json")
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["data"]["challenges"], [])
        self.assertEqual(again.data["data"]["new_badges"], [])

    def test_new_badges_are_merged_once_per_key(self):
        self.make_challenge(target=1)
        self.joined("kickoff")
        saved = self.logged(self.squat_sets())
        keys = [badge["key"] for badge in saved["new_badges"]]
        self.assertEqual(sorted(keys), ["challenge_kickoff", "first_session"])
        self.assertEqual(keys[0], "challenge_kickoff")  # the challenge's come first

    def test_a_badge_reported_twice_is_answered_once(self):
        self.make_challenge(target=1)
        self.joined("kickoff")
        twice = {"key": "challenge_kickoff", "name": "Kickoff", "description": "", "icon": "",
                 "area": "challenges", "tier": "gold", "threshold": 1, "unit": "challenge",
                 "unit_singular": "challenge"}
        with patch("apps.badges.services.badge_service.BadgeService.evaluate_safely",
                   return_value=[twice]):
            saved = self.logged(self.squat_sets())
        self.assertEqual([badge["key"] for badge in saved["new_badges"]], ["challenge_kickoff"])

    def test_no_challenges_is_an_empty_list(self):
        saved = self.logged(self.squat_sets())
        self.assertEqual(saved["challenges"], [])
        saved_patch = self.client.patch(session_url(saved["session"]["id"]), {"name": "Legs"},
                                        format="json")
        self.assertEqual(saved_patch.data["data"]["challenges"], [])

    def test_the_new_badge_appears_once_in_the_badges(self):
        self.make_challenge(target=1)
        self.joined("kickoff")
        self.logged(self.squat_sets())
        self.logged(self.squat_sets())
        self.assertEqual(
            UserBadge.objects.filter(user=self.player, badge__key="challenge_kickoff").count(), 1
        )
