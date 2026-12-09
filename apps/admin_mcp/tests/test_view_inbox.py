"""
list_inbox and view_inbox: the pictures themselves (a video's poster frame),
resized, inside a 900 KB budget per answer. Storage is a MagicMock whose
download_to_file writes real JPEG bytes.
"""

import base64
import io
from unittest.mock import MagicMock

from mcp import types
from PIL import Image

from apps.admin_mcp.tests.base import AdminMcpTestCase, call, jpeg_bytes, make_inbox_item, make_user
from apps.admin_mcp.tools.base import REGISTRY, ToolError
from apps.admin_mcp.tools.inbox import BUDGET_BYTES, VIDEO_NOTE

STORAGE = "apps.admin_mcp.tools.inbox.get_storage_service"


class ViewInboxTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        self.files = {}
        self.storage = MagicMock()
        self.storage.download_to_file.side_effect = self._download
        self.patch(STORAGE, return_value=self.storage)

    def _download(self, key, path):
        if key not in self.files:
            raise FileNotFoundError(key)
        with open(path, "wb") as handle:
            handle.write(self.files[key])

    def view(self, *ids):
        return REGISTRY["view_inbox"].handler(call(self.ops, ids=list(ids)))

    @staticmethod
    def images(outcome):
        return [b for b in outcome.blocks if isinstance(b, types.ImageContent)]

    @staticmethod
    def captions(outcome):
        return [b.text for b in outcome.blocks if isinstance(b, types.TextContent)]

    def test_an_image_is_resized_and_captioned(self):
        item = make_inbox_item(note="U15 poster", original_name="poster.jpg")
        self.files[item.key] = jpeg_bytes(3000, 2000)

        outcome = self.view(item.short_id)

        [image] = self.images(outcome)
        self.assertEqual(image.mime_type, "image/jpeg")
        with Image.open(io.BytesIO(base64.b64decode(image.data))) as picture:
            self.assertEqual(picture.size, (1280, 853))
        [caption] = self.captions(outcome)
        self.assertIn(item.short_id, caption)
        self.assertIn("U15 poster", caption)
        self.assertIn("poster.jpg", caption)
        self.assertEqual(outcome.text, f"Showing 1 of 1: {item.short_id}.")
        self.storage.download_to_file.assert_called_once()
        self.assertEqual(self.storage.download_to_file.call_args.args[0], item.key)

    def test_a_video_shows_its_poster_and_says_so(self):
        video = make_inbox_item(kind="video")
        self.files[video.thumbnail_key] = jpeg_bytes(640, 360)

        outcome = self.view(str(video.pk))

        self.assertEqual(len(self.images(outcome)), 1)
        self.assertEqual(self.storage.download_to_file.call_args.args[0], video.thumbnail_key)
        self.assertIn(VIDEO_NOTE, self.captions(outcome)[0])

    def test_a_used_item_says_where_it_went(self):
        used = make_inbox_item(used=True)
        self.files[used.key] = jpeg_bytes()

        outcome = self.view(used.short_id)

        self.assertIn("Already used (recruitment: Old trial).", self.captions(outcome)[0])

    def test_a_missing_object_is_reported_and_the_rest_still_shown(self):
        missing = make_inbox_item()
        present = make_inbox_item()
        self.files[present.key] = jpeg_bytes()

        outcome = self.view(missing.short_id, present.short_id)

        self.assertEqual(len(self.images(outcome)), 1)
        self.assertIn(f"{missing.short_id}: couldn't be shown (FileNotFoundError).", outcome.text)
        self.assertIn(f"Showing 1 of 2: {present.short_id}.", outcome.text)

    def test_the_answer_stays_inside_the_900_kb_budget(self):
        items = [make_inbox_item() for _ in range(4)]
        for item in items:
            # Noise barely compresses: ~1.1 MB of base64 at 1280px, ~240 KB
            # after the 800px retry, so three fit and the fourth does not.
            self.files[item.key] = jpeg_bytes(1280, 1280, noise=True)

        outcome = self.view(*[i.short_id for i in items])

        total = sum(len(b.data) for b in self.images(outcome))
        self.assertLessEqual(total, BUDGET_BYTES)
        self.assertEqual(BUDGET_BYTES, 900 * 1024)
        for image in self.images(outcome):
            with Image.open(io.BytesIO(base64.b64decode(image.data))) as picture:
                self.assertEqual(max(picture.size), 800)  # the smaller retry
        self.assertIn("call view_inbox again with", outcome.text)
        shown = len(self.images(outcome))
        self.assertLess(shown, 4)
        left_over = outcome.text.rsplit("call view_inbox again with ", 1)[1].rstrip(".").split(", ")
        self.assertEqual(left_over, [i.short_id for i in items[shown:]])

    def test_unknown_ids_are_refused(self):
        with self.assertRaisesMessage(ToolError, "No inbox item nope."):
            self.view("nope")


class ListInboxTests(AdminMcpTestCase):

    def test_the_list(self):
        ops = make_user("ops", allowed=True)
        fresh = make_inbox_item(note="poster")
        used = make_inbox_item(used=True)
        handler = REGISTRY["list_inbox"].handler

        unused = handler(call(ops)).payload
        everything = handler(call(ops, status="all")).payload

        self.assertEqual(unused["count"], 1)
        self.assertEqual(unused["items"][0]["short_id"], fresh.short_id)
        self.assertEqual(unused["items"][0]["note"], "poster")
        self.assertEqual({i["id"] for i in everything["items"]}, {str(fresh.pk), str(used.pk)})
        used_row = next(i for i in everything["items"] if i["id"] == str(used.pk))
        self.assertEqual(used_row["used_for"]["label"], "Old trial")
