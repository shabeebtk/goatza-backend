"""
Seed the training catalogs: categories, equipment and goals.

ADDING ONE = an entry below and a re-run. Zero code: the client reads them
from /training/catalog.

Re-runnable (the seed_facility_catalog style). It writes ONLY the fields
listed here (name, icon, order, is_active=True, and the SPORTS LIST) through
update_or_create on the key, and never deletes a row. A re-run therefore puts
those fields back to what this file says: a lasting change belongs here.

Football rows are skipped with a warning when no Sport named "Football"
exists (name__iexact), e.g. on a fresh database before the sports are added.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.sports.models import Sport
from apps.training.models import TrainingCategory, TrainingEquipment, TrainingGoal

FOOTBALL = "Football"
EVERY = None  # every sport: an empty sports list

# (key, name, icon)
CATEGORIES = {
    FOOTBALL: [
        ("ball_mastery", "Ball mastery", "mdi:soccer"),
        ("dribbling", "Dribbling & 1v1", "mdi:run-fast"),
        ("passing", "Passing & first touch", "mdi:swap-horizontal"),
        ("shooting", "Shooting & finishing", "mdi:target"),
        ("speed_agility", "Speed & agility", "mdi:lightning-bolt"),
        ("goalkeeping", "Goalkeeping", "mdi:hand-back-left"),
    ],
    EVERY: [
        ("strength", "Strength", "mdi:dumbbell"),
        ("conditioning", "Conditioning", "mdi:heart-pulse"),
        ("warmup", "Warm-up & mobility", "mdi:human-handsup"),
        ("recovery", "Recovery & stretching", "mdi:yoga"),
    ],
}

EQUIPMENT = {
    EVERY: [
        ("ball", "Ball", "mdi:soccer"),
        ("cones", "Cones", "mdi:traffic-cone"),
        ("ladder", "Agility ladder", "mdi:ladder"),
        ("wall", "Wall or rebounder", "mdi:wall"),
        ("goal", "Goal", "mdi:soccer-field"),
        ("hurdles", "Mini hurdles", "mdi:gate"),
        ("poles", "Poles", "mdi:flag-variant"),
        ("dumbbells", "Dumbbells", "mdi:dumbbell"),
        ("kettlebell", "Kettlebell", "mdi:kettlebell"),
        ("band", "Resistance band", "mdi:resistor"),
        ("pullup_bar", "Pull-up bar", "mdi:minus"),
        ("bench", "Bench or box", "mdi:table-furniture"),
        ("mat", "Mat", "mdi:rug"),
        ("rope", "Jump rope", "mdi:jump-rope"),
    ],
}

# (key, name)
GOALS = {
    FOOTBALL: [
        ("ball_control", "Ball control"),
        ("dribbling", "Dribbling & 1v1"),
        ("passing", "Passing & first touch"),
        ("shooting", "Shooting & finishing"),
        ("weak_foot", "Weak foot"),
        ("goalkeeping", "Goalkeeping"),
    ],
    EVERY: [
        ("speed", "Speed & agility"),
        ("fitness", "Fitness & stamina"),
        ("strength", "Strength"),
        ("comeback", "Get back into it"),
        # Trials exist in every sport.
        ("trial_ready", "Get trial-ready"),
    ],
}


class Command(BaseCommand):
    help = "Seed training categories, equipment and goals (idempotent)"

    @transaction.atomic
    def handle(self, *args, **options):
        football = Sport.objects.filter(name__iexact=FOOTBALL).first()
        if football is None:
            self.stdout.write(self.style.WARNING(
                'No sport named "Football": its categories and goals were skipped.'
            ))
        self.sports = {FOOTBALL: football, EVERY: None}
        self.created = self.updated = self.unchanged = self.skipped = 0

        order = 0
        for group, rows in CATEGORIES.items():
            for key, name, icon in rows:
                order += 1
                self._put(TrainingCategory, group, key, order, name=name, icon=icon)

        order = 0
        for group, rows in EQUIPMENT.items():
            for key, name, icon in rows:
                order += 1
                self._put(TrainingEquipment, group, key, order, name=name, icon=icon)

        order = 0
        for group, rows in GOALS.items():
            for key, name in rows:
                order += 1
                self._put(TrainingGoal, group, key, order, name=name)

        self.stdout.write(self.style.SUCCESS(
            f"Training catalog seeded: {self.created} created, "
            f"{self.updated} updated, {self.unchanged} unchanged, "
            f"{self.skipped} skipped."
        ))

    def _put(self, model, group, key, order, **fields):
        if group is not EVERY and self.sports[group] is None:
            self.skipped += 1
            return
        values = {**fields, "order": order * 10, "is_active": True}
        sport = self.sports[group]
        wanted = {sport.id} if sport is not None else set()

        row = model.objects.filter(key=key).first()
        if row is None:
            row = model.objects.create(key=key, **values)
            row.sports.set(wanted)
            self.created += 1
            return

        changed = False
        if any(getattr(row, name) != value for name, value in values.items()):
            for name, value in values.items():
                setattr(row, name, value)
            row.save()
            changed = True
        if set(row.sports.values_list("id", flat=True)) != wanted:
            row.sports.set(wanted)
            changed = True
        if changed:
            self.updated += 1
        else:
            self.unchanged += 1
