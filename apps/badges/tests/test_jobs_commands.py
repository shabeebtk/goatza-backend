import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command as PurgeCommand
from apps.accounts.models import User
from apps.badges.models import Badge, BadgeSettings, BadgeTier, UserBadge
from apps.badges.services import badge_jobs
from apps.badges.services.badge_service import BadgeService
from apps.badges.tests.base import BadgesTestBase
from apps.matches.models import MatchEntry
from apps.matches.services.match_services import MatchService
from apps.notifications.models import Notification
from apps.sports.models import Sport
from apps.squads.tests.base import make_user
from apps.training.models import TrainingSession
from core.actor import Actor


class EvaluateRecentTests(BadgesTestBase):

    def test_only_players_active_in_the_last_48_hours(self):
        recent = self.make_player("recent")
        stale = self.make_player("stale")
        matcher = self.make_player("matcher")
        self.quick_session(user=recent)
        old = self.quick_session(user=stale)
        TrainingSession.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=72),
            updated_at=timezone.now() - datetime.timedelta(hours=72),
        )
        MatchService.create_match(
            Actor(actor_type="user", user=matcher), sport=self.football.id,
            date=self.today, result=MatchEntry.Result.WIN, minutes_played=90,
        )

        with self.captureOnCommitCallbacks(execute=True):
            counts = badge_jobs.evaluate_recent()

        self.assertEqual(counts["players"], 2)
        self.assertEqual(counts["failed"], 0)
        self.assertIn("first_session", self.earned_keys(recent))
        self.assertEqual(self.earned_keys(stale), set())
        self.assertEqual(self.earned_keys(matcher), set())  # evaluated, nothing reached
        self.assertTrue(Notification.objects.filter(recipient_user=recent, type="badge_earned").exists())

    def test_the_window_is_measured_from_now(self):
        self.quick_session()
        later = timezone.now() + datetime.timedelta(hours=49)
        self.assertEqual(badge_jobs.evaluate_recent(later)["players"], 0)
        self.assertEqual(badge_jobs.evaluate_recent(timezone.now())["players"], 1)

    def test_one_failure_is_logged_and_skipped(self):
        other = self.make_player("other")
        self.quick_session()
        self.quick_session(user=other)
        real = BadgeService.evaluate

        def flaky(user, **kwargs):
            if user.pk == self.player.pk:
                raise RuntimeError("boom")
            return real(user, **kwargs)

        with patch.object(BadgeService, "evaluate", side_effect=flaky):
            with self.assertLogs("apps.badges.services.badge_jobs", "ERROR"):
                counts = badge_jobs.evaluate_recent()
        self.assertEqual((counts["players"], counts["evaluated"], counts["failed"]), (2, 1, 1))
        self.assertIn("first_session", self.earned_keys(other))


class EvaluateEveryoneTests(BadgesTestBase):

    def test_every_active_player_with_activity_in_batches(self):
        players = [self.make_player(f"p{index}") for index in range(5)]
        for player in players:
            self.quick_session(user=player)
        idle = self.make_player("idle")
        leaving = self.make_player("leaving")
        self.quick_session(user=leaving)
        User.objects.filter(pk=leaving.pk).update(deletion_requested_at=timezone.now())
        coach = make_user("coach_q", role=User.Role.COACH)
        self.quick_session(user=coach)

        with patch.object(BadgeService, "evaluate", wraps=BadgeService.evaluate) as evaluate:
            counts = badge_jobs.evaluate_everyone(notify=False, batch=2)

        self.assertEqual(counts["players"], 5)
        self.assertEqual(counts["awarded"], 5)
        self.assertEqual(counts["by_badge"], {("first_session", "bronze"): 5})
        evaluated = {call.args[0].pk for call in evaluate.call_args_list}
        self.assertEqual(evaluated, {player.pk for player in players})
        self.assertNotIn(idle.pk, evaluated)

    def test_a_deleted_only_history_is_not_activity(self):
        self.quick_session(deleted=True)
        self.assertEqual(badge_jobs.evaluate_everyone(notify=False)["players"], 0)


