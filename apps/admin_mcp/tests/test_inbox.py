"""
The media inbox: signing (upload type ``admin_inbox``), multipart, register,
the list, the note, delete, and the sweep. Storage is a MagicMock patched
where each module looks it up; signing runs a real R2Service against fake
credentials (presigning is local computation).
"""

import io
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.admin_mcp.models import InboxItem
from apps.admin_mcp.services import inbox_service
from apps.admin_mcp.tests.base import (
    FAKE_R2,
    MEDIA,
    AdminMcpTestCase,
    make_inbox_item,
    make_user,
    storage_fake,
)

SIGNATURE_URL = "/user/get/upload/signature"
INBOX_URL = "/admin-mcp/inbox"
MULTIPART_STORAGE = "apps.accounts.views.user_upload_multipart_views.get_storage_service"
INBOX_STORAGE = "apps.admin_mcp.services.inbox_service.get_storage_service"

IMAGE = {"content_type": "image/jpeg", "size_bytes": 800_000, "kind": "image"}
VIDEO = {"content_type": "video/mp4", "size_bytes": 20_000_000, "kind": "video"}
THUMB = {"content_type": "image/webp", "size_bytes": 40_000, "kind": "thumb"}
SOURCE = {"content_type": "video/quicktime", "size_bytes": 20_000_000, "kind": "source"}


def batch_keys(ext="jpg", thumb_ext="webp"):
    folder = f"admin/inbox/{uuid.uuid4()}"
    return f"{folder}/{uuid.uuid4()}.{ext}", f"{folder}/{uuid.uuid4()}.{thumb_ext}"


def entry(key, thumb, kind="image", **extra):
    body = {
        "key": key,
        "thumbnail_key": thumb,
        "kind": kind,
        "content_type": "video/mp4" if kind == "video" else "image/jpeg",
        "size_bytes": 20_000_000 if kind == "video" else 400_000,
        "width": 1280,
        "height": 720,
    }
    if kind == "video":
        body["duration"] = 14
    body.update(extra)
    return body


def stored(*pairs, size=400_000, thumb_size=30_000):
    objects = {}
    for key, thumb in pairs:
        objects[key] = {"size_bytes": size, "content_type": "image/jpeg"}
        objects[thumb] = {"size_bytes": thumb_size, "content_type": "image/webp"}
    return objects


class InboxClientMixin:

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        self.staff = make_user("plainstaff", staff=True)
        self.player = make_user("player")

    def client_for(self, user):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client


@override_settings(**FAKE_R2)
class SignatureTests(InboxClientMixin, AdminMcpTestCase):

    def _sign(self, user, files, **extra):
        return self.client_for(user).post(
            SIGNATURE_URL, {"type": "admin_inbox", "files": files, **extra}, format="json"
        )

    def test_an_allowed_person_signs_one_batch_folder_under_the_inbox_root(self):
        resp = self._sign(self.ops, [IMAGE, THUMB, VIDEO, THUMB])

        self.assertEqual(resp.status_code, 200, resp.data)
        keys = [u["key"] for u in resp.data["data"]["uploads"]]
        self.assertEqual(len(keys), 4)
        folders = {k.rsplit("/", 1)[0] for k in keys}
        self.assertEqual(len(folders), 1)
        folder = folders.pop()
        self.assertTrue(folder.startswith("admin/inbox/"), folder)
        uuid.UUID(folder.rsplit("/", 1)[1])
        self.assertTrue(keys[0].endswith(".jpg"))
        self.assertTrue(keys[2].endswith(".mp4"))

    def test_a_staff_account_without_the_permission_is_told_the_type_does_not_exist(self):
        resp = self._sign(self.staff, [IMAGE, THUMB])

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["data"]["errors"], {"type": "Invalid upload type"})

    def test_a_normal_user_is_refused_the_same_way(self):
        resp = self._sign(self.player, [IMAGE, THUMB])

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["data"]["errors"], {"type": "Invalid upload type"})

    def test_every_file_needs_exactly_one_thumb_images_included(self):
        for files in ([IMAGE], [IMAGE, IMAGE, THUMB], [VIDEO], [IMAGE, THUMB, THUMB]):
            with self.subTest(files=[f["kind"] for f in files]):
                resp = self._sign(self.ops, files)
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("thumbnail", resp.data["message"].lower())

    def test_a_source_original_is_refused(self):
        resp = self._sign(self.ops, [SOURCE])

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["data"]["errors"], {"kind": "Invalid file kind"})

    def test_at_most_ten_files(self):
        files = [IMAGE, THUMB] * 6 + [VIDEO, THUMB] * 5
        resp = self._sign(self.ops, files)
        self.assertEqual(resp.status_code, 400)

        ok = self._sign(self.ops, [IMAGE, THUMB] * 6 + [VIDEO, THUMB] * 4)
        self.assertEqual(ok.status_code, 200, ok.data)

    def test_a_re_sign_names_its_batch(self):
        batch = str(uuid.uuid4())

        resp = self._sign(self.ops, [IMAGE, THUMB], temp_post_id=batch)

        self.assertEqual(resp.status_code, 200, resp.data)
        for upload in resp.data["data"]["uploads"]:
            self.assertTrue(upload["key"].startswith(f"admin/inbox/{batch}/"), upload["key"])


