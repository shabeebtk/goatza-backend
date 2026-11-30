"""
Bring our Subscription rows in step with the payment provider: expire
checkouts abandoned for a day, refresh rows not synced for 12 hours or past
their period end, start scheduled switches and resumes, and finish a switch
whose old subscription was not cancelled yet. At most 200 rows a run.

Beat runs it every 30 minutes (``billing.reconcile_subscriptions``). By hand,
or from a Render Cron service where there is no worker:

    python manage.py reconcile_subscriptions
    python manage.py reconcile_subscriptions --limit 50

IDEMPOTENT: fetching and applying the provider's state is safe to repeat.
"""

from django.core.management.base import BaseCommand

from apps.billing.services.subscription_jobs import (
    RECONCILE_LIMIT,
    reconcile_subscriptions,
)


class Command(BaseCommand):
    help = "Bring subscriptions in step with the payment provider."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit", type=int, default=RECONCILE_LIMIT,
            help=f"At most this many rows (default {RECONCILE_LIMIT}).",
        )

    def handle(self, *args, **options):
        counts = reconcile_subscriptions(limit=options["limit"])
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        self.stdout.write(
            self.style.SUCCESS(f"Subscriptions reconciled: {summary or 'none'}")
        )
