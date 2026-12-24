"""
The ``media`` helpers (engine/media.py): copy into the app's own folders,
validate with the app's own checks, delete the copies on a rollback, delete
the inbox objects and mark the items used on a commit. Storage is a
MagicMock; the network is the two calls ``_resolve_host`` and ``_http_get``.
"""

import io
import json
import uuid
from unittest.mock import MagicMock, patch

from django.core.management import call_command

from apps.admin_mcp.engine import recorder
from apps.admin_mcp.engine.actors import actor_for_org, actor_for_user
from apps.admin_mcp.engine.media import (
    VIDEO_LINK_MESSAGE,
    attach_to_exercise,
    attach_to_recruitment,
    prepare_recruitment_media,
    set_exercise_animation,
)
from apps.admin_mcp.engine.script import EngineRefusal, execute_script, run_in_engine
from apps.admin_mcp.models import InboxItem
from apps.admin_mcp.tests.base import (
    MEDIA,
    AdminMcpTestCase,
    jpeg_bytes,
    make_inbox_item,
    make_user,
    org_with_owner,
)

STORAGE = "apps.admin_mcp.engine.media.get_storage_service"
TASK_STORAGE = "shared.tasks.get_storage_service"
RESOLVE = "apps.admin_mcp.engine.media._resolve_host"
HTTP_GET = "apps.admin_mcp.engine.media._http_get"


def fake_response(status=200, body=b"", content_type="image/jpeg", headers=None):
    response = MagicMock()
    response.status_code = status
    response.headers = {"Content-Type": content_type, **(headers or {})}
    response.iter_content.side_effect = lambda size: iter([body[i:i + size] for i in range(0, len(body), size)])
    return response


