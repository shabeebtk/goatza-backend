"""
Seed Goatza's challenges.

ADDING ONE = a row below and a re-run (or the admin). Zero code while its
counter exists and is windowable (``apps/badges/counters.py``).

Re-runnable (the seed_badges style). Upserted on the slug: it writes ONLY the
fields listed here and the SPORTS LIST (sport names; empty = every sport),
never deletes a challenge, and runs ``ChallengeService.sync_badge`` on every
row so the reward badge exists and matches. A re-run puts those fields back
to what this file says: a lasting change belongs here. A row naming a sport
that doesn't exist is skipped with a warning.
"""

import datetime

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.badges.models import Challenge
from apps.badges.services.challenge_service import ChallengeService
from apps.sports.models import Sport

EVERY = ()  # every sport: an empty list of sport names

CHALLENGES = [
    {
        "slug": "january-kickoff",
        "name": "January Kickoff",
        "description": "Train 12 sessions in January. Every session counts, live or logged.",
        "icon": "mdi:rocket-launch-outline",
        "counter": "training_sessions",
        "param": "",
        "target": 12,
        "unit": "sessions",
        "unit_singular": "session",
        "starts_on": datetime.date(2027, 1, 1),
        "ends_on": datetime.date(2027, 1, 31),
        "sports": EVERY,
        "is_published": True,
        "order": 0,
    },
]


class Command(BaseCommand):
    help = "Seed Goatza's challenges and their reward badges (idempotent)"

    @transaction.atomic
    def handle(self, *args, **options):
        counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
        for row in CHALLENGES:
            counts[self._put(dict(row))] += 1
        self.stdout.write(self.style.SUCCESS(
            f"Challenges seeded: {counts['created']} created, {counts['updated']} updated, "
            f"{counts['unchanged']} unchanged, {counts['skipped']} skipped."
        ))

    def _put(self, row) -> str:
        slug = row.pop("slug")
        names = list(row.pop("sports"))
        sports = [Sport.objects.filter(name__iexact=name).first() for name in names]
        if any(sport is None for sport in sports):
            self.stdout.write(self.style.WARNING(
                f"{slug}: a sport in {names} doesn't exist. Skipped."
            ))
            return "skipped"
        wanted_sports = {sport.id for sport in sports}

        challenge = Challenge.objects.filter(slug=slug).first()
        if challenge is None:
            challenge = Challenge(slug=slug, **row)
            challenge.save()
            challenge.sports.set(wanted_sports)
            outcome = "created"
        else:
            outcome = "unchanged"
            if any(getattr(challenge, field) != value for field, value in row.items()):
                for field, value in row.items():
                    setattr(challenge, field, value)
                challenge.save()
                outcome = "updated"
            if set(challenge.sports.values_list("id", flat=True)) != wanted_sports:
                challenge.sports.set(wanted_sports)
                outcome = "updated"
        ChallengeService.sync_badge(challenge)
        return outcome
