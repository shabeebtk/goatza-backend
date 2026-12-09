import json
import os
import tempfile
from decimal import Decimal
from types import SimpleNamespace
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from apps.sports.models import Sport
from apps.training import catalog
from apps.training.models import (
    Exercise,
    ExerciseMedia,
    TrainingCategory,
    TrainingEquipment,
    TrainingGoal,
    TrainingRoutine,
)
from apps.training.services.media_service import ExerciseMediaService
from services.storage.paths import training_media_key

STARTER = os.path.join("apps", "training", "data", "library_starter.json")
MEDIA = "https://media.example.com"


def run(*args):
    out = StringIO()
    call_command(*args, stdout=out)
    return out.getvalue()


class SeedCatalogTests(TestCase):

    def test_without_football_only_the_every_sport_rows_are_seeded(self):
        output = run("seed_training_catalog")
        self.assertFalse(TrainingCategory.objects.filter(key="ball_mastery").exists())
        self.assertTrue(TrainingCategory.objects.filter(key="strength").exists())
        self.assertIn("skipped", output.lower())

    def test_seeding_is_idempotent(self):
        football = Sport.objects.create(name="Football", icon_name="mdi:soccer")
        run("seed_training_catalog")
        counts = (TrainingCategory.objects.count(), TrainingEquipment.objects.count(),
                  TrainingGoal.objects.count())
        self.assertEqual(counts, (10, 14, 11))
        self.assertEqual(
            list(TrainingCategory.objects.get(key="ball_mastery").sports.all()), [football]
        )
        self.assertFalse(TrainingCategory.objects.get(key="strength").sports.exists())

        TrainingCategory.objects.filter(key="strength").update(name="Edited")
        output = run("seed_training_catalog")
        self.assertEqual(
            (TrainingCategory.objects.count(), TrainingEquipment.objects.count(),
             TrainingGoal.objects.count()),
            counts,
        )
        self.assertEqual(TrainingCategory.objects.get(key="strength").name, "Strength")
        self.assertIn("updated", output)


