"""
Seed Goatza's badges.

ADDING ONE = a row below and a re-run (or the admin). Zero code while its
counter exists (``apps/badges/counters.py``).

Re-runnable (the seed_training_catalog style). update_or_create on the key:
it writes ONLY the fields listed here (name, description, icon, units,
counter, param, order, is_active=True), the SPORTS LIST, and the TIERS
(replaced by the listed ones when they differ), and never deletes a badge. A
re-run therefore puts those back to what this file says: a lasting change
belongs here.

Football rows are skipped with a warning when no Sport named "Football"
exists (name__iexact), and a category badge whose category isn't there yet
(run seed_training_catalog first) is skipped the same way.

Existing players earn a new or changed badge at their next evaluation; run
``evaluate_badges`` to award it now.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.badges import counters
from apps.badges.models import TIER_RANK, Badge, BadgeTier
from apps.sports.models import Sport

FOOTBALL = "Football"
EVERY = None  # every sport: an empty sports list

# key, name, description, icon, counter, param, sports, tiers, (unit, singular)
BADGES = [
    ("first_session", "First session", "Log your first session", "mdi:flag-checkered",
     "training_sessions", "", EVERY, {"bronze": 1}, ("sessions", "session")),
    ("sessions", "Committed", "Sessions logged", "mdi:calendar-check",
     "training_sessions", "", EVERY, {"bronze": 10, "silver": 50, "gold": 150},
     ("sessions", "session")),
    ("hours", "Hours in", "Hours trained", "mdi:timer-sand",
     "training_hours", "", EVERY, {"bronze": 10, "silver": 50, "gold": 200},
     ("hours", "hour")),
    ("streak", "On a roll", "Active weeks in a row, training or matches", "mdi:fire",
     "longest_streak_weeks", "", EVERY, {"bronze": 4, "silver": 12, "gold": 26},
     ("weeks", "week")),
    ("bests", "Record breaker", "New personal bests", "mdi:trophy",
     "new_bests", "", EVERY, {"bronze": 5, "silver": 25, "gold": 100},
     ("new bests", "new best")),
    ("explorer", "Explorer", "Different drills tried", "mdi:compass-outline",
     "distinct_exercises", "", EVERY, {"bronze": 10, "silver": 25, "gold": 50},
     ("drills", "drill")),
    ("program_finisher", "Program finisher", "Programs completed", "mdi:stairs-up",
     "programs_completed", "", EVERY, {"bronze": 1, "silver": 3, "gold": 10},
     ("programs", "program")),
    ("ball_master", "Ball master", "Ball-mastery touches", "mdi:soccer",
     "category_count", "ball_mastery", FOOTBALL,
     {"bronze": 1000, "silver": 10000, "gold": 50000}, ("touches", "touch")),
    ("sharpshooter", "Sharpshooter", "Shots on target in drills", "mdi:target",
     "category_made", "shooting", FOOTBALL,
     {"bronze": 50, "silver": 250, "gold": 1000},
     ("shots on target", "shot on target")),
    # The Match diary. Goals and what follows from them are football's; a
    # match played and a player-of-the-match award are every sport's.
    ("matchday", "Matchday", "Matches played", "mdi:soccer-field",
     "matches_played", "", EVERY, {"bronze": 10, "silver": 50, "gold": 150},
     ("matches", "match")),
    ("goal_getter", "Goal getter", "Goals scored in matches", "mdi:soccer",
     "match_goals", "", FOOTBALL, {"bronze": 5, "silver": 25, "gold": 75},
     ("goals", "goal")),
    ("playmaker", "Playmaker", "Assists in matches", "mdi:handshake",
     "match_assists", "", FOOTBALL, {"bronze": 5, "silver": 25, "gold": 75},
     ("assists", "assist")),
    ("hat_trick_hero", "Hat-trick hero", "Matches with 3 or more goals",
     "mdi:fire-circle", "hat_tricks", "", FOOTBALL,
     {"bronze": 1, "silver": 3, "gold": 10}, ("hat-tricks", "hat-trick")),
    ("the_wall", "The wall", "Clean sheets as a goalkeeper or defender",
     "mdi:shield", "clean_sheets", "", FOOTBALL,
     {"bronze": 5, "silver": 15, "gold": 40}, ("clean sheets", "clean sheet")),
    ("star_player", "Star player", "Player of the match awards",
     "mdi:star-circle", "player_of_match", "", EVERY,
     {"bronze": 1, "silver": 5, "gold": 15}, ("awards", "award")),
]


class Command(BaseCommand):
    help = "Seed Goatza's badges and their tiers (idempotent)"

    @transaction.atomic
    def handle(self, *args, **options):
        football = Sport.objects.filter(name__iexact=FOOTBALL).first()
        if football is None:
            self.stdout.write(self.style.WARNING(
                'No sport named "Football": its badges were skipped.'
            ))
        self.sports = {FOOTBALL: football, EVERY: None}
        self.created = self.updated = self.unchanged = self.skipped = 0

        for order, row in enumerate(BADGES, start=1):
            self._put(order, *row)

        self.stdout.write(self.style.SUCCESS(
            f"Badges seeded: {self.created} created, {self.updated} updated, "
            f"{self.unchanged} unchanged, {self.skipped} skipped."
        ))

    def _put(self, order, key, name, description, icon, counter, param, group, tiers, units):
        if group is not EVERY and self.sports[group] is None:
            self.skipped += 1
            return
        check = counters.get(counter).check_param
        problem = check(param) if (param and check is not None) else None
        if problem:
            self.stdout.write(self.style.WARNING(
                f"{key}: {problem} Skipped (run seed_training_catalog first)."
            ))
            self.skipped += 1
            return

        unit, unit_singular = units
        values = {
            "name": name, "description": description, "icon": icon,
            "unit": unit, "unit_singular": unit_singular,
            "counter": counter, "param": param,
            "order": order * 10, "is_active": True,
        }
        sport = self.sports[group]
        wanted_sports = {sport.id} if sport is not None else set()
        wanted_tiers = dict(tiers)

        badge = Badge.objects.filter(key=key).first()
        if badge is None:
            badge = Badge.objects.create(key=key, **values)
            badge.sports.set(wanted_sports)
            self._set_tiers(badge, wanted_tiers)
            self.created += 1
            return

        changed = False
        if any(getattr(badge, field) != value for field, value in values.items()):
            for field, value in values.items():
                setattr(badge, field, value)
            badge.save()
            changed = True
        if set(badge.sports.values_list("id", flat=True)) != wanted_sports:
            badge.sports.set(wanted_sports)
            changed = True
        stored = dict(badge.tiers.values_list("tier", "threshold"))
        if stored != wanted_tiers:
            self._set_tiers(badge, wanted_tiers)
            changed = True
        if changed:
            self.updated += 1
        else:
            self.unchanged += 1

    @staticmethod
    def _set_tiers(badge, wanted):
        """
        Replace the tiers with ``wanted``. Deleted and re-created bronze first,
        so every row's rising check sees only the tiers below it (a UserBadge
        stores the tier's NAME, so nothing earned points at these rows).
        """
        badge.tiers.all().delete()
        for tier in sorted(wanted, key=TIER_RANK.__getitem__):
            BadgeTier.objects.create(badge=badge, tier=tier, threshold=wanted[tier])
