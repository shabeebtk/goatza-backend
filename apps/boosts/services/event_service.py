"""
Impressions and taps on Promoted items: POST /boosts/events, what a boost's
results (``boost_selectors.boost_stats``) are counted from.

ONE ROW PER VIEWER PER BOOST PER IST DAY (BoostView, unique). An impression
inserts the day's row and a repeat changes nothing (``ignore_conflicts``). A
tap inserts it already tapped, or marks the day's untapped row tapped, keeping
the FIRST tap's time: "applications from taps" counts an applicant whose tap
came before they applied, and a later tap the same day must not move it.

THE CHEAP PATH: one read of the boosts named (active, not the viewer's own),
one bulk insert, one update for the taps, whatever the number of events.
Anything else (an unknown or ended boost, a bad id, an unknown kind) is
dropped silently: the client fires and forgets.
"""

import logging

from django.utils import timezone

from apps.billing.catalog import ORGANIZATION, PERSON
from apps.boosts import errors
from apps.boosts.days import boost_day
from apps.boosts.models import Boost, BoostView
from apps.boosts.selectors.delivery import acting_person_id, viewer_key
from utils.validations import is_valid_uuid

logger = logging.getLogger(__name__)

MAX_EVENTS = 20
IMPRESSION = "impression"
TAP = "tap"
KINDS = (IMPRESSION, TAP)

NOT_A_LIST_MESSAGE = "Send the events as a list."
TOO_MANY_MESSAGE = f"Send at most {MAX_EVENTS} events at a time."


def _parse(events):
    """[(boost_id, kind)] for the well-formed events; the rest are dropped."""
    if not isinstance(events, list):
        raise errors.invalid(NOT_A_LIST_MESSAGE)
    if len(events) > MAX_EVENTS:
        raise errors.invalid(TOO_MANY_MESSAGE)
    parsed = []
    for event in events:
        if not isinstance(event, dict):
            continue
        boost_id = event.get("boost_id")
        kind = event.get("kind")
        if kind not in KINDS or not isinstance(boost_id, str) or not is_valid_uuid(boost_id):
            continue
        parsed.append((boost_id.lower(), kind))
    return parsed


def _own(actor, row):
    """The paying account is the viewer (or, as an org, the person behind it)."""
    account = (
        (PERSON, str(row["user_id"])) if row["user_id"]
        else (ORGANIZATION, str(row["organization_id"]))
    )
    if actor.is_org:
        return account in (
            (ORGANIZATION, str(actor.organization.id)),
            (PERSON, acting_person_id(actor)),
        )
    return account == (PERSON, str(actor.user.id))


def record(actor, events, now=None) -> int:
    """Store the events; returns how many were accepted."""
    now = now or timezone.now()
    parsed = _parse(events)
    if not parsed:
        return 0

    live = {
        str(row["id"]): row
        for row in Boost.objects.filter(
            pk__in={boost_id for boost_id, _ in parsed},
            status=Boost.Status.ACTIVE,
            ends_at__gt=now,
        ).values("id", "user_id", "organization_id")
    }
    accepted = [
        (boost_id, kind) for boost_id, kind in parsed
        if boost_id in live and not _own(actor, live[boost_id])
    ]
    if not accepted:
        return 0

    key = viewer_key(actor)
    day = boost_day(now)
    tapped = {boost_id for boost_id, kind in accepted if kind == TAP}
    BoostView.objects.bulk_create(
        [
            BoostView(
                boost_id=boost_id,
                viewer_key=key,
                day=day,
                first_at=now,
                tapped=boost_id in tapped,
                tapped_at=now if boost_id in tapped else None,
            )
            for boost_id in {boost_id for boost_id, _ in accepted}
        ],
        ignore_conflicts=True,
    )
    if tapped:
        BoostView.objects.filter(
            boost_id__in=tapped, viewer_key=key, day=day, tapped=False,
        ).update(tapped=True, tapped_at=now)
    return len(accepted)