class MediaTestCase(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        recorder.install()
        self.ops = make_user("ops", allowed=True)
        self.org, self.member = org_with_owner("goatzatrials")
        self.storage = MagicMock()
        self.patch(STORAGE, return_value=self.storage)
        self.task_storage = MagicMock()
        self.patch(TASK_STORAGE, return_value=self.task_storage)

    def recruitment(self, title="U15 trials"):
        from apps.recruitments.models import Recruitment
        from apps.sports.models import Sport

        sport, _ = Sport.objects.get_or_create(name="Football", defaults={"icon_name": "mdi:soccer"})
        return Recruitment.objects.create(
            organization=self.org, sport=sport, title=title, short_description="Open trials",
            recruitment_type=Recruitment.Type.OPEN_TRIAL, status=Recruitment.Status.ACTIVE,
            visibility=Recruitment.Visibility.PUBLIC,
        )

    def engine(self, body, *, commit=False):
        """run_in_engine, with the commit hooks run (and captured) for a commit."""
        if not commit:
            return run_in_engine(body, commit=False, user=self.ops)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            result = run_in_engine(body, commit=True, user=self.ops)
        self.callbacks = callbacks
        return result

    def deleted_after_commit(self):
        return sorted(c.args[0] for c in self.task_storage.delete_file.call_args_list)


class RecruitmentMediaTests(MediaTestCase):

    def test_preview_copies_nothing_yet_the_apps_validators_pass(self):
        from apps.recruitments.services.recruitment_service import RecruitmentService

        image = make_inbox_item()
        video = make_inbox_item(kind="video")

        def body(ctx):
            actor = actor_for_org(self.org)
            media, used = prepare_recruitment_media(
                [{"inbox_id": image.short_id}, {"inbox_id": str(video.pk)}], actor=actor
            )
            RecruitmentService._validate_media(actor, media)
            return media

        result = self.engine(body)

        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self.storage.method_calls, [])
        media = result["result"]
        folder = f"organizations/{self.org.id}/recruitments/"
        folders = {m["public_id"].rsplit("/", 1)[0] for m in media}
        self.assertEqual(len(folders), 1)
        self.assertTrue(folders.pop().startswith(folder))
        self.assertEqual([m["media_type"] for m in media], ["image", "video"])
        self.assertEqual(media[1]["duration"], 12)
        self.assertEqual(media[0]["file_url"], f"{MEDIA}/{media[0]['public_id']}")
        copies = [s for s in result["effects"]["storage"] if s["op"] == "copy"]
        self.assertEqual(len(copies), 4)
        self.assertEqual({c["src"] for c in copies}, {image.key, image.thumbnail_key, video.key, video.thumbnail_key})
        self.assertFalse(InboxItem.objects.filter(used_at__isnull=False).exists())

    def test_commit_copies_into_the_orgs_folder_and_uses_the_items(self):
        trial = self.recruitment()
        image = make_inbox_item()
        video = make_inbox_item(kind="video")

        result = self.engine(
            lambda ctx: [
                r.public_id for r in attach_to_recruitment(
                    trial, [{"inbox_id": image.short_id}, {"inbox_id": video.short_id}],
                    actor=actor_for_org(self.org),
                )
            ],
            commit=True,
        )

        self.assertEqual(result["status"], "ok", result)
        copies = [c.args for c in self.storage.copy_object.call_args_list]
        self.assertEqual([src for src, _ in copies], [image.key, image.thumbnail_key, video.key, video.thumbnail_key])
        destinations = [dst for _, dst in copies]
        folder = destinations[0].rsplit("/", 1)[0]
        self.assertTrue(folder.startswith(f"organizations/{self.org.id}/recruitments/"), folder)
        uuid.UUID(folder.rsplit("/", 1)[1])
        self.assertTrue(all(d.rsplit("/", 1)[0] == folder for d in destinations))
        self.assertTrue(destinations[1].endswith(".webp"))

        rows = list(trial.media.order_by("order"))
        self.assertEqual([r.media_type for r in rows], ["image", "video"])
        self.assertEqual(rows[0].file_url, f"{MEDIA}/{destinations[0]}")
        self.assertEqual(rows[0].thumbnail_url, f"{MEDIA}/{destinations[1]}")
        self.assertEqual(rows[1].duration, 12)

        for item in (image, video):
            item.refresh_from_db()
            self.assertIsNotNone(item.used_at)
            self.assertEqual(item.used_for_type, "recruitment")
            self.assertEqual(item.used_for_id, str(trial.pk))
            self.assertEqual(item.used_for_label, "U15 trials")
        self.assertEqual(
            self.deleted_after_commit(),
            sorted([image.key, image.thumbnail_key, video.key, video.thumbnail_key]),
        )
        self.storage.delete_file.assert_not_called()

    def test_new_media_goes_after_what_the_trial_has(self):
        trial = self.recruitment()
        self.engine(lambda ctx: attach_to_recruitment(trial, [{"inbox_id": make_inbox_item().short_id}],
                                                   actor=actor_for_org(self.org)) and None, commit=True)

        self.engine(lambda ctx: attach_to_recruitment(trial, [{"inbox_id": make_inbox_item().short_id}],
                                                   actor=actor_for_org(self.org)) and None, commit=True)

        self.assertEqual(list(trial.media.order_by("order").values_list("order", flat=True)), [0, 1])

    def test_a_rollback_deletes_the_copies_and_uses_nothing(self):
        image = make_inbox_item()

        def body(ctx):
            prepare_recruitment_media([{"inbox_id": image.short_id}], actor=actor_for_org(self.org))
            raise EngineRefusal("Stopped on purpose.")

        result = self.engine(body, commit=True)

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "Stopped on purpose.")
        copied = [c.args[1] for c in self.storage.copy_object.call_args_list]
        self.assertEqual(len(copied), 2)
        self.assertEqual(sorted(c.args[0] for c in self.storage.delete_file.call_args_list), sorted(copied))
        image.refresh_from_db()
        self.assertIsNone(image.used_at)
        self.assertEqual(self.deleted_after_commit(), [])

    def test_refusals(self):
        used = make_inbox_item(used=True)
        image = make_inbox_item()
        cases = [
            ([{"inbox_id": used.short_id}], f"Inbox item {used.short_id} is already used (recruitment: Old trial)."),
            ([{"inbox_id": "deadbeef"}], "No inbox item deadbeef."),
            ([{"inbox_id": image.short_id}, {"inbox_id": str(image.pk)}], "listed twice"),
            ([{"inbox_id": image.short_id, "image_url": "https://x.test/a.jpg"}], "exactly one of"),
            ([{"inbox_id": make_inbox_item(kind="video").short_id},
              {"inbox_id": make_inbox_item(kind="video").short_id}], "at most 10 photos and 1 video"),
            ([{"image_url": "https://cdn.example.com/clip.mp4"}], VIDEO_LINK_MESSAGE),
        ]
        for items, message in cases:
            with self.subTest(message):
                result = self.engine(lambda ctx, items=items: prepare_recruitment_media(items, actor=actor_for_org(self.org)))
                self.assertEqual(result["status"], "error", result)
                self.assertIn(message, result["error"])

    def test_a_short_id_two_items_share_asks_for_the_full_id(self):
        make_inbox_item(id=uuid.UUID("abcdef12-0000-4000-8000-000000000001"))
        make_inbox_item(id=uuid.UUID("abcdef12-0000-4000-8000-000000000002"))

        result = self.engine(lambda ctx: prepare_recruitment_media([{"inbox_id": "abcdef12"}], actor=actor_for_org(self.org)))

        self.assertIn("More than one inbox item starts with abcdef12", result["error"])

    def test_trial_media_needs_the_trials_own_org(self):
        trial = self.recruitment()
        other, _ = org_with_owner("otherclub")
        image = make_inbox_item()

        as_person = self.engine(lambda ctx: prepare_recruitment_media([{"inbox_id": image.short_id}],
                                                                   actor=actor_for_user(self.ops)))
        wrong_org = self.engine(lambda ctx: attach_to_recruitment(trial, [{"inbox_id": image.short_id}],
                                                               actor=actor_for_org(other)))

        self.assertIn("organization actor", as_person["error"])
        self.assertIn("actor_for_org", wrong_org["error"])

    def test_the_script_global(self):
        image = make_inbox_item(note="poster")

        result = execute_script(f"result = media.inbox_item('{image.short_id}').note", user=self.ops)

        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"], "poster")