class MultipartTests(InboxClientMixin, AdminMcpTestCase):

    def _storage(self):
        storage = storage_fake()
        storage.create_multipart_upload.return_value = "upload-1"
        storage.presign_upload_part.side_effect = lambda key, upload_id, n: f"https://r2.test/{key}?n={n}"
        return storage

    def _create(self, user, key):
        storage = self._storage()
        with patch(MULTIPART_STORAGE, return_value=storage):
            resp = self.client_for(user).post(
                "/user/upload/multipart/create",
                {"type": "admin_inbox", "key": key, "content_type": "video/mp4", "size_bytes": 40_000_000},
                format="json",
            )
        return resp, storage

    def _complete(self, user, key):
        storage = self._storage()
        with patch(MULTIPART_STORAGE, return_value=storage):
            resp = self.client_for(user).post(
                "/user/upload/multipart/complete",
                {"key": key, "upload_id": "upload-1", "parts": [{"part_number": 1, "etag": '"a"'}]},
                format="json",
            )
        return resp, storage

    def test_an_allowed_person_starts_and_completes_an_inbox_video(self):
        key, _thumb = batch_keys("mp4")

        created, storage = self._create(self.ops, key)
        self.assertEqual(created.status_code, 200, created.data)
        storage.create_multipart_upload.assert_called_once()

        done, storage = self._complete(self.ops, key)
        self.assertEqual(done.status_code, 200, done.data)
        storage.complete_multipart_upload.assert_called_once()

    def test_a_key_outside_a_batch_folder_is_refused(self):
        for key in (
            f"admin/inbox/{uuid.uuid4()}.mp4",
            f"admin/inbox/not-a-uuid/{uuid.uuid4()}.mp4",
            f"admin/inbox/{uuid.uuid4()}/{uuid.uuid4()}.src.mp4",
            f"users/{self.ops.id}/posts/{uuid.uuid4()}/{uuid.uuid4()}.mp4",
        ):
            with self.subTest(key=key):
                resp, storage = self._create(self.ops, key)
                self.assertEqual(resp.status_code, 400, resp.data)
                storage.create_multipart_upload.assert_not_called()

    def test_other_people_cannot_start_or_complete_one(self):
        key, _thumb = batch_keys("mp4")
        for user in (self.staff, self.player):
            with self.subTest(user=user.username):
                resp, storage = self._create(user, key)
                self.assertEqual(resp.status_code, 400)
                storage.create_multipart_upload.assert_not_called()

                resp, storage = self._complete(user, key)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.data["data"]["errors"], {"key": "Invalid key"})
                storage.complete_multipart_upload.assert_not_called()


