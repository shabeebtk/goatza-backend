"""
Import Goatza's training library from a JSON file:

    python manage.py import_training_library <path> [--dry-run] [--publish]

Upserts LIBRARY exercises, OFFICIAL routines and PROGRAMS by slug, in one
transaction. Never deletes an exercise, a routine or a program. Prints
created / updated / skipped, with the reason for every skipped row (and every
kept program day or week). ``--dry-run`` rolls everything back.
``--publish`` sets ``is_published=True`` on rows it CREATES (existing rows
keep their flag).

Every model rule applies (full_clean on save), and so do the cross-row rules
(``apps/training/sports.py``): a category that covers the exercise's sports,
positions of the exercise's sports, an official routine whose every item
covers its sports; and the program rules (``apps/training/program_rules.py``).
A failing row is skipped with its reason; the rest go in.

The shape (``"version": 1``)::

    {"version": 1,
     "exercises": [{
        "slug", "name", "sports": ["Football"] ([] = every sport),
        "category": "<key>", "level", "measure", "per_side", "spaces": [...],
        "equipment": ["<key>"...], "needs_partner", "focus": [...],
        "positions": [{"sport", "name"}], "summary", "steps", "cues",
        "mistakes", "easier": "<slug>", "harder": "<slug>",
        "defaults": {"sets", "reps", "seconds", "count", "distance_m",
                     "attempts", "weight_kg", "rest_seconds"},
        "access": "free"|"pro", "order",
        "media": [{"kind": "youtube", "label", "youtube_id", "start_seconds",
                   "end_seconds", "credit", "source_url"},
                  {"kind": "animation", "label" ("3D"), "animation": {...}
                   (apps/training/animation.py), "is_active"}]}],
     "routines": [{
        "slug", "name", "description", "sports", "focus", "level", "access",
        "goals": ["<key>"...], "order",
        "items": [{"exercise": "<slug>", "group", "sets", "reps", "seconds",
                   "count", "distance_m", "attempts", "weight_kg",
                   "rest_seconds", "notes"}]}],
     "programs": [{
        "slug", "name", "summary", "description", "sports" ([] = every sport),
        "level", "access", "goals": ["<key>"...], "order", "days_per_week",
        "weeks": [{"number", "title", "notes",
                   "days": [{"routine": "<slug>", "title"?, "notes"?}]}]}]}

YouTube media merge by ``youtube_id``, 3D animations by ``label``; uploaded
files (an animation's poster too) are never touched.
A routine's items are REPLACED on update. ``easier`` / ``harder`` are
resolved after every exercise row exists. Programs come after the routines,
so a program can use a routine created by the same file (``--publish``
publishes both).

A PROGRAM is updated IN PLACE, because players' progress points at its days:
weeks are matched by ``number`` and days by (week, position in ``days``, 1..n),
updated and added. A week or day that is no longer in the file is removed
only when nothing references it (no completions, nobody's current day);
otherwise it is KEPT (a week with all its days) and reported ("kept: has
completions"). The program's final shape must then pass every rule, or the
whole program row is rolled back and skipped. A day's title and notes, and a
week's title and notes, are what the file says (absent = blank).
"""

import json

from django.core.management.base import BaseCommand, CommandError

from apps.training.services.library_import import LibraryImportError, import_library


class Command(BaseCommand):
    help = "Import library exercises, official routines and programs from JSON (upsert by slug)"

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--dry-run", action="store_true", help="Roll everything back")
        parser.add_argument(
            "--publish", action="store_true",
            help="Publish the rows this run creates (existing rows keep their flag)",
        )

    def handle(self, *args, **options):
        try:
            with open(options["path"], encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"Can't read {options['path']}: {exc}")
        try:
            report = import_library(
                data, dry_run=options["dry_run"], publish=options["publish"]
            )
        except LibraryImportError as exc:
            raise CommandError(str(exc))

        for line in report["reasons"]:
            self.stdout.write(self.style.WARNING(line))
        for kind, counts in report["counts"].items():
            self.stdout.write(
                f"{kind}: {counts['created']} created, {counts['updated']} "
                f"updated, {counts['skipped']} skipped"
            )
        if options["dry_run"]:
            self.stdout.write(self.style.NOTICE("Dry run: nothing was written."))
        else:
            self.stdout.write(self.style.SUCCESS("Import finished."))