class ImageLinkTests(MediaTestCase):

    def _prepare(self, url):
        return self.engine(lambda ctx: prepare_recruitment_media([{"image_url": url}], actor=actor_for_org(self.org)))

    def test_a_public_image_is_downloaded_converted_and_planned_in_a_preview(self):
        self.patch(RESOLVE, return_value={"93.184.216.34"})
        get = self.patch(HTTP_GET, return_value=fake_response(body=jpeg_bytes(1600, 900)))

        result = self._prepare("https://cdn.example.com/poster.jpg")

        self.assertEqual(result["status"], "ok", result)
        get.assert_called_once_with("https://cdn.example.com/poster.jpg")
        self.assertEqual(self.storage.method_calls, [])
        uploads = [s for s in result["effects"]["storage"] if s["op"] == "upload"]
        self.assertEqual(len(uploads), 2)
        self.assertTrue(all(u["key"].startswith(f"organizations/{self.org.id}/recruitments/") for u in uploads))
        self.assertEqual(result["effects"]["downloads"][0]["url"], "https://cdn.example.com/poster.jpg")
        self.assertEqual(result["result"][0][0]["media_type"], "image")

    def test_a_commit_uploads_both_files(self):
        self.patch(RESOLVE, return_value={"93.184.216.34"})
        self.patch(HTTP_GET, return_value=fake_response(body=jpeg_bytes(800, 600)))

        result = self.engine(
            lambda ctx: prepare_recruitment_media([{"image_url": "https://cdn.example.com/a.jpg"}],
                                                  actor=actor_for_org(self.org))[0],
            commit=True,
        )

        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self.storage.upload_file.call_count, 2)
        for call_ in self.storage.upload_file.call_args_list:
            self.assertEqual(call_.args[2], "image/jpeg")

    def test_limits(self):
        big = str(16 * 1024 * 1024)
        cases = [
            ("http://cdn.example.com/a.jpg", None, None, "Only https"),
            ("https://cdn.example.com/a.jpg", {"10.0.0.5"}, None, "private address"),
            ("https://cdn.example.com/a.jpg", {"127.0.0.1"}, None, "private address"),
            ("https://cdn.example.com/a.jpg", {"93.184.216.34"},
             fake_response(content_type="text/html", body=b"<html>"), "not an image"),
            ("https://cdn.example.com/a", {"93.184.216.34"},
             fake_response(content_type="video/mp4", body=b"x"), VIDEO_LINK_MESSAGE),
            ("https://cdn.example.com/a.jpg", {"93.184.216.34"},
             fake_response(headers={"Content-Length": big}, body=b"x"), "larger than 15 MB"),
            ("https://cdn.example.com/a.jpg", {"93.184.216.34"},
             fake_response(status=404), "HTTP 404"),
            ("https://cdn.example.com/a.jpg", {"93.184.216.34"},
             fake_response(body=b"not really a jpeg"), "couldn't be read"),
        ]
        for url, addresses, response, message in cases:
            with self.subTest(message):
                with patch(RESOLVE, return_value=addresses or set()), \
                        patch(HTTP_GET, return_value=response or fake_response()) as get:
                    result = self._prepare(url)
                self.assertEqual(result["status"], "error", result)
                self.assertIn(message, result["error"])
                if addresses is None or not next(iter(addresses)).startswith("93."):
                    get.assert_not_called()
        self.assertEqual(self.storage.method_calls, [])

    def test_a_streamed_body_past_the_cap_is_cut_off(self):
        self.patch(RESOLVE, return_value={"93.184.216.34"})
        self.patch("apps.admin_mcp.engine.media.IMAGE_URL_MAX_BYTES", new=1000)
        self.patch(HTTP_GET, return_value=fake_response(body=b"x" * 5000))

        result = self._prepare("https://cdn.example.com/a.jpg")

        self.assertIn("larger than", result["error"])

    def test_every_redirect_is_checked_again(self):
        addresses = {"cdn.example.com": {"93.184.216.34"}, "internal.example": {"192.168.1.10"}}
        self.patch(RESOLVE, side_effect=lambda host: addresses[host])
        get = self.patch(HTTP_GET, return_value=fake_response(
            status=302, headers={"Location": "https://internal.example/secret.jpg"}
        ))

        result = self._prepare("https://cdn.example.com/a.jpg")

        self.assertIn("private address", result["error"])
        get.assert_called_once_with("https://cdn.example.com/a.jpg")

    def test_too_many_redirects(self):
        self.patch(RESOLVE, return_value={"93.184.216.34"})
        self.patch(HTTP_GET, return_value=fake_response(status=301, headers={"Location": "/again.jpg"}))

        result = self._prepare("https://cdn.example.com/a.jpg")

        self.assertIn("too many redirects", result["error"])


