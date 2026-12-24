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
        self.assertEqual(len(DRILLS), 13)
        for slug, data in DRILLS.items():
            with self.subTest(slug):
                validate_animation(data)

    def test_what_is_refused(self):
        foot, body = TAPS["right_foot"], TAPS["body"]
        cases = [
            (None, "must be an object"),
            ([], "must be an object"),
            (changed(v=3), "v must be 1 or 2"),
            (changed(v=True), "v must be 1 or 2"),
            (changed(props=[]), "unknown field props (that takes v 2)"),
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

    def test_the_kit_of_version_2(self):
        squat = DRILLS["bodyweight-squats"]
        hands = [[0, "body", -0.1, 0, 0.4], [1, "free"]]
        hall = [[0, -0.1, 1, 0.4], [1, -0.1, 1, 0.4]]
        cases = [
            # (what is added to a squat, the refusal or None)
            ({}, None),
            ({"in_air": True}, "unknown field in_air"),
            ({"right_hand": hands, "left_hand": "same"}, None),
            ({"right_hand": hall, "left_hand": hands, "elbows": "down", "look": [0, 1, 2]}, None),
            ({"right_hand": None, "left_hand": "same"}, "needs a right_hand"),
            ({"right_hand": [[0, "body", 1, 1], [1, "free"]]}, "right_hand[0] must be 4 values"),
            ({"left_hand": "mirror"}, "left_hand must be one of"),
            ({"left_foot": "opposite"}, "left_foot must be one of"),
            ({"elbows": "sideways"}, "elbows must be one of"),
            ({"look": "there"}, "look must be"),
            ({"travel": [1, -2]}, None),
            ({"travel": [1, 2, 3]}, "travel must be"),
            ({"ball": [[0, 0, 1], [0.5, 0, 3, 1.2], [1, "gone"]], "touches": [[0, "head"]], "path_from": 0}, None),
            ({"ball": [[0, "gone"], [1, 0, 1]]}, "ball can't start"),
            ({"ball": [[0, "hands", 1], [1, 0, 1]]}, "no such player"),
            ({"ball": [[0, "hands", 1], [1, 0, 1]], "others": [{"at": [0, 3], "turn": 3.14}]}, None),
            ({"others": [{"at": [0, 3]}] * 4}, "others must be a list of at most 3"),
            ({"others": [{"turn": 1}]}, "others[0].at must be"),
            ({"others": [{"at": [0, 3], "ball": []}]}, "others[0] has an unknown field: ball"),
            ({"others": [{"at": [0, 3], "body": [[0, 0, 0.9, 0, 0, 0, 0]]}]}, "others[0].body needs"),
            ({"body": [[0, *[0] * 6], [1, *[0] * 9]]}, "as many values"),
            ({"props": [{"type": "goal", "at": [0, 5], "width": 3, "height": 2}]}, None),
            ({"props": [{"type": "cone", "at": [0, 1], "repeat": {"count": 8, "step": [0, 1]}}]}, None),
            ({"props": [{"type": "spaceship"}]}, "props[0].type must be one of"),
            ({"props": [{"type": "goal", "count": 3}]}, "props[0] (goal) has an unknown field: count"),
            ({"props": [{"type": "goal", "width": 90}]}, "width must be"),
            ({"props": [{"type": "cone", "colour": "pink"}]}, "colour must be one of"),
            ({"props": [{"type": "cone", "at": [1]}]}, "at must be"),
            ({"props": [{"type": "dumbbell", "hold": "teeth"}]}, "hold must be one of"),
            ({"props": [{"type": "band", "from": "right_hand", "to": [0, 1, 2]}]}, None),
            ({"props": [{"type": "band", "from": "there"}]}, "from must be"),
            ({"props": [{"type": "line", "points": [[0, 0]]}]}, "points must be"),
            ({"props": [{"type": "ball", "keys": [[0, 0, 0, 0], [9, 0, 0, 0]]}]}, "times must rise"),
            ({"props": [{"type": "cone", "repeat": {"count": 40, "step": [0, 1]}}] * 6}, "more than 200 things"),
            ({"camera": {"at": [0, 1, 0], "fit": [3, 2], "side": {"fit": [2, 2]}, "follow": True}}, None),
            ({"camera": {"zoom": 2}}, "camera has an unknown field: zoom"),
            ({"camera": {"fit": [99, 2]}}, "camera.fit must be"),
        ]
        for extra, message in cases:
            data = {**copy.deepcopy(squat), **extra}
            with self.subTest(extra=extra):
                if message is None:
                    validate_animation(data)
                    continue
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

    def test_staff_see_a_drill_that_is_off_and_nobody_else_does(self):
        self.row(is_active=False, poster_key="p.webp", poster_url="https://x.test/p.webp").save()
        url = f"{BASE}/exercises/{self.toe_taps.id}"
        self.assertEqual(self.client.get(url).data["data"]["media"], [])
        self.player.is_staff = True
        self.player.save(update_fields=["is_staff"])
        data = self.client.get(url).data["data"]
        self.assertEqual([(row["kind"], row["draft"]) for row in data["media"]], [("animation", True)])
        # It is not the exercise's thumbnail, or one of its kinds of media, until it is on.
        self.assertIsNone(data["thumb_url"])
        self.assertEqual(data["media_kinds"], [])
        self.toe_taps.media.update(is_active=True)
        self.assertEqual([row["draft"] for row in self.client.get(url).data["data"]["media"]], [False])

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
