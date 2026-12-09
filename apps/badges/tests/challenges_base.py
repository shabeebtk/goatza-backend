"""
Shared fixtures for the challenge tests: the badge fixtures (real views and
services, only the clock mocked) plus a challenge maker.

Every date is relative to the player's today. A player with no training
settings lives in the server's zone (UTC), so ``self.today`` is theirs.
"""

import datetime

from apps.badges.models import Challenge, ChallengeEntry, UserBadge
from apps.badges.services.challenge_service import ChallengeService
from apps.badges.tests.base import BADGES, BadgesTestBase

CHALLENGES = f"{BADGES}/challenges"


def challenge_url(slug=None, suffix=""):
    if slug is None:
        return CHALLENGES
    return f"{CHALLENGES}/{slug}{suffix}"


class ChallengesTestBase(BadgesTestBase):

    def day(self, offset):
        """``self.today`` moved by ``offset`` days."""
        return self.today + datetime.timedelta(days=offset)

    def make_challenge(self, slug="kickoff", *, start=-5, end=5, target=3,
                       counter="training_sessions", param="", sports=(), published=True,
                       order=0, name=None, sync=True, **fields):
        """A challenge from ``today + start`` to ``today + end``, with its badge (``sync``)."""
        challenge = Challenge(
            slug=slug, name=name or slug.replace("-", " ").title(),
            description="Train a lot.", icon="mdi:rocket-launch-outline",
            counter=counter, param=param, target=target,
            unit="sessions", unit_singular="session",
            starts_on=self.day(start), ends_on=self.day(end),
            is_published=published, order=order, **fields,
        )
        challenge.save()
        if sports:
            challenge.sports.set(sports)
        if sync:
            ChallengeService.sync_badge(challenge)
        return challenge

    # ---- join / leave through the real views ----

    def join(self, slug, user=None):
        if user is not None:
            self.auth(user)
        return self.client.post(challenge_url(slug, "/join"), {}, format="json")

    def joined(self, slug, user=None):
        response = self.join(slug, user)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def leave(self, slug):
        return self.client.post(challenge_url(slug, "/leave"), {}, format="json")

    def enter(self, challenge, user=None, **fields):
        """An entry straight into the table (no evaluation), for read tests."""
        from django.utils import timezone

        fields.setdefault("joined_at", timezone.now())
        entry = ChallengeEntry(user=user or self.player, challenge=challenge, **fields)
        entry.save()
        return entry

    def entry(self, challenge, user=None):
        return ChallengeEntry.objects.filter(user=user or self.player, challenge=challenge).first()

    def sessions_on(self, *offsets, user=None):
        """One bare session per offset (no hook: nothing evaluated)."""
        return [self.quick_session(local_date=self.day(offset), user=user) for offset in offsets]

    def has_badge(self, challenge, user=None):
        return UserBadge.objects.filter(user=user or self.player, badge=challenge.badge).exists()

    # ---- reads ----

    def challenges(self):
        response = self.client.get(CHALLENGES)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def challenge(self, slug):
        response = self.client.get(challenge_url(slug))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def slugs(self, views):
        return [view["slug"] for view in views]
