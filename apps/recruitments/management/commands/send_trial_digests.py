"""
The evening trial digest: one notification per player for the day's matching
trials that were not pushed instantly, then a purge of alert rows older than
60 days. Everything is in ``TrialAlertService.send_digests``.

HOW IT RUNS

  Celery beat: ``recruitments.send_trial_digests`` daily at
  TRIAL_DIGEST_HOUR:TRIAL_DIGEST_MINUTE IST (18:30), expires 3600.

  By hand, the same job (a second run the same day sends nothing new):
      python manage.py send_trial_digests
"""

from django.core.management.base import BaseCommand

from apps.recruitments.services.trial_alert_service import TrialAlertService


class Command(BaseCommand):
    help = (
        "Send each player one digest of the day's matching trials, then "
        "delete trial alerts older than 60 days."
    )

    def handle(self, *args, **options):
        counts = TrialAlertService.send_digests()
        if not counts:
            self.stdout.write("  nothing pending")
        for key in sorted(counts):
            self.stdout.write(f"  {key.replace('_', ' '):<22}: {counts[key]}")
        self.stdout.write(self.style.SUCCESS("Done."))
