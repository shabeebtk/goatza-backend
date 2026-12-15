"""
The Sports CV is on by default (cv 0003).

A player who never found the settings screen used to share a link that
answered "This CV isn't available". Now a missing settings row means the
model's defaults, and the default is on; only a row saved with ``is_enabled``
False hides the CV. The phone number is the exception: ``show_contact`` stays
off until its owner switches it on.
"""

import importlib

from django.apps import apps as django_apps
from django.core.cache import cache
from rest_framework import status

from apps.cv.models import PlayerCVSettings
from apps.cv.selectors.cv_selectors import get_cv_user
from apps.cv.tests.test_public_cv import CV_URL, CVTestCase

migration = importlib.import_module("apps.cv.migrations.0003_cv_enabled_by_default")


class CVOnByDefaultTests(CVTestCase):

    def setUp(self):
        super().setUp()
        self.fresh = self._user("freshplayer", "Fresh Player", phone="+919000000009")
        cache.clear()

    def test_the_column_defaults_to_on_and_contact_to_off(self):
        settings = PlayerCVSettings(user=self.fresh)

        self.assertTrue(settings.is_enabled)
        self.assertFalse(settings.show_contact)

    def test_a_player_with_no_row_has_a_cv(self):
        found = get_cv_user("freshplayer")

        self.assertIsNotNone(found)
        user, settings = found
        self.assertEqual(user, self.fresh)
        self.assertTrue(settings.is_enabled)
        # The defaults, not a row: reading a CV writes nothing by itself.
        self.assertTrue(settings._state.adding)

    def test_the_public_cv_of_a_player_with_no_row_shows_no_phone(self):
        response = self.client.get(CV_URL.format("freshplayer"), REMOTE_ADDR="10.9.9.9")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("+919000000009", response.content.decode())

    def test_the_first_counted_view_creates_the_row(self):
        self.assertFalse(PlayerCVSettings.objects.filter(user=self.fresh).exists())

        self.client.get(CV_URL.format("freshplayer"), REMOTE_ADDR="10.9.9.1")
        # The same visitor again is deduplicated: still one row, one view.
        self.client.get(CV_URL.format("freshplayer"), REMOTE_ADDR="10.9.9.1")

        row = PlayerCVSettings.objects.get(user=self.fresh)
        self.assertTrue(row.is_enabled)
        self.assertEqual(row.views_count, 1)

    def test_a_cv_switched_off_is_still_hidden(self):
        PlayerCVSettings.objects.create(user=self.fresh, is_enabled=False)

        self.assertIsNone(get_cv_user("freshplayer"))

    def test_the_backfill_switches_every_row_on_and_leaves_contact_alone(self):
        off = PlayerCVSettings.objects.create(
            user=self.fresh, is_enabled=False, show_contact=False
        )
        PlayerCVSettings.objects.filter(pk=self.settings.pk).update(show_contact=True)

        migration.enable_every_cv(django_apps, None)

        off.refresh_from_db()
        self.settings.refresh_from_db()
        self.assertTrue(off.is_enabled)
        self.assertFalse(off.show_contact)
        self.assertTrue(self.settings.show_contact)
