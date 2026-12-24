"""
Seed the library's 3D drill animations from ``apps/training/data/drill_animations.json``
(slug → movement data, the shape in ``apps/training/animation.py``).

One "3D" row per library exercise, matched by slug. A new row starts switched
OFF, so nothing changes for players until it is turned on in the admin or
through the connector. Re-runnable and safe in a deploy's start command: a row
that exists is left alone (its data, poster and switch may have been changed
since) unless ``--update`` is given, which rewrites the data only. A slug that
is not in the library is reported and skipped.
"""

import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.training.models import Exercise, ExerciseMedia

DATA = Path(__file__).resolve().parents[2] / "data" / "drill_animations.json"


class Command(BaseCommand):
    help = "Create the first 3D drill animations (switched off)."

    def add_arguments(self, parser):
        parser.add_argument("--update", action="store_true", help="Rewrite the movement data of rows that exist.")
        parser.add_argument("--activate", action="store_true", help="Also switch on the rows this run creates or updates.")

    def handle(self, *args, update, activate, **options):
        counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
        kind, label = ExerciseMedia.Kind.ANIMATION, ExerciseMedia.ANIMATION_LABEL
        for slug, data in json.loads(DATA.read_text(encoding="utf-8")).items():
            exercise = Exercise.objects.filter(owner__isnull=True, slug=slug, is_deleted=False).first()
            if exercise is None:
                result, note = "skipped", " (not in the library)"
            else:
                result, note = self._one(exercise, kind, label, data, update, activate)
            counts[result] += 1
            self.stdout.write(f"{result} {slug}{note}")
        self.stdout.write(self.style.SUCCESS(
            "drill animations: " + ", ".join(f"{count} {name}" for name, count in counts.items())
        ))

    def _one(self, exercise, kind, label, data, update, activate):
        row = exercise.media.filter(kind=kind, label=label).first()
        if row is not None and not update:
            return "unchanged", ""
        created = row is None
        if created:
            last = exercise.media.order_by("-order").values_list("order", flat=True).first()
            row = ExerciseMedia(
                exercise=exercise, kind=kind, label=label, is_active=False,
                order=0 if last is None else last + 1,
            )
        row.animation = data
        if activate:
            row.is_active = True
        try:
            with transaction.atomic():
                row.save()
        except ValidationError as exc:
            return "skipped", f" ({' '.join(exc.messages)})"
        return ("created" if created else "updated"), ""
