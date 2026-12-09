"""
Send Sunday evening's streak nudges (apps/training/services/reminder_jobs.py
has the rules): players whose local time is Sunday 18:00–18:59 with a streak
of 2 weeks or more and nothing yet this week.

Beat runs it hourly at minute 10 (``training.streak_nudges``). Run it by hand:

    python manage.py send_streak_nudges

SAFE TO RUN TWICE: one nudge per player per ISO week (the dedup key).
"""

from django.core.management.base import BaseCommand

from apps.training.services.reminder_jobs import send_streak_nudges


class Command(BaseCommand):
    help = "Send the Sunday-evening streak nudges (hourly at :10)."

    def handle(self, *args, **options):
        counts = send_streak_nudges()
        self.stdout.write(self.style.SUCCESS(
            "Streak nudges: " + ", ".join(f"{key} {value}" for key, value in counts.items())
        ))
