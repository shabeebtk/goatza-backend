"""
Delete processed webhook events (``billing.ProviderEvent``) older than 180
days. Events that never processed are kept: they are the record of what went
wrong.

Beat runs it daily at 04:00 IST (``billing.purge_provider_events``). By hand:

    python manage.py purge_provider_events
    python manage.py purge_provider_events --dry-run

IDEMPOTENT: a second run finds nothing past the cut-off.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.billing.models import ProviderEvent
from apps.billing.services.subscription_jobs import (
    EVENT_RETENTION,
    purge_provider_events,
)


class Command(BaseCommand):
    help = "Delete processed webhook events older than 180 days."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Count what would be deleted without deleting it.",
        )

    def handle(self, *args, **options):
        if options["dry_run"]:
            count = ProviderEvent.objects.filter(
                processed_at__isnull=False,
                received_at__lt=timezone.now() - EVENT_RETENTION,
            ).count()
            self.stdout.write(f"Would delete {count} webhook events (dry run).")
            return
        deleted = purge_provider_events()
        self.stdout.write(self.style.SUCCESS(f"Webhook events deleted: {deleted}"))
