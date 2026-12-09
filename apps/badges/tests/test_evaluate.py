import datetime
import threading
import time
import uuid
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User
from apps.badges.models import Badge, BadgeTier, UserBadge
from apps.badges.services import badge_service
from apps.badges.services.badge_service import BadgeService
from apps.badges.tests.base import BadgesTestBase
from apps.squads.tests.base import make_user
from apps.training.models import TrainingSession


class EvaluateTests(BadgesTestBase):

    def evaluate(self, user=None, **kwargs):
        return BadgeService.evaluate(user or self.player, **kwargs)

    def test_the_first_tier_creates_the_row(self):
        self.quick_session()
        moved = self.evaluate()
        self.assertEqual([entry["key"] for entry in moved], ["first_session"])
        entry = moved[0]
        self.assertEqual(entry["tier"], "bronze")
        self.assertEqual(entry["threshold"], 1)
        self.assertEqual(entry["area"], "training")
        self.assertEqual(entry["unit"], "sessions")
        self.assertEqual(entry["unit_singular"], "session")
        row = self.row("first_session")
        self.assertEqual(row.tier, "bronze")
        self.assertEqual(set(row.tiers_earned), {"bronze"})
        self.assertEqual(row.earned_at, row.upgraded_at)
        self.assertIsNone(row.seen_at)

    def test_nothing_reached_writes_nothing(self):
        self.assertEqual(self.evaluate(), [])
        self.assertFalse(UserBadge.objects.exists())

    def test_two_tiers_at_once_record_both_times_and_answer_the_highest(self):
        self.make_badge("double", "training_sessions", {"bronze": 1, "silver": 2, "gold": 5})
        self.quick_session()
        self.quick_session()
        moved = {entry["key"]: entry for entry in self.evaluate()}
        self.assertEqual(moved["double"]["tier"], "silver")
        self.assertEqual(moved["double"]["threshold"], 2)
        row = self.row("double")
        self.assertEqual(row.tier, "silver")
        self.assertEqual(set(row.tiers_earned), {"bronze", "silver"})
        self.assertEqual(row.tiers_earned["bronze"], row.tiers_earned["silver"])

    def test_an_upgrade_keeps_the_earlier_tier_time(self):
        self.make_badge("ladder", "training_sessions", {"bronze": 1, "silver": 2})
        self.quick_session()
        self.evaluate()
        first = self.row("ladder")
        self.quick_session()
        moved = self.evaluate()
        self.assertEqual([entry["key"] for entry in moved], ["ladder"])
        row = self.row("ladder")
        self.assertEqual(row.tier, "silver")
        self.assertEqual(row.tiers_earned["bronze"], first.tiers_earned["bronze"])
        self.assertEqual(row.earned_at, first.earned_at)
        self.assertGreaterEqual(row.upgraded_at, first.upgraded_at)

    def test_a_tier_is_never_lowered_after_deleting_sessions(self):
        self.make_badge("keep", "training_sessions", {"bronze": 1, "silver": 2})
        self.quick_session()
        self.quick_session()
        self.evaluate()
        TrainingSession.objects.filter(user=self.player).update(is_deleted=True)
        self.assertEqual(self.evaluate(), [])
        self.assertEqual(self.row("keep").tier, "silver")
        self.assertTrue(self.row("first_session"))

    def test_an_evaluation_again_is_a_no_op(self):
        self.quick_session()
        self.evaluate()
        self.assertEqual(self.evaluate(), [])
        self.assertEqual(UserBadge.objects.filter(user=self.player).count(), 1)

    def test_badges_outside_the_players_sports_are_skipped(self):
        self.make_badge("cricket_only", "training_sessions", {"bronze": 1}, sports=[self.cricket])
        self.make_badge("football_only", "training_sessions", {"bronze": 1}, sports=[self.football])
        self.quick_session()
        self.evaluate()
        self.assertEqual(self.earned_keys(), {"first_session", "football_only"})

    def test_inactive_badges_are_skipped(self):
        self.make_badge("retired", "training_sessions", {"bronze": 1}, is_active=False)
        self.quick_session()
        self.evaluate()
        self.assertNotIn("retired", self.earned_keys())

    def test_counters_limits_the_badges(self):
        self.quick_session()
        self.assertEqual(self.evaluate(counters=["longest_streak_weeks"]), [])
        self.assertEqual(
            [entry["key"] for entry in self.evaluate(counters=["training_sessions"])],
            ["first_session"],
        )

    def test_a_non_player_gets_nothing(self):
        coach = make_user("coach_x", role=User.Role.COACH)
        self.quick_session(user=coach)
        self.assertEqual(self.evaluate(coach), [])
        self.assertFalse(UserBadge.objects.filter(user=coach).exists())

    def test_an_inactive_or_leaving_player_gets_nothing(self):
        self.quick_session()
        self.player.deletion_requested_at = timezone.now()
        self.assertEqual(self.evaluate(), [])
        self.player.deletion_requested_at = None
        self.player.is_active = False
        self.assertEqual(self.evaluate(), [])
        self.assertFalse(UserBadge.objects.exists())

    def test_the_evaluation_takes_the_players_lock(self):
        self.quick_session()
        with CaptureQueriesContext(connection) as queries:
            self.evaluate()
        self.assertTrue(any("FOR UPDATE" in query["sql"] for query in queries.captured_queries))

    def test_each_counter_is_computed_once_per_call(self):
        self.make_badge("twin", "training_sessions", {"bronze": 3})
        self.quick_session()
        with patch.object(badge_service.counter_registry, "value", wraps=badge_service.counter_registry.value) as value:
            self.evaluate(counters=["training_sessions"])
        self.assertEqual(value.call_count, 1)

    def test_seen_at_is_reset_on_a_new_tier(self):
        self.make_badge("seen", "training_sessions", {"bronze": 1, "silver": 2})
        self.quick_session()
        self.evaluate()
        UserBadge.objects.filter(user=self.player).update(seen_at=timezone.now())
        self.quick_session()
        self.evaluate()
        self.assertIsNone(self.row("seen").seen_at)
        self.assertIsNotNone(self.row("first_session").seen_at)  # did not move

    def test_mark_seen_writes_rows_already_seen(self):
        self.quick_session()
        self.evaluate(mark_seen=True, notify=False)
        self.assertIsNotNone(self.row("first_session").seen_at)

    def test_evaluate_safely_never_raises(self):
        self.quick_session()
        with patch.object(badge_service.counter_registry, "value", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.badges.services.badge_service", "ERROR") as logs:
                self.assertEqual(BadgeService.evaluate_safely(self.player), [])
        self.assertIn(str(self.player.id), "\n".join(logs.output))
        self.assertFalse(UserBadge.objects.exists())


class EvaluateRaceTests(TransactionTestCase):
    """Two evaluations at once leave ONE row: the second waits on the player's lock.

    No ``serialized_rollback``: after another TransactionTestCase's flush the
    content types come back with new ids, and reloading the serialized ones
    then collides with them. Nothing here needs the migrations' seed data.
    """

    def test_a_concurrent_double_evaluation_leaves_one_row(self):
        player = User.objects.create_user(
            email="race@example.com", password="pass1234", username="race_player",
            role=User.Role.PLAYER,
        )
        badge = Badge.objects.create(
            key="race", name="Race", description="Counts", icon="mdi:star",
            unit="sessions", unit_singular="session", counter="training_sessions",
        )
        BadgeTier.objects.create(badge=badge, tier="bronze", threshold=1)
        started = timezone.now() - datetime.timedelta(hours=1)
        TrainingSession(
            user=player, client_id=uuid.uuid4(), name="S", started_at=started,
            ended_at=started + datetime.timedelta(minutes=30), duration_seconds=1800,
            local_date=timezone.localdate(), timezone="Asia/Kolkata",
        ).save()

        original = badge_service.lock_user

        def slow_lock(user):
            locked = original(user)
            time.sleep(0.3)  # hold it: the other evaluation must wait here
            return locked

        barrier = threading.Barrier(2)
        results, errors = [], []

        def run():
            try:
                barrier.wait()
                results.append(BadgeService.evaluate(player, notify=False))
            except Exception as exc:  # pragma: no cover - the failure being guarded against
                errors.append(exc)
            finally:
                connection.close()

        with patch.object(badge_service, "lock_user", side_effect=slow_lock):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(UserBadge.objects.filter(user=player, badge=badge).count(), 1)
        self.assertEqual(sorted(len(moved) for moved in results), [0, 1])
