"""
"Seen by the club": the first time an organization opened or acted on an
application (``RecruitmentApplication.first_viewed_at``).

CALLED ONLY FROM THE ORG'S OWN PATHS, after the action succeeded:

  * opening the application (RecruitmentApplicationDetailAPIView GET);
  * a status change, single or bulk (the ids that actually changed);
  * marking the fee, single or bulk.

NOT from the applicant list, the export, messaging, announcements or any
player path: scrolling past a name is not looking at an application.

ONE CONDITIONAL UPDATE (``first_viewed_at IS NULL``), so the first stamp
stands, a repeat changes nothing and two requests at once can't overwrite each
other. It never raises: being "seen" must never break the club's action. The
applicant reads it only with Pro (``person.application_insights``); the club's
list never shows, orders or filters by it.
"""

import logging

from django.utils import timezone

from apps.recruitments.models import RecruitmentApplication

logger = logging.getLogger(__name__)


def mark_seen(application_ids, now=None) -> int:
    """Stamp ``first_viewed_at`` on those not stamped yet. Returns how many
    were stamped; 0 on any failure (logged)."""
    try:
        ids = [application_id for application_id in application_ids if application_id]
        if not ids:
            return 0
        return (
            RecruitmentApplication.objects
            .filter(id__in=ids, first_viewed_at__isnull=True)
            # update(): a timestamp for the applicant, nothing listens.
            .update(first_viewed_at=now or timezone.now())
        )
    except Exception:
        logger.exception("[RECRUITMENTS] mark_seen failed")
        return 0
