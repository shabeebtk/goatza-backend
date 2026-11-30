"""
python manage.py grant_monthly_credits

Give Pro's monthly credits to every eligible account that is due (only while
credits_open is on). The Render Cron fallback for ``credits.grant_monthly``.
"""

from django.core.management.base import BaseCommand

from apps.credits.services.credit_jobs import grant_monthly


class Command(BaseCommand):
    help = "Give Pro's monthly credits to accounts that are due."

    def handle(self, *args, **options):
        self.stdout.write(f"Monthly credits: {grant_monthly()}")
