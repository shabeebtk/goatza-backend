"""
python manage.py send_credit_expiry_reminders

Email accounts whose bought or given credits expire within 7 days. The Render
Cron fallback for ``credits.expiry_reminders`` (daily 10:15 IST).
"""

from django.core.management.base import BaseCommand

from apps.credits.services.credit_jobs import send_expiry_reminders


class Command(BaseCommand):
    help = "Email accounts whose credits expire within 7 days."

    def handle(self, *args, **options):
        self.stdout.write(f"Expiry reminders sent: {send_expiry_reminders()}")
