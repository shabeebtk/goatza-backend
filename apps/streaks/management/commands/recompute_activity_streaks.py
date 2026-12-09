"""
Recompute the activity streak for every user with a played match or a training
session (or one user with --user-id). Idempotent: a re-run writes the same
numbers. The deploy that adds the shared streak runs it once.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.accounts.models import User
from apps.matches.models import MatchEntry
from apps.streaks.models import ActivityStreak
from apps.streaks.services.streak_service import StreakService
from apps.training.models import TrainingSession


class Command(BaseCommand):
    help = "Recompute every player's activity streak (idempotent)"

    def add_arguments(self, parser):
        parser.add_argument("--user-id", help="Only this user (UUID)")
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Count who would be recomputed, write nothing",
        )

    def handle(self, *args, **options):
        if options["user_id"]:
            ids = list(
                User.objects.filter(id=options["user_id"])
                .values_list("id", flat=True)
            )
            if not ids:
                raise CommandError("No such user.")
        else:
            ids = set(
                MatchEntry.objects
                .filter(status=MatchEntry.Status.PLAYED, is_deleted=False)
                .order_by().values_list("user_id", flat=True).distinct()
            )
            ids |= set(
                TrainingSession.objects.filter(is_deleted=False)
                .order_by().values_list("user_id", flat=True).distinct()
            )
            # Anyone who already has a row too, so a streak whose last
            # activity was deleted goes back to zero.
            ids |= set(ActivityStreak.objects.values_list("user_id", flat=True))
            ids = sorted(ids, key=str)

        if options["dry_run"]:
            self.stdout.write(f"Would recompute {len(ids)} streak(s).")
            return

        changed = 0
        for user in User.objects.filter(id__in=ids).iterator():
            before = (
                ActivityStreak.objects.filter(user=user)
                .values_list("current_weeks", "longest_weeks",
                             "total_active_weeks", "last_active_week")
                .first()
            )
            with transaction.atomic():
                streak = StreakService.recompute(user)
            after = (
                streak.current_weeks, streak.longest_weeks,
                streak.total_active_weeks, streak.last_active_week,
            )
            if before != after:
                changed += 1

        self.stdout.write(self.style.SUCCESS(
            f"Recomputed {len(ids)} streak(s), {changed} changed."
        ))
