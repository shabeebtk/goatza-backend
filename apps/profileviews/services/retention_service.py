"""
Profile views are kept PROFILE_VIEWS_RETENTION_DAYS (90) and no longer: the
longest window anyone can read is 90 days, so an older row answers nothing
and only describes who looked at whom.

Daily at 04:15 IST (``profileviews.purge_old_views``), or by hand with
``python manage.py purge_profile_views``. Batches of 5000, each its own
statement, so a backlog never holds one long transaction. SAFE TO RUN TWICE:
it selects on ``created_at`` past the cut-off, so a second run finds nothing.
"""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.profileviews.models import ProfileView

BATCH_SIZE = 5000


def retention_cutoff(now=None):
    days = settings.PROFILE_VIEWS_RETENTION_DAYS
    return (now or timezone.now()) - timedelta(days=days)


def purge_old_views(now=None, batch_size=BATCH_SIZE) -> int:
    """Delete rows older than the retention window. Returns how many."""
    cutoff = retention_cutoff(now)
    deleted = 0
    while True:
        ids = list(
            ProfileView.objects
            .filter(created_at__lt=cutoff)
            .values_list("id", flat=True)[:batch_size]
        )
        if not ids:
            return deleted
        deleted += ProfileView.objects.filter(id__in=ids).delete()[0]
