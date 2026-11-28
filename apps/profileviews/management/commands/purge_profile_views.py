"""
Delete profile views older than PROFILE_VIEWS_RETENTION_DAYS (default 90).

Beat runs it daily at 04:15 IST (``profileviews.purge_old_views``); this is
the Render Cron fallback and the by-hand run:

    python manage.py purge_profile_views
    python manage.py purge_profile_views --dry-run

IDEMPOTENT: a second run finds nothing past the cut-off.
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.profileviews.models import ProfileView
from apps.profileviews.services.retention_service import (
    purge_old_views,
    retention_cutoff,
)


class Command(BaseCommand):
    help = (
        "Delete profile views older than PROFILE_VIEWS_RETENTION_DAYS "
        "(default 90)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Count what would be deleted without deleting it.",
        )

    def handle(self, *args, **options):
        days = settings.PROFILE_VIEWS_RETENTION_DAYS
        if options["dry_run"]:
            count = ProfileView.objects.filter(
                created_at__lt=retention_cutoff()
            ).count()
            self.stdout.write(
                f"Would delete {count} profile views older than {days} days "
                f"(dry run)."
            )
            return

        deleted = purge_old_views()
        self.stdout.write(self.style.SUCCESS(
            f"Profile views older than {days} days deleted: {deleted}"
        ))
