"""
Ask players how their fixtures went (apps/matches/services/reminder_jobs.py has
the rules).

Beat runs it every 15 minutes (``matches.send_result_reminders``). Run it by
hand, or as a Render Cron job when Celery is off:

    python manage.py send_match_result_reminders [--limit N]

SAFE TO RUN TWICE: each fixture is stamped in the same transaction as its
notification, so a second run finds nothing left to send.
"""

from django.core.management.base import BaseCommand

from apps.matches.services.reminder_jobs import REMINDER_LIMIT, send_result_reminders


class Command(BaseCommand):
    help = "Ask players for the result of fixtures that should be over (every 15 minutes)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=REMINDER_LIMIT)

    def handle(self, *args, **options):
        counts = send_result_reminders(limit=max(1, options["limit"]))
        self.stdout.write(self.style.SUCCESS(
            "Match result reminders: "
            + ", ".join(f"{key} {value}" for key, value in counts.items())
        ))
