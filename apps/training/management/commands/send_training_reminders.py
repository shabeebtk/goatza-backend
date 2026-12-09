"""
Send the training reminders that are due (apps/training/services/reminder_jobs.py
has the rules).

Beat runs it every 10 minutes (``training.send_reminders``). Run it by hand:

    python manage.py send_training_reminders [--batch N]

SAFE TO RUN TWICE: each settings row is claimed by a conditional UPDATE before
anyone is told, so a second run finds nothing left to claim.
"""

from django.core.management.base import BaseCommand

from apps.training.services.reminder_jobs import REMINDER_BATCH, send_due_reminders


class Command(BaseCommand):
    help = "Send the training reminders that are due (every 10 minutes)."

    def add_arguments(self, parser):
        parser.add_argument("--batch", type=int, default=REMINDER_BATCH)

    def handle(self, *args, **options):
        counts = send_due_reminders(batch=max(1, options["batch"]))
        self.stdout.write(self.style.SUCCESS(
            "Training reminders: " + ", ".join(f"{key} {value}" for key, value in counts.items())
        ))