class RegisterTests(InboxClientMixin, AdminMcpTestCase):

    def _post(self, items, objects, user=None):
        storage = storage_fake(objects)
        with patch(INBOX_STORAGE, return_value=storage):
            resp = self.client_for(user or self.ops).post(INBOX_URL, {"items": items}, format="json")
        return resp, storage

    def test_registers_an_image_and_a_video_with_their_thumbs(self):
        image, image_thumb = batch_keys("jpg")
        video, video_thumb = batch_keys("mp4", "jpg")
        objects = stored((image, image_thumb), (video, video_thumb))

        resp, storage = self._post(
            [entry(image, image_thumb, original_name="poster.jpg"), entry(video, video_thumb, kind="video")],
            objects,
        )

        self.assertEqual(resp.status_code, 201, resp.data)
        items = resp.data["data"]["items"]
        self.assertEqual([i["kind"] for i in items], ["image", "video"])
        self.assertEqual(items[0]["url"], f"{MEDIA}/{image}")
        self.assertEqual(items[0]["thumbnail_url"], f"{MEDIA}/{image_thumb}")
        self.assertEqual(items[0]["original_name"], "poster.jpg")
        self.assertEqual(items[0]["short_id"], items[0]["id"][:8])
        self.assertIsNone(items[0]["used_for"])
        self.assertEqual(items[1]["duration"], 14)
        row = InboxItem.objects.get(key=image)
        self.assertEqual(row.uploaded_by, self.ops)
        self.assertEqual(storage.head_object.call_count, 4)

    def test_it_is_idempotent_on_the_key(self):
        key, thumb = batch_keys()
        objects = stored((key, thumb))

        first, _ = self._post([entry(key, thumb)], objects)
        again, storage = self._post([entry(key, thumb)], objects)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data["data"]["items"][0]["id"], first.data["data"]["items"][0]["id"])
        self.assertEqual(InboxItem.objects.count(), 1)
        storage.head_object.assert_not_called()

    def test_the_stored_size_wins_over_the_declared_one(self):
        key, thumb = batch_keys()

        resp, _ = self._post([entry(key, thumb, size_bytes=100)], stored((key, thumb), size=345_678))

        self.assertEqual(resp.data["data"]["items"][0]["size_bytes"], 345_678)

    def test_refusals_name_the_item_and_save_nothing(self):
        good, good_thumb = batch_keys()
        other_folder = batch_keys()[1]
        source = good.rsplit("/", 1)[0] + f"/{uuid.uuid4()}.src.jpg"
        cases = [
            ("not an inbox key", entry(f"users/{self.ops.id}/posts/{uuid.uuid4()}/{uuid.uuid4()}.jpg", good_thumb), "not an inbox upload"),
            ("no batch folder", entry(f"admin/inbox/{uuid.uuid4()}.jpg", good_thumb), "not an inbox upload"),
            ("a source key", entry(source, good_thumb), "not an inbox upload"),
            ("thumb in another folder", entry(good, other_folder), "same upload"),
            ("thumb is the file", entry(good, good), "its own file"),
            ("video thumb", entry(good, good.rsplit("/", 1)[0] + f"/{uuid.uuid4()}.mp4"), "must be an image"),
            ("bad kind", entry(good, good_thumb, kind="thumb"), "kind"),
            ("bad type", entry(good, good_thumb, content_type="image/gif"), "file type"),
            ("video type on an image", entry(good, good_thumb, content_type="video/mp4"), "file type"),
            ("too big", entry(good, good_thumb, size_bytes=6 * 1024 * 1024), "between 1 and 5 MB"),
            ("bool size", entry(good, good_thumb, size_bytes=True), "size_bytes"),
        ]
        for label, item, message in cases:
            with self.subTest(label):
                resp, _ = self._post([entry(*batch_keys()), item], stored((good, good_thumb)))
                self.assertEqual(resp.status_code, 400, resp.data)
                self.assertIn("items[1]", resp.data["message"])
                self.assertIn(message, resp.data["message"])
                self.assertEqual(resp.data["data"]["code"], "invalid")
        self.assertEqual(InboxItem.objects.count(), 0)

    def test_a_file_that_is_not_in_the_bucket_yet_is_refused(self):
        key, thumb = batch_keys()

        missing, _ = self._post([entry(key, thumb)], {})
        no_thumb, _ = self._post([entry(key, thumb)], {key: {"size_bytes": 10, "content_type": "image/jpeg"}})
        too_big, _ = self._post([entry(key, thumb)], stored((key, thumb), size=9 * 1024 * 1024))
        big_thumb, _ = self._post([entry(key, thumb)], stored((key, thumb), thumb_size=2 * 1024 * 1024))

        self.assertIn("hasn't finished uploading", missing.data["message"])
        self.assertIn("thumbnail hasn't finished", no_thumb.data["message"])
        self.assertIn("larger than 5 MB", too_big.data["message"])
        self.assertIn("thumbnail is larger", big_thumb.data["message"])
        self.assertEqual(InboxItem.objects.count(), 0)

    def test_list_limits(self):
        key, thumb = batch_keys()
        empty, _ = self._post([], {})
        twice, _ = self._post([entry(key, thumb), entry(key, thumb)], stored((key, thumb)))
        many = [entry(*batch_keys()) for _ in range(11)]
        eleven, _ = self._post(many, {})

        self.assertIn("non-empty", empty.data["message"])
        self.assertIn("twice", twice.data["message"])
        self.assertIn("Up to 10", eleven.data["message"])


