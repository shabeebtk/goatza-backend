# recruitments/services/trial_alert_service.py
"""
Trial alerts: telling the players a new trial suits.

WHO MATCHES is ``TrialMatchService.find`` and nothing here re-decides it.
This module decides only HOW each match is delivered:

  * INSTANT — a push now (``NotificationService.trial_match``) for a player
    whose plan has person.instant_trial_alerts, up to INSTANT_DAILY_CAP a day
    (IST). Their 11th match of the day waits for the digest instead.
  * DIGEST — everyone else, once a day at settings.TRIAL_DIGEST_HOUR:MINUTE
    IST (``send_digests``): ONE notification summarising the day's matches.

THE TRIGGER is ``recruitments.match_trial_alerts``, enqueued (after commit)
when a public or followers-only trial is published for the FIRST time:
created active, or its first draft → active. Never on an edit, a reopen of a
trial that was already published, or a date change.

AT MOST ONCE, by construction:

  * TrialAlert is unique per (player, trial), and the rows are inserted with
    ``ignore_conflicts``, so a redelivered task inserts nothing new;
  * every send is preceded by a CLAIM: a conditional UPDATE pending → sent,
    and only the run whose update changed the row sends. A redelivery, or a
    second digest run, finds nothing pending;
  * both notification types carry a dedup key on top of that.
"""

import logging
from collections import Counter
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.billing.models import FeatureOverride
from apps.connections.models import Follow
from apps.guardians.permissions import BLOCKING_STATUSES
from apps.moderation.models import Block
from apps.notifications.models import Notification
from apps.notifications.services.notification_service import (
    NotificationService,
)
from apps.recruitments.models import (
    Recruitment,
    RecruitmentApplication,
    TrialAlert,
    TrialAlertSettings,
)
from apps.recruitments.services.trial_match_service import (
    TrialMatchService,
    refusal_reason,
)

logger = logging.getLogger(__name__)

# The calendar the daily cap and the digest's "today" are counted in: IST,
# the zone every beat entry is read in, so "today" is the day the evening
# digest runs in.
ALERT_DAY_TIMEZONE = ZoneInfo("Asia/Kolkata")

# Instant pushes per player per IST day. Past it, the day's matches go to
# the evening digest.
INSTANT_DAILY_CAP = 10

# Players handled per digest chunk: one set of reads for 200 players, not
# one per player.
DIGEST_CHUNK_USERS = 200

# A pending digest row older than this is not news any more: skipped.
DIGEST_MAX_AGE = timedelta(days=7)

# Every TrialAlert row is deleted this long after it was written.
ALERT_RETENTION = timedelta(days=60)
PURGE_BATCH = 5000


def alert_day(now):
    """``now``'s calendar day in IST."""
    return now.astimezone(ALERT_DAY_TIMEZONE).date()


def alert_day_start(now):
    """IST midnight that began ``now``'s day, as an aware instant."""
    return datetime.combine(alert_day(now), time.min, tzinfo=ALERT_DAY_TIMEZONE)