class ImportLibraryTests(TestCase):

    def setUp(self):
        Sport.objects.create(name="Football", icon_name="mdi:soccer")
        run("seed_training_catalog")

    def test_the_starter_library_imports_and_publishes_what_it_creates(self):
        output = run("import_training_library", STARTER, "--publish")
        self.assertIn("exercises: 12 created, 0 updated, 0 skipped", output)
        self.assertIn("routines: 2 created, 0 updated, 0 skipped", output)
        self.assertEqual(Exercise.objects.filter(owner__isnull=True, is_published=True).count(), 12)
        self.assertEqual(TrainingRoutine.objects.filter(owner__isnull=True, is_published=True).count(), 2)
        routine = TrainingRoutine.objects.get(slug="ball-mastery-basics")
        self.assertTrue(routine.items.exists())

        # again: everything updated, nothing new; an unpublished row stays so
        Exercise.objects.filter(slug="juggling").update(is_published=False)
        output = run("import_training_library", STARTER, "--publish")
        self.assertIn("exercises: 0 created, 12 updated, 0 skipped", output)
        self.assertFalse(Exercise.objects.get(slug="juggling").is_published)

    def test_dry_run_writes_nothing(self):
        output = run("import_training_library", STARTER, "--dry-run")
        self.assertIn("Dry run", output)
        self.assertFalse(Exercise.objects.exists())
        self.assertFalse(TrainingRoutine.objects.exists())

    def test_a_bad_row_is_reported_and_skipped(self):
        data = {"version": 1, "exercises": [
            {"slug": "good-one", "name": "Good one", "category": "strength", "measure": "reps",
             "level": "beginner", "sports": [], "defaults": {"reps": 10}},
            {"slug": "bad-one", "name": "Bad one", "category": "nope", "measure": "reps",
             "level": "beginner"},
        ]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(data, handle)
        self.addCleanup(os.unlink, handle.name)
        output = run("import_training_library", handle.name)
        self.assertIn("exercises: 1 created, 0 updated, 1 skipped", output)
        self.assertIn("bad-one", output)
        self.assertTrue(Exercise.objects.filter(slug="good-one", is_published=False).exists())

    def test_a_file_without_version_one_is_refused(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump({"exercises": []}, handle)
        self.addCleanup(os.unlink, handle.name)
        with self.assertRaises(CommandError):
            run("import_training_library", handle.name)


@override_settings(MEDIA_PUBLIC_BASE_URL=MEDIA)
class ExerciseMediaTests(TestCase):

    def setUp(self):
        run("seed_training_catalog")
        self.exercise = Exercise(slug="squats", name="Squats", level="beginner",
                                 category=TrainingCategory.objects.get(key="strength"),
                                 measure="reps", is_published=True, default_reps=10)
        self.exercise.save()

    def test_the_key_is_under_the_exercise(self):
        key = training_media_key(self.exercise.id, "mp4")
        self.assertRegex(key, rf"^training/exercises/{self.exercise.id}/[0-9a-f]{{32}}\.mp4$")

    def test_validation(self):
        video = SimpleUploadedFile("a.mov", b"x", content_type="video/quicktime")
        with self.assertRaises(ValidationError):
            ExerciseMediaService.validate("video", video, role="file")
        big = SimpleUploadedFile("a.jpg", b"x" * (5 * 1024 * 1024 + 1), content_type="image/jpeg")
        with self.assertRaises(ValidationError):
            ExerciseMediaService.validate("image", big, role="file")

    def test_attach_uploads_and_deletes_the_replaced_object_after_commit(self):
        storage = MagicMock()
        media = ExerciseMedia(exercise=self.exercise, kind="image", file_key="old/key.jpg",
                              file_url=f"{MEDIA}/old/key.jpg")
        media._pending_upload = {"file"}
        image = SimpleUploadedFile("a.jpg", b"jpegbytes", content_type="image/jpeg")
        with patch("apps.training.services.media_service.get_storage_service", return_value=storage), \
             patch("apps.training.services.media_service.enqueue") as enqueue:
            ExerciseMediaService.attach_file(media, image, role="file")
        storage.upload_file.assert_called_once()
        key = storage.upload_file.call_args.args[1]
        self.assertTrue(key.startswith(f"training/exercises/{self.exercise.id}/"))
        self.assertEqual(media.file_url, f"{MEDIA}/{key}")
        self.assertEqual(enqueue.call_args.args[1], (["old/key.jpg"],))

    def test_deleting_a_row_deletes_its_objects(self):
        media = ExerciseMedia(exercise=self.exercise, kind="image", file_key="a/b.jpg",
                              file_url=f"{MEDIA}/a/b.jpg")
        media._pending_upload = set()
        media.save()
        with patch("apps.training.services.media_service.enqueue") as enqueue:
            media.delete()
        self.assertEqual(enqueue.call_args.args[1], (["a/b.jpg"],))


class CatalogRulesTests(TestCase):

    def test_validate_set(self):
        self.assertEqual(catalog.validate_set("reps", {"reps": 10}), {"reps": 10})
        for values in ({"reps": 0}, {"reps": 10, "seconds": 3}, {"reps": 1.5}):
            with self.assertRaises(catalog.CatalogError):
                catalog.validate_set("reps", values)
        with self.assertRaises(catalog.CatalogError) as caught:
            catalog.validate_set("made_attempts", {"made": 6, "attempts": 5})
        self.assertEqual(caught.exception.field, "made")
        with self.assertRaises(catalog.CatalogError):
            catalog.validate_set("time", {"seconds": "1.234"})  # > 2 dp

    def test_buckets_round_whole_seconds_half_up(self):
        metric = catalog.find_metric("count_in_time", "most_in_time")
        self.assertEqual(catalog.bucket_of(metric, SimpleNamespace(seconds=Decimal("29.5"))), 30)
        self.assertEqual(catalog.bucket_of(metric, SimpleNamespace(seconds=Decimal("29.49"))), 29)
        self.assertIn("30", catalog.metric_label(metric, 30))