class EndpointAccessTests(InboxClientMixin, AdminMcpTestCase):

    def test_everyone_else_gets_a_plain_404(self):
        item = make_inbox_item()
        for user in (None, self.staff, self.player):
            client = self.client_for(user)
            with self.subTest(user=getattr(user, "username", "signed out")):
                self.assertEqual(client.get(INBOX_URL).status_code, 404)
                self.assertEqual(client.post(INBOX_URL, {"items": []}, format="json").status_code, 404)
                self.assertEqual(
                    client.patch(f"{INBOX_URL}/{item.pk}", {"note": "x"}, format="json").status_code, 404
                )
                self.assertEqual(client.delete(f"{INBOX_URL}/{item.pk}").status_code, 404)
        item.refresh_from_db()
        self.assertEqual(item.note, "")

    def test_switched_off_is_a_404_for_the_allowed_person_too(self):
        with override_settings(ADMIN_MCP_ENABLED=False):
            self.assertEqual(self.client_for(self.ops).get(INBOX_URL).status_code, 404)

    def test_acting_as_an_organization_is_a_404(self):
        from apps.admin_mcp.tests.base import org_with_owner

        org, _member = org_with_owner("opsclub", owner=self.ops)
        client = self.client_for(self.ops)

        resp = client.get(INBOX_URL, HTTP_X_ACTOR_TYPE="organization", HTTP_X_ACTOR_ID=str(org.id))

        self.assertEqual(resp.status_code, 404)