class TrialAlertService:

    # ------------------------------------------------------------ #
    # MATCH A NEWLY PUBLISHED TRIAL
    # ------------------------------------------------------------ #

    @classmethod
    def match_and_alert(cls, recruitment_id, now=None):
        """
        Match a just-published trial and deliver: rows for everyone, an
        instant push for those who get one. Returns counts. Safe to run
        twice (module docstring).
        """
        now = now or timezone.now()
        counts = Counter()

        recruitment = (
            Recruitment.objects
            .select_related("organization")
            .filter(id=recruitment_id)
            .first()
        )
        if recruitment is None:
            logger.info(
                f"TrialAlertService | recruitment gone | "
                f"recruitment={recruitment_id}"
            )
            return counts

        matches = TrialMatchService.find(recruitment, now)
        counts["matched"] = len(matches)
        if not matches:
            return counts

        by_user = {match.user_id: match for match in matches}
        instant_ids = cls._under_daily_cap(
            cls._has_instant_alerts(list(by_user)), now
        )

        rows = []
        for user_id, match in by_user.items():
            channel = (
                TrialAlert.Channel.INSTANT
                if user_id in instant_ids
                else TrialAlert.Channel.DIGEST
            )
            counts[channel] += 1
            rows.append(TrialAlert(
                user_id=user_id,
                recruitment_id=recruitment.id,
                channel=channel,
                state=TrialAlert.State.PENDING,
                reasons=match.reasons,
                distance_km=match.distance_km,
                score=match.match.score,
            ))
        # A redelivery (or a second publish path racing this one) inserts
        # nothing: the (user, recruitment) pair is unique.
        TrialAlert.objects.bulk_create(
            rows, ignore_conflicts=True, batch_size=1000
        )

        counts.update(cls._send_instant(recruitment, now))
        logger.info(
            f"TrialAlertService | matched | recruitment={recruitment.id} "
            f"{dict(counts)}"
        )
        return counts

    @staticmethod
    def _has_instant_alerts(user_ids):
        """
        Which of these players have person.instant_trial_alerts.

        ONLY PRO PLAYERS AND PLAYERS WITH AN OVERRIDE ARE ASKED. A Reader per
        player is a few cached reads each, which is nothing for one request
        and far too slow for the thousands of players one trial can match.
        And only those two groups can have the feature: it defaults off, so
        it is on only through a plan (every plan that includes it also gives
        the Pro badge, which is what ``is_pro`` caches) or through a
        FeatureOverride. Everyone else is Free here without asking. The two
        reads find the groups; ``is_enabled`` still decides for each of them.
        """
        key = FeatureKey.PERSON_INSTANT_TRIAL_ALERTS
        maybe = set(
            User.objects
            .filter(id__in=user_ids, is_pro=True)
            .values_list("id", flat=True)
        ) | set(
            FeatureOverride.objects
            .filter(user_id__in=user_ids, feature__key=key)
            .values_list("user_id", flat=True)
        )
        if not maybe:
            return set()

        return {
            user.id
            for user in User.objects.filter(id__in=maybe)
            if entitlements.is_enabled(entitlements.account_for_user(user), key)
        }

    @staticmethod
    def _under_daily_cap(user_ids, now):
        """Those of ``user_ids`` sent fewer than INSTANT_DAILY_CAP instant
        alerts so far today (IST). Two trials matched at the same moment can
        each see 9 and both send: the cap is a courtesy, not a contract."""
        if not user_ids:
            return set()
        sent_today = dict(
            TrialAlert.objects
            .filter(
                user_id__in=user_ids,
                channel=TrialAlert.Channel.INSTANT,
                state=TrialAlert.State.SENT,
                sent_at__gte=alert_day_start(now),
            )
            .values("user_id")
            .annotate(sent=Count("id"))
            .values_list("user_id", "sent")
        )
        return {
            user_id for user_id in user_ids
            if sent_today.get(user_id, 0) < INSTANT_DAILY_CAP
        }

    @staticmethod
    def _send_instant(recruitment, now):
        """
        Push every pending instant row of this trial, each behind its own
        claim. Picks up the rows a previous run inserted and never got to.
        """
        counts = Counter()
        pending = list(
            TrialAlert.objects
            .filter(
                recruitment_id=recruitment.id,
                channel=TrialAlert.Channel.INSTANT,
                state=TrialAlert.State.PENDING,
            )
            .values_list("id", "user_id", "reasons")
        )
        if not pending:
            return counts

        users = {
            user.id: user
            for user in User.objects.filter(
                id__in=[user_id for _, user_id, _ in pending], is_active=True
            )
        }
        for alert_id, user_id, reasons in pending:
            user = users.get(user_id)
            if user is None:
                counts["instant_skipped"] += TrialAlert.objects.filter(
                    id=alert_id, state=TrialAlert.State.PENDING
                ).update(state=TrialAlert.State.SKIPPED)
                continue

            claimed = TrialAlert.objects.filter(
                id=alert_id, state=TrialAlert.State.PENDING
            ).update(state=TrialAlert.State.SENT, sent_at=now)
            if claimed != 1:
                continue

            # Claimed means sent, even if the notification fails below: at
            # most once, like every other sender.
            try:
                NotificationService.trial_match(
                    actor_org=recruitment.organization,
                    recipient_user=user,
                    recruitment=recruitment,
                    reasons=reasons,
                )
                counts["instant_sent"] += 1
            except Exception:
                counts["instant_failed"] += 1
                logger.exception(
                    f"TrialAlertService | instant failed | alert={alert_id}"
                )
        return counts

    # ------------------------------------------------------------ #
    # THE EVENING DIGEST
    # ------------------------------------------------------------ #

    @classmethod
    def send_digests(cls, now=None):
        """
        One TRIAL_DIGEST per player with pending digest rows, then delete
        rows past ALERT_RETENTION. A player's failure is logged and the run
        carries on. Returns counts. Safe to run twice: claimed rows are sent,
        and a player already sent today's digest is left for tomorrow.
        """
        now = now or timezone.now()
        counts = Counter()

        user_ids = list(
            TrialAlert.objects
            .filter(
                state=TrialAlert.State.PENDING,
                channel=TrialAlert.Channel.DIGEST,
            )
            .order_by("user_id")
            .values_list("user_id", flat=True)
            .distinct()
        )
        for start in range(0, len(user_ids), DIGEST_CHUNK_USERS):
            chunk = user_ids[start: start + DIGEST_CHUNK_USERS]
            try:
                cls._digest_chunk(chunk, now, counts)
            except Exception:
                counts["chunks_failed"] += 1
                logger.exception(
                    f"TrialAlertService | digest chunk failed | "
                    f"users={len(chunk)}"
                )

        counts["deleted"] = cls.purge_old_alerts(now)
        logger.info(f"TrialAlertService | digests | {dict(counts)}")
        return counts

    @classmethod
    def _digest_chunk(cls, user_ids, now, counts):
        """Everything the per-player checks need, read once for the chunk."""
        day = alert_day(now)

        rows = list(
            TrialAlert.objects
            .filter(
                user_id__in=user_ids,
                state=TrialAlert.State.PENDING,
                channel=TrialAlert.Channel.DIGEST,
            )
            .select_related("user", "recruitment__organization")
            .order_by("-created_at", "-id")
        )
        if not rows:
            return

        org_ids = {row.recruitment.organization_id for row in rows}
        recruitment_ids = {row.recruitment_id for row in rows}

        state = {
            "now": now,
            "day": day,
            "follows": set(
                Follow.objects
                .filter(
                    follower_user_id__in=user_ids,
                    following_org_id__in=org_ids,
                )
                .values_list("follower_user_id", "following_org_id")
            ),
            "applied": set(
                RecruitmentApplication.objects
                .filter(
                    applicant_id__in=user_ids,
                    recruitment_id__in=recruitment_ids,
                )
                .values_list("applicant_id", "recruitment_id")
            ),
            "disabled": set(
                TrialAlertSettings.objects
                .filter(user_id__in=user_ids, enabled=False)
                .values_list("user_id", flat=True)
            ),
            "blocked": cls._blocked_pairs(user_ids, org_ids),
            "sent_today": set(
                Notification.objects
                .filter(dedup_key__in=[
                    f"trial_digest:{user_id}:{day.isoformat()}"
                    for user_id in user_ids
                ])
                .values_list("recipient_user_id", flat=True)
            ),
            "refusals": {},
        }

        by_user = {}
        for row in rows:
            by_user.setdefault(row.user_id, []).append(row)

        for user_id, alerts in by_user.items():
            try:
                cls._digest_one(user_id, alerts, state, counts)
            except Exception:
                counts["failed"] += 1
                logger.exception(
                    f"TrialAlertService | digest failed | user={user_id}"
                )

    @staticmethod
    def _blocked_pairs(user_ids, org_ids):
        """(user_id, org_id) for every block either way between them."""
        pairs = set()
        for blocker_user, blocker_org, blocked_user, blocked_org in (
            Block.objects
            .filter(
                Q(blocker_user_id__in=user_ids, blocked_org_id__in=org_ids)
                | Q(blocked_user_id__in=user_ids, blocker_org_id__in=org_ids)
            )
            .values_list(
                "blocker_user_id", "blocker_org_id",
                "blocked_user_id", "blocked_org_id",
            )
        ):
            if blocker_user and blocked_org:
                pairs.add((blocker_user, blocked_org))
            elif blocked_user and blocker_org:
                pairs.add((blocked_user, blocker_org))
        return pairs

    @classmethod
    def _digest_one(cls, user_id, alerts, state, counts):
        """Skip what is no longer good, claim the rest, send one digest."""
        now = state["now"]

        if user_id in state["sent_today"]:
            # Today's digest already went (a re-run): these wait for
            # tomorrow's rather than being claimed with nowhere to go.
            counts["already_sent_today"] += 1
            return

        stale, good = [], []
        for alert in alerts:
            if cls._is_stale(alert, state):
                stale.append(alert.id)
            else:
                good.append(alert)

        if stale:
            counts["skipped"] += TrialAlert.objects.filter(
                id__in=stale, state=TrialAlert.State.PENDING
            ).update(state=TrialAlert.State.SKIPPED)
        if not good:
            return

        good_ids = [alert.id for alert in good]
        claimed = TrialAlert.objects.filter(
            id__in=good_ids, state=TrialAlert.State.PENDING
        ).update(state=TrialAlert.State.SENT, sent_at=now)
        if claimed == 0:
            return
        if claimed != len(good):
            # Another run took some of them. Ours are the ones stamped with
            # this run's exact ``now``.
            ours = set(
                TrialAlert.objects
                .filter(id__in=good_ids, sent_at=now)
                .values_list("id", flat=True)
            )
            good = [alert for alert in good if alert.id in ours]
            if not good:
                return

        NotificationService.trial_digest(alerts[0].user, good, state["day"])
        counts["digests"] += 1
        counts["digest_rows"] += len(good)

    @staticmethod
    def _is_stale(alert, state):
        """
        True when this pending row should no longer be sent: the trial
        stopped accepting (or went private), a followers-only trial they no
        longer follow, they applied, they turned alerts off, the row is older
        than DIGEST_MAX_AGE, the account is gone or guardian-locked, or a
        block now stands between them and the club.
        """
        user = alert.user
        recruitment = alert.recruitment
        pair = (alert.user_id, recruitment.organization_id)

        if not user.is_active or user.guardian_consent_status in BLOCKING_STATUSES:
            return True
        if alert.user_id in state["disabled"]:
            return True
        if alert.created_at < state["now"] - DIGEST_MAX_AGE:
            return True

        refusals = state["refusals"]
        if recruitment.id not in refusals:
            refusals[recruitment.id] = refusal_reason(recruitment, state["now"])
        if refusals[recruitment.id] is not None:
            return True

        if (
            recruitment.visibility == Recruitment.Visibility.FOLLOWERS_ONLY
            and pair not in state["follows"]
        ):
            return True
        if (alert.user_id, recruitment.id) in state["applied"]:
            return True
        if pair in state["blocked"]:
            return True
        return False

    # ------------------------------------------------------------ #
    # RETENTION
    # ------------------------------------------------------------ #

    @staticmethod
    def purge_old_alerts(now=None):
        """Delete rows written more than ALERT_RETENTION ago, in batches.
        Returns how many went."""
        cutoff = (now or timezone.now()) - ALERT_RETENTION
        deleted = 0
        while True:
            ids = list(
                TrialAlert.objects
                .filter(created_at__lt=cutoff)
                .values_list("id", flat=True)[:PURGE_BATCH]
            )
            if not ids:
                return deleted
            deleted += TrialAlert.objects.filter(id__in=ids).delete()[0]