class ExerciseMediaTests(MediaTestCase):

    def setUp(self):
        super().setUp()
        from apps.training import catalog
        from apps.training.models import Exercise, TrainingCategory

        call_command("seed_training_catalog", stdout=io.StringIO())
        fields = {f"default_{f}": catalog.FALLBACK_TARGETS[f] for f in catalog.required_targets("reps")}
        self.exercise = Exercise(
            slug="squats", name="Squats", category=TrainingCategory.objects.get(key="strength"),
            measure="reps", level="beginner", access=catalog.FREE, is_published=True, **fields,
        )
        self.exercise.save()

    def test_an_inbox_video_becomes_the_exercises_clip_with_its_poster(self):
        video = make_inbox_item(kind="video")

        result = self.engine(lambda ctx: str(attach_to_exercise(self.exercise, video.short_id, label="How to").pk),
                          commit=True)

        self.assertEqual(result["status"], "ok", result)
        row = self.exercise.media.get()
        self.assertEqual(row.kind, "video")
        self.assertEqual(row.label, "How to")
        prefix = f"training/exercises/{self.exercise.pk}/"
        self.assertTrue(row.file_key.startswith(prefix) and row.file_key.endswith(".mp4"), row.file_key)
        self.assertTrue(row.poster_key.startswith(prefix) and row.poster_key.endswith(".webp"), row.poster_key)
        self.assertEqual(row.file_url, f"{MEDIA}/{row.file_key}")
        self.assertEqual(int(row.duration_seconds), 12)
        self.assertEqual(
            [c.args for c in self.storage.copy_object.call_args_list],
            [(video.key, row.file_key), (video.thumbnail_key, row.poster_key)],
        )
        video.refresh_from_db()
        self.assertEqual((video.used_for_type, video.used_for_label), ("exercise", "Squats"))
        self.assertEqual(self.deleted_after_commit(), sorted([video.key, video.thumbnail_key]))

    def test_replacing_a_row_deletes_the_old_objects_after_commit(self):
        first = make_inbox_item(kind="video")
        self.engine(lambda ctx: attach_to_exercise(self.exercise, first.short_id) and None, commit=True)
        row = self.exercise.media.get()
        old = (row.file_key, row.poster_key)
        second = make_inbox_item(kind="video")
        self.task_storage.reset_mock()

        result = self.engine(lambda ctx: attach_to_exercise(self.exercise, second.short_id, media=row) and None,
                          commit=True)

        self.assertEqual(result["status"], "ok", result)
        row.refresh_from_db()
        self.assertNotIn(row.file_key, old)
        self.assertEqual(self.exercise.media.count(), 1)
        self.assertEqual(self.deleted_after_commit(), sorted([*old, second.key, second.thumbnail_key]))

    def test_the_exercise_rules_hold(self):
        webm = make_inbox_item(kind="video", content_type="video/webm")
        huge = make_inbox_item(kind="video", size_bytes=50 * 1024 * 1024)
        custom = type(self.exercise).objects.get(pk=self.exercise.pk)
        custom.owner_id = self.ops.pk
        cases = [
            (lambda: attach_to_exercise(self.exercise, webm.short_id), "wrong file type"),
            (lambda: attach_to_exercise(self.exercise, huge.short_id), "too big"),
            (lambda: attach_to_exercise(custom, make_inbox_item().short_id), "library exercise"),
        ]
        for attach, message in cases:
            with self.subTest(message):
                result = self.engine(lambda ctx, attach=attach: attach())
                self.assertEqual(result["status"], "error")
                self.assertIn(message, result["error"])
        self.assertFalse(self.exercise.media.exists())

    def test_an_animation_takes_its_data_and_a_poster_and_starts_switched_off(self):
        from apps.training.management.commands.seed_drill_animations import DATA

        data = json.loads(DATA.read_text(encoding="utf-8"))["toe-taps"]
        first, second = make_inbox_item(), make_inbox_item()

        result = self.engine(
            lambda ctx: str(set_exercise_animation(self.exercise, data, poster=first.short_id).pk), commit=True)

        self.assertEqual(result["status"], "ok", result)
        row = self.exercise.media.get()
        self.assertEqual((row.kind, row.label, row.is_active, row.animation), ("animation", "3D", False, data))
        self.assertEqual((row.file_key, row.file_url), ("", ""))
        self.assertTrue(row.poster_key.startswith(f"training/exercises/{self.exercise.pk}/"), row.poster_key)
        old = row.poster_key
        self.task_storage.reset_mock()

        self.engine(lambda ctx: set_exercise_animation(self.exercise, poster=second.short_id, is_active=True) and None,
                    commit=True)

        row.refresh_from_db()
        self.assertEqual((self.exercise.media.count(), row.is_active, row.animation), (1, True, data))
        self.assertNotEqual(row.poster_key, old)
        self.assertEqual(self.deleted_after_commit(), sorted([old, second.key, second.thumbnail_key]))

    def test_the_animation_rules_hold(self):
        custom = type(self.exercise).objects.get(pk=self.exercise.pk)
        custom.owner_id = self.ops.pk
        video = make_inbox_item(kind="video")
        cases = [
            (lambda: set_exercise_animation(self.exercise), "pass its data"),
            (lambda: set_exercise_animation(self.exercise, {"v": 1}), "loop must be"),
            (lambda: set_exercise_animation(custom, {"v": 1}), "library exercise"),
            (lambda: set_exercise_animation(self.exercise, {"v": 1}, poster=video.short_id), "wrong file type"),
        ]
        for attempt, message in cases:
            with self.subTest(message):
                result = self.engine(lambda ctx, attempt=attempt: attempt())
                self.assertEqual(result["status"], "error")
                self.assertIn(message, result["error"])
        self.assertFalse(self.exercise.media.exists())