class ListNoteDeleteTests(InboxClientMixin, AdminMcpTestCase):

    def test_status_filters_newest_first(self):
        old = make_inbox_item()
        InboxItem.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=2))
        new = make_inbox_item(kind="video")
        used = make_inbox_item(used=True)
        client = self.client_for(self.ops)

        def ids(status=None):
            url = INBOX_URL + (f"?status={status}" if status else "")
            resp = client.get(url)
            self.assertEqual(resp.status_code, 200, resp.data)
            return [i["id"] for i in resp.data["data"]["items"]]

        self.assertEqual(ids(), [str(new.pk), str(old.pk)])
        self.assertEqual(ids("unused"), [str(new.pk), str(old.pk)])
        self.assertEqual(ids("used"), [str(used.pk)])
        self.assertEqual(set(ids("all")), {str(old.pk), str(new.pk), str(used.pk)})
        bad = client.get(INBOX_URL + "?status=everything")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("status", bad.data["data"]["errors"])

    def test_a_used_item_says_where_it_went(self):
        item = make_inbox_item(used=True)

        view = self.client_for(self.ops).get(INBOX_URL + "?status=used").data["data"]["items"][0]

        self.assertEqual(view["used_for"]["type"], "recruitment")
        self.assertEqual(view["used_for"]["label"], "Old trial")
        self.assertEqual(view["used_for"]["url"], f"https://goatza.test/r/{item.used_for_id}")
        item.used_for_type = InboxItem.UsedFor.EXERCISE
        self.assertEqual(
            inbox_service.used_for_url(item), f"https://goatza.test/training/exercises/{item.used_for_id}"
        )

    def test_the_note(self):
        item = make_inbox_item()
        client = self.client_for(self.ops)

        ok = client.patch(f"{INBOX_URL}/{item.pk}", {"note": "  U14 trial poster  "}, format="json")
        missing = client.patch(f"{INBOX_URL}/{item.pk}", {}, format="json")
        too_long = client.patch(f"{INBOX_URL}/{item.pk}", {"note": "x" * 201}, format="json")
        cleared = client.patch(f"{INBOX_URL}/{item.pk}", {"note": None}, format="json")
        unknown = client.patch(f"{INBOX_URL}/{uuid.uuid4()}", {"note": "x"}, format="json")

        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data["data"]["item"]["note"], "U14 trial poster")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(too_long.status_code, 400)
        self.assertIn("200", too_long.data["message"])
        self.assertEqual(cleared.data["data"]["item"]["note"], "")
        self.assertEqual(unknown.status_code, 404)

    def test_delete_takes_both_objects_and_the_row_but_never_a_used_item(self):
        item = make_inbox_item()
        used = make_inbox_item(used=True)
        storage = storage_fake()
        client = self.client_for(self.ops)

        with patch(INBOX_STORAGE, return_value=storage):
            gone = client.delete(f"{INBOX_URL}/{item.pk}")
            kept = client.delete(f"{INBOX_URL}/{used.pk}")

        self.assertEqual(gone.status_code, 200, gone.data)
        self.assertEqual(gone.data["data"], {"id": str(item.pk)})
        self.assertEqual(
            [c.args[0] for c in storage.delete_file.call_args_list], [item.key, item.thumbnail_key]
        )
        self.assertFalse(InboxItem.objects.filter(pk=item.pk).exists())
        self.assertEqual(kept.status_code, 400)
        self.assertEqual(kept.data["message"], "Already used.")
        self.assertTrue(InboxItem.objects.filter(pk=used.pk).exists())


class SweepTests(AdminMcpTestCase):

    def _age(self, item, *, created=None, used=None):
        fields = {}
        if created is not None:
            fields["created_at"] = timezone.now() - created
        if used is not None:
            fields["used_at"] = timezone.now() - used
        InboxItem.objects.filter(pk=item.pk).update(**fields)

    def test_old_unused_items_and_old_used_rows_go(self):
        stale = make_inbox_item()
        self._age(stale, created=timedelta(days=8))
        fresh = make_inbox_item()
        self._age(fresh, created=timedelta(days=6))
        used_long_ago = make_inbox_item(used=True)
        self._age(used_long_ago, created=timedelta(days=60), used=timedelta(days=31))
        used_recently = make_inbox_item(used=True)
        self._age(used_recently, created=timedelta(days=60), used=timedelta(days=29))
        storage = storage_fake()

        with patch(INBOX_STORAGE, return_value=storage):
            call_command("sweep_admin_inbox", stdout=io.StringIO())

        left = set(InboxItem.objects.values_list("pk", flat=True))
        self.assertEqual(left, {fresh.pk, used_recently.pk})
        self.assertEqual(
            sorted(c.args[0] for c in storage.delete_file.call_args_list),
            sorted([stale.key, stale.thumbnail_key]),
        )

    def test_a_failed_delete_keeps_the_row_for_the_next_run(self):
        stale = make_inbox_item()
        self._age(stale, created=timedelta(days=8))
        storage = storage_fake()
        storage.delete_file.side_effect = RuntimeError("R2 down")

        with patch(INBOX_STORAGE, return_value=storage), self.assertLogs("apps.admin_mcp", "ERROR"):
            counts = inbox_service.sweep()

        self.assertEqual(counts, {"unused_deleted": 0, "used_rows_deleted": 0})
        self.assertTrue(InboxItem.objects.filter(pk=stale.pk).exists())

    def test_the_beat_task_runs_the_command(self):
        from apps.admin_mcp import tasks

        with patch("apps.admin_mcp.tasks.call_command") as command:
            tasks.sweep_inbox()

        command.assert_called_once_with("sweep_admin_inbox")
