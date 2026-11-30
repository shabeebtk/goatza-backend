"""
python manage.py expire_credits

Expire every account's due credits and settle purchases whose checkout was
never finished. The Render Cron fallback for ``credits.expire`` (hourly).
"""

from django.core.management.base import BaseCommand

from apps.credits.services.credit_jobs import expire


class Command(BaseCommand):
    help = "Expire due credits and settle stale credit purchases."

    def handle(self, *args, **options):
        counts = expire()
        self.stdout.write(
            f"Lots: {counts['lots']} · purchases: {counts['purchases']}"
        )
