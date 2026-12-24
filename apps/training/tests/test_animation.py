"""
3D drill animations. What this pins: the data check refuses anything the
player could not draw, with a sentence; the row holds data and a poster but
never a file or YouTube fields; the detail carries the data (never for a
locked Pro drill) and the lists never read the column; the library import and
the seed command write it, switched off at first and never over a row someone
has edited.
"""

import copy
import json
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from apps.training.animation import MAX_BYTES, validate_animation
from apps.training.management.commands.seed_drill_animations import DATA
from apps.training.models import ExerciseMedia
from apps.training.services.library_import import import_library
from apps.training.services.media_service import FILE, POSTER, ExerciseMediaService
from apps.training.tests.base import BASE, TrainingTestBase

DRILLS = json.loads(DATA.read_text(encoding="utf-8"))
TAPS = DRILLS["toe-taps"]


def changed(**fields):
    data = copy.deepcopy(TAPS)
    for name, value in fields.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = value
    return data


class AnimationDataTests(SimpleTestCase):

    def test_every_seeded_drill_is_valid(self):
        self.assertEqual(len(DRILLS), 7)
        for slug, data in DRILLS.items():
            with self.subTest(slug):
                validate_animation(data)

    def test_what_is_refused(self):
        foot, body = TAPS["right_foot"], TAPS["body"]
        cases = [
            (None, "must be an object"),
            ([], "must be an object"),
            (changed(v=2), "v must be 1"),
            (changed(script="alert(1)"), "unknown field script"),
            (changed(loop=0), "loop must be"),
            (changed(loop=float("nan")), "loop must be"),
            (changed(view="drone"), "view must be"),
            (changed(cones="circle"), "cones must be"),
            (changed(travel=-1), "travel must be"),
            (changed(in_air="yes"), "in_air must be"),
            (changed(right_foot=None), "right_foot needs"),
            (changed(right_foot=foot[:1]), "right_foot needs"),
            (changed(body=[row[:-1] for row in body]), "body[0] must be 7 values"),
            (changed(body=[body[0], [*body[1][:-1], "1"]]), "body[1] must be 7 values"),
            (changed(body=[body[0], [*body[1][:-1], float("inf")]]), "body[1] must be 7 values"),
            (changed(body=[body[1], body[0]]), "times must rise"),
            (changed(body=[body[0], [TAPS["loop"], *body[1][1:]]]), "times must rise"),
            (changed(body=[body[0], [body[1][0], 40, *body[1][2:]]]), "further than"),
            (changed(ball=None, touches=None, path_from=None), "right_foot[0] must be 6 values"),
            (changed(ball=None), "need a ball"),
            (changed(touches=[[0, "X"]]), "touches must be"),
            (changed(touches=[[9, "R"]]), "touches must be"),
            (changed(path_from=9), "path_from must be"),
            (changed(body=[[i / 200, *body[0][1:]] for i in range(130)]), "body needs"),
        ]
        for data, message in cases:
            with self.subTest(message):
                with self.assertRaises(ValidationError) as caught:
                    validate_animation(data)
                self.assertIn(message, " ".join(caught.exception.messages))

    def test_too_big_is_refused_before_anything_else(self):
        with self.assertRaises(ValidationError) as caught:
            validate_animation({"v": 1, "body": [[0.123456] * 7] * (MAX_BYTES // 60)})
        self.assertIn("over 32 KB", " ".join(caught.exception.messages))


class AnimationRowTests(TrainingTestBase):

    def row(self, exercise=None, **fields):
        return ExerciseMedia(**{
            "exercise": exercise or self.toe_taps, "kind": "animation", "label": "3D",
            "animation": copy.deepcopy(TAPS), **fields,
        })

    def assertRefused(self, row, message):
        with self.assertRaises(ValidationError) as caught:
            row.save()
        self.assertIn(message, " ".join(caught.exception.messages))

    def test_the_row_rules(self):
        self.assertRefused(self.row(animation=None), "must be an object")
        self.assertRefused(self.row(animation=changed(loop=99)), "loop must be")
        self.assertRefused(self.row(file_key="a.mp4", file_url="https://x.test/a.mp4"), "only a poster")
        self.assertRefused(self.row(youtube_id="abcdefghijk"), "only for a YouTube row")
        self.assertRefused(self.row(kind="youtube", youtube_id="abcdefghijk"), "only for a 3D animation")
        self.row(poster_key="p.webp", poster_url="https://x.test/p.webp").save()

    def test_a_poster_can_be_uploaded_but_never_a_file(self):
        picture = SimpleUploadedFile("p.webp", b"x", content_type="image/webp")
        self.assertEqual(ExerciseMediaService.validate("animation", picture, role=POSTER)[0], "webp")
        with self.assertRaises(ValidationError) as caught:
            ExerciseMediaService.validate("animation", picture, role=FILE)
        self.assertIn("paste its movement data", " ".join(caught.exception.messages))

    def test_the_detail_carries_the_data_and_the_poster_is_the_thumbnail(self):
        self.row(poster_key="p.webp", poster_url="https://x.test/p.webp").save()
        data = self.client.get(f"{BASE}/exercises/{self.toe_taps.id}").data["data"]
        self.assertEqual(data["media"][0]["kind"], "animation")
        self.assertEqual(data["media"][0]["animation"], TAPS)
        self.assertIsNone(data["media"][0]["url"])
        self.assertEqual(data["thumb_url"], "https://x.test/p.webp")
        self.assertEqual(data["media_kinds"], ["animation"])

    def test_a_row_that_is_off_or_on_a_locked_pro_drill_is_not_sent(self):
        self.row(is_active=False).save()
        self.assertEqual(self.client.get(f"{BASE}/exercises/{self.toe_taps.id}").data["data"]["media"], [])
        self.row(exercise=self.pro_drill).save()
        self.go_live()
        locked = self.client.get(f"{BASE}/exercises/{self.pro_drill.id}").data["data"]
        self.assertTrue(locked["locked"])
        self.assertEqual(locked["media"], [])

    def test_the_list_never_reads_the_column(self):
        self.row().save()
        self.row(exercise=self.shots).save()
        with CaptureQueriesContext(connection, ) as queries:
            response = self.client.get(f"{BASE}/exercises")
        self.assertEqual(response.status_code, 200)
        media = [q["sql"] for q in queries if '"training_exercise_media"' in q["sql"]]
        self.assertEqual(len(media), 1)
        self.assertNotIn('"training_exercise_media"."animation"', media[0])


class AnimationImportTests(TrainingTestBase):

    def payload(self, **item):
        return {"version": 1, "exercises": [{
            "slug": "toe-taps", "sports": ["Football"], "category": "ball_mastery",
            "defaults": {"seconds": 30},
            "media": [{"kind": "animation", "animation": TAPS, **item}],
        }]}

    def test_the_library_import_updates_one_row_per_label_and_keeps_its_poster_and_switch(self):
        import_library(self.payload(is_active=False))
        row = self.toe_taps.media.get()
        self.assertEqual((row.label, row.is_active, row.animation), ("3D", False, TAPS))
        ExerciseMedia.objects.filter(pk=row.pk).update(poster_key="p.webp", poster_url="https://x.test/p.webp")

        import_library(self.payload(animation=changed(loop=1.2)))
        row = self.toe_taps.media.get()
        self.assertEqual((row.animation["loop"], row.is_active, row.poster_key), (1.2, False, "p.webp"))

    def test_bad_data_skips_the_row_with_the_reason(self):
        report = import_library(self.payload(animation=changed(v=9)))
        self.assertIn("v must be 1", json.dumps(report))
        self.assertFalse(self.toe_taps.media.exists())

    def seed(self, *args):
        out = StringIO()
        call_command("seed_drill_animations", *args, stdout=out)
        return out.getvalue()

    def test_the_seed_starts_switched_off_and_leaves_edited_rows_alone(self):
        out = self.seed()
        self.assertIn("created toe-taps", out)
        self.assertIn("skipped juggling (not in the library)", out)
        row = self.toe_taps.media.get()
        self.assertFalse(row.is_active)

        row.animation, row.is_active = changed(loop=2), True
        row.save()
        self.assertIn("unchanged toe-taps", self.seed())
        row.refresh_from_db()
        self.assertEqual((row.animation["loop"], row.is_active), (2, True))

        self.assertIn("updated toe-taps", self.seed("--update"))
        row.refresh_from_db()
        self.assertEqual((row.animation, row.is_active), (TAPS, True))
