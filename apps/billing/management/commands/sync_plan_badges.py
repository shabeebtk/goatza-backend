"""
Recompute the Pro badge (``User.is_pro`` / ``Organization.is_pro``) for every
account that has it or could have it: the ones wearing it now, and the ones
with an active plan grant or feature override.

Beat runs it hourly at minute 20 (``billing.sync_badges``). By hand, or from a
Render Cron service where there is no worker:

    python manage.py sync_plan_badges

IDEMPOTENT: it writes only the rows whose value differs.
"""

from django.core.management.base import BaseCommand

from apps.billing.services.badge_service import sync_all_badges


class Command(BaseCommand):
    help = "Recompute the Pro badge on every account that has it or could have it."

    def handle(self, *args, **options):
        changed = sync_all_badges()
        self.stdout.write(self.style.SUCCESS(f"Pro badges changed: {changed}"))
