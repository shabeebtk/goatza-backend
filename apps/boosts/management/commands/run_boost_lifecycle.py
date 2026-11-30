"""
python manage.py run_boost_lifecycle

End the boosts whose time is up (BOOST_ENDED) and stop the ones whose target
is no longer eligible (unused whole days back, BOOST_STOPPED), 200 a run. The
Render Cron fallback for ``boosts.lifecycle`` (every 15 minutes).
"""

from django.core.management.base import BaseCommand

from apps.boosts.services.boost_jobs import run_lifecycle


class Command(BaseCommand):
    help = "End finished boosts and stop boosts whose target went."

    def handle(self, *args, **options):
        counts = run_lifecycle()
        self.stdout.write(f"Ended: {counts['ended']} · stopped: {counts['stopped']}")
