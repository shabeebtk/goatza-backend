"""
Award badges outside a request (``apps/badges/services/badge_jobs.py``).

    python manage.py evaluate_badges                 # everyone, notify on
    python manage.py evaluate_badges --user-id <id>  # one player
    python manage.py evaluate_badges --silent        # THE LAUNCH BACKFILL
    python manage.py evaluate_badges --dry-run       # what would be earned
    python manage.py evaluate_badges --recent        # the nightly catch-up

``--silent`` = no notifications AND the rows written already seen: run once at
launch, so nobody gets a pile of notifications or celebrations for training
they did before badges existed.

``--dry-run`` runs the evaluation in a transaction that is rolled back (no
notification is sent: they wait for a commit that never comes) and prints the
counts by badge and tier.

Everyone = every active player with at least one training session or played
match. ``--recent`` = those with one created or updated in the last 48 hours
(the ``badges.evaluate_recent`` task).
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.badges.services import badge_jobs
from utils.validations import is_valid_uuid


class _DryRun(Exception):
    pass


class Command(BaseCommand):
    help = "Evaluate badges for every player (or one); --silent for the launch backfill"

    def add_arguments(self, parser):
        parser.add_argument("--user-id", dest="user_id", default=None)
        parser.add_argument(
            "--silent", action="store_true",
            help="No notifications, rows written already seen (the launch backfill).",
        )
        parser.add_argument("--dry-run", action="store_true", help="Roll back; print what would be earned.")
        parser.add_argument(
            "--recent", action="store_true",
            help="Only players active in the last 48 hours (the nightly catch-up).",
        )

    def handle(self, *args, **options):
        user_id = options["user_id"]
        if user_id is not None and not is_valid_uuid(str(user_id)):
            raise CommandError("--user-id must be a user's UUID.")
        if user_id is not None and options["recent"]:
            raise CommandError("--user-id and --recent can't be used together.")
        silent = options["silent"]
        dry_run = options["dry_run"]

        def run():
            if options["recent"]:
                return badge_jobs.evaluate_recent(notify=not silent, mark_seen=silent)
            return badge_jobs.evaluate_everyone(
                notify=not silent, mark_seen=silent, user_id=user_id,
            )

        if dry_run:
            counts = {}
            try:
                with transaction.atomic():
                    counts = run()
                    raise _DryRun()
            except _DryRun:
                pass
        else:
            counts = run()

        self._report(counts, dry_run=dry_run, silent=silent)

    def _report(self, counts, *, dry_run, silent):
        for (key, tier), n in sorted(counts.get("by_badge", {}).items()):
            self.stdout.write(f"  {key} · {tier}: {n}")
        mode = " (dry run: nothing written)" if dry_run else (" (silent)" if silent else "")
        verb = "would be awarded" if dry_run else "awarded"
        self.stdout.write(self.style.SUCCESS(
            f"Badges evaluated{mode}: {counts.get('players', 0)} players, "
            f"{counts.get('evaluated', 0)} evaluated, {counts.get('failed', 0)} failed, "
            f"{counts.get('awarded', 0)} {verb}."
        ))