class EvaluateCommandTests(BadgesTestBase):

    def run_command(self, *args):
        out = StringIO()
        call_command("evaluate_badges", *args, stdout=out)
        return out.getvalue()

    def test_silent_sends_nothing_and_marks_seen(self):
        self.quick_session()
        with self.captureOnCommitCallbacks(execute=True):
            output = self.run_command("--silent")
        self.assertIn("first_session · bronze: 1", output)
        self.assertIn("(silent)", output)
        self.assertIsNotNone(self.row("first_session").seen_at)
        self.assertFalse(Notification.objects.filter(type="badge_earned").exists())

    def test_the_default_notifies(self):
        self.quick_session()
        with self.captureOnCommitCallbacks(execute=True):
            self.run_command()
        self.assertIsNone(self.row("first_session").seen_at)
        self.assertTrue(Notification.objects.filter(type="badge_earned").exists())

    def test_dry_run_writes_nothing(self):
        self.quick_session()
        with self.captureOnCommitCallbacks(execute=True):
            output = self.run_command("--dry-run")
        self.assertIn("first_session · bronze: 1", output)
        self.assertIn("would be awarded", output)
        self.assertFalse(UserBadge.objects.exists())
        self.assertFalse(Notification.objects.filter(type="badge_earned").exists())

    def test_one_user(self):
        other = self.make_player("other")
        self.quick_session()
        self.quick_session(user=other)
        self.run_command("--user-id", str(other.id), "--silent")
        self.assertEqual(self.earned_keys(other), {"first_session"})
        self.assertEqual(self.earned_keys(), set())

    def test_recent_runs_the_catch_up(self):
        self.quick_session()
        output = self.run_command("--recent", "--silent")
        self.assertIn("1 players", output)

    def test_the_tasks_call_the_command(self):
        from apps.badges import tasks

        with patch("apps.badges.tasks.call_command") as command:
            tasks.evaluate_recent()
            tasks.evaluate_everyone()
        self.assertEqual(
            [call.args for call in command.call_args_list],
            [("evaluate_badges", "--recent"), ("evaluate_badges",)],
        )
        self.assertEqual(tasks.evaluate_recent.name, "badges.evaluate_recent")
        self.assertEqual(tasks.evaluate_everyone.name, "badges.evaluate_everyone")

    def test_the_nightly_task_is_scheduled_at_0340_ist(self):
        from django.conf import settings

        entry = settings.CELERY_BEAT_SCHEDULE["badges.evaluate_recent"]
        self.assertEqual(entry["task"], "badges.evaluate_recent")
        self.assertEqual(entry["options"]["expires"], 10800)
        self.assertEqual(entry["schedule"].hour, {3})
        self.assertEqual(entry["schedule"].minute, {40})
        self.assertNotIn("badges.evaluate_everyone", settings.CELERY_BEAT_SCHEDULE)

    def test_the_admin_action_queues_the_task(self):
        from django.contrib.admin.sites import site

        from apps.badges.admin import BadgeAdmin

        admin = BadgeAdmin(Badge, site)
        request = type("Request", (), {})()
        with patch("utils.background_jobs.enqueue") as enqueue, \
                patch.object(BadgeAdmin, "message_user") as message:
            admin.evaluate_everyone_now(request, Badge.objects.all())
        from apps.badges.tasks import evaluate_everyone
        enqueue.assert_called_once_with(evaluate_everyone)
        self.assertIn("Queued", message.call_args.args[1])


class SeedTests(BadgesTestBase):
    """setUp already ran the seed once."""

    def test_the_seed_is_idempotent(self):
        out = StringIO()
        call_command("seed_badges", stdout=out)
        self.assertIn("0 created, 0 updated, 15 unchanged, 0 skipped", out.getvalue())
        self.assertEqual(Badge.objects.count(), 15)
        sessions = Badge.objects.get(key="sessions")
        self.assertEqual(
            dict(sessions.tiers.values_list("tier", "threshold")),
            {"bronze": 10, "silver": 50, "gold": 150},
        )
        self.assertEqual(list(Badge.objects.get(key="ball_master").sports.all()), [self.football])
        self.assertFalse(Badge.objects.get(key="hours").sports.exists())
        finisher = Badge.objects.get(key="program_finisher")
        self.assertEqual(finisher.counter, "programs_completed")
        self.assertEqual(
            dict(finisher.tiers.values_list("tier", "threshold")),
            {"bronze": 1, "silver": 3, "gold": 10},
        )
        self.assertFalse(finisher.sports.exists())

    def test_a_rerun_puts_the_listed_values_back_and_never_deletes(self):
        sessions = Badge.objects.get(key="sessions")
        BadgeTier.objects.filter(badge=sessions).delete()
        BadgeTier.objects.create(badge=sessions, tier="bronze", threshold=999)
        Badge.objects.filter(key="hours").update(name="Renamed")
        self.make_badge("admin_made", "training_sessions", {"bronze": 3})
        out = StringIO()
        call_command("seed_badges", stdout=out)
        self.assertIn("2 updated", out.getvalue())
        self.assertEqual(
            dict(sessions.tiers.values_list("tier", "threshold")),
            {"bronze": 10, "silver": 50, "gold": 150},
        )
        self.assertEqual(Badge.objects.get(key="hours").name, "Hours in")
        self.assertTrue(Badge.objects.filter(key="admin_made").exists())

    def test_football_rows_are_skipped_without_the_sport(self):
        Badge.objects.all().delete()
        Sport.objects.filter(name="Football").update(name="Soccer-ish")
        out = StringIO()
        call_command("seed_badges", stdout=out)
        self.assertIn('No sport named "Football"', out.getvalue())
        self.assertIn("9 created, 0 updated, 0 unchanged, 6 skipped", out.getvalue())
        self.assertFalse(Badge.objects.filter(key__in=["ball_master", "sharpshooter"]).exists())


class PurgeTests(BadgesTestBase):

    def test_the_purge_removes_their_badges_and_settings_and_nothing_else(self):
        other = self.make_player("other")
        self.logged(self.squat_sets())
        BadgeSettings.objects.create(user=self.player, show_on_profile=False)
        self.quick_session(user=other)
        BadgeService.evaluate(other, notify=False)
        BadgeSettings.objects.create(user=other)
        badges_before = Badge.objects.count()

        counts = PurgeCommand()._purge(User.objects.get(pk=self.player.pk))

        self.assertEqual(counts["user_badges"], 1)
        self.assertEqual(counts["badge_settings"], 1)
        self.assertFalse(UserBadge.objects.filter(user=self.player).exists())
        self.assertFalse(BadgeSettings.objects.filter(user=self.player).exists())
        self.assertTrue(UserBadge.objects.filter(user=other).exists())
        self.assertTrue(BadgeSettings.objects.filter(user=other).exists())
        self.assertEqual(Badge.objects.count(), badges_before)
