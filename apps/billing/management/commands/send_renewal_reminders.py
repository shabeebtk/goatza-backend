"""
Email "<Plan> renews on <date> for ₹<amount>" to every active subscription
that isn't cancelled and is charged again in two to three days.

Beat runs it daily at 10:05 IST (``billing.send_renewal_reminders``). By hand,
or from a Render Cron service where there is no worker:

    python manage.py send_renewal_reminders

IDEMPOTENT: each subscription is claimed by stamping ``reminder_sent_for``
with its charge date before the email goes, so a second run sends nothing.
"""

from django.core.management.base import BaseCommand

from apps.billing.services.subscription_jobs import send_renewal_reminders


class Command(BaseCommand):
    help = "Email renewal reminders two to three days before a charge."

    def handle(self, *args, **options):
        sent = send_renewal_reminders()
        self.stdout.write(self.style.SUCCESS(f"Renewal reminders sent: {sent}"))
