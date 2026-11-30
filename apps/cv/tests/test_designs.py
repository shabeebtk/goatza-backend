"""
CV designs (Pro, ``person.cv_designs``): what may be stored, and what shows.

The rule under test is the read-time one in ``cv/design.py``: the owner's
stored design and mark are KEPT through a downgrade, and what the settings
screen and the public CV show is resolved from the owner's plan at the moment
of reading. Setting anything but classic / branding on is Pro; classic and
branding on are always allowed.

Printing ("Save as PDF") is the browser's print of the public CV: there is no
print endpoint to gate, so the test here is that the two reads a print needs
(the settings screen and the public page) answer on Free.
"""

from django.core.cache import cache
from rest_framework import status

from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.cv.models import PlayerCVSettings
from apps.cv.tests.test_public_cv import CV_SETTINGS_URL, CVTestCase

K = FeatureKey

DESIGN_KEYS = {
    "design",
    "show_branding",
    "effective_design",
    "effective_show_branding",
    "designs_locked",
}


class CVDesignTestCase(PlansMixin, CVTestCase):

    def patch(self, body):
        self.client.force_authenticate(user=self.player)
        return self.client.patch(CV_SETTINGS_URL, body, format="json")

    def get_settings(self):
        self.client.force_authenticate(user=self.player)
        response = self.client.get(CV_SETTINGS_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["data"]

    def public(self, ip="10.0.0.9"):
        self.client.force_authenticate(user=None)
        return self._data(ip=ip)

    def store(self, **fields):
        PlayerCVSettings.objects.filter(pk=self.settings.pk).update(**fields)
        cache.clear()

    def stored(self):
        return PlayerCVSettings.objects.values("design", "show_branding").get(
            pk=self.settings.pk
        )

    def pro(self):
        self.grant(self.player, "player_pro")
        cache.clear()


class SettingDesignTests(CVDesignTestCase):

    def test_free_cannot_choose_pitch_minimal_or_hide_the_mark(self):
        self.go_live()
        for body in (
            {"design": "pitch"},
            {"design": "minimal"},
            {"show_branding": False},
            {"design": "classic", "show_branding": False},
        ):
            response = self.patch(body)
            self.assert_plan_required(
                response, K.PERSON_CV_DESIGNS, plan="player_free",
                upgrade="player_pro",
            )
        self.assertEqual(
            self.stored(), {"design": "classic", "show_branding": True}
        )

    def test_classic_and_the_mark_on_are_always_allowed(self):
        self.go_live()
        response = self.patch({"design": "classic", "show_branding": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        # Also as a way back from a design chosen on Pro.
        self.store(design="pitch", show_branding=False)
        response = self.patch({"design": "classic", "show_branding": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.stored(), {"design": "classic", "show_branding": True}
        )

    def test_with_plans_off_the_default_is_locked(self):
        # The catalog default is off: nobody has designs until plans say so.
        response = self.patch({"design": "pitch"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data["data"]["code"], "plan_required")
        self.assertIsNone(response.data["data"]["upgrade"])
        self.assertTrue(self.get_settings()["designs_locked"])

    def test_pro_chooses_a_design_and_hides_the_mark(self):
        self.go_live()
        self.pro()
        response = self.patch({"design": "minimal", "show_branding": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        data = response.data["data"]
        self.assertEqual(
            {key: data[key] for key in DESIGN_KEYS},
            {
                "design": "minimal",
                "show_branding": False,
                "effective_design": "minimal",
                "effective_show_branding": False,
                "designs_locked": False,
            },
        )
        self.assertEqual(
            self.stored(), {"design": "minimal", "show_branding": False}
        )

        response = self.patch({"design": "pitch"})
        self.assertEqual(response.data["data"]["effective_design"], "pitch")

    def test_an_unknown_design_is_invalid(self):
        self.go_live()
        self.pro()
        response = self.patch({"design": "neon"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["data"]["code"], "invalid")
        self.assertIn("design", response.data["data"]["errors"])
        self.assertEqual(self.stored()["design"], "classic")

    def test_a_non_boolean_mark_is_invalid(self):
        self.go_live()
        self.pro()
        response = self.patch({"show_branding": "nope"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["data"]["code"], "invalid")

    def test_a_coach_still_gets_the_cv_refusal_not_a_plan(self):
        coach = self._user("coachy", "Coach Y", role="coach")
        self.go_live()
        self.client.force_authenticate(user=coach)
        response = self.client.patch(
            CV_SETTINGS_URL, {"design": "pitch"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertNotEqual(response.data["data"].get("code"), "plan_required")


class EffectiveDesignTests(CVDesignTestCase):

    def test_the_settings_payload_carries_the_design_keys(self):
        data = self.get_settings()
        self.assertTrue(DESIGN_KEYS <= set(data))
        self.assertEqual(data["design"], "classic")
        self.assertTrue(data["show_branding"])

    def test_a_downgrade_keeps_the_stored_choice_and_shows_classic(self):
        # Chosen while on Pro…
        self.store(design="pitch", show_branding=False)
        # …and now Free.
        self.go_live()
        data = self.get_settings()
        self.assertEqual(data["design"], "pitch")
        self.assertFalse(data["show_branding"])
        self.assertEqual(data["effective_design"], "classic")
        self.assertTrue(data["effective_show_branding"])
        self.assertTrue(data["designs_locked"])
        # Nothing was rewritten.
        self.assertEqual(
            self.stored(), {"design": "pitch", "show_branding": False}
        )

        # It comes back with Pro.
        self.pro()
        data = self.get_settings()
        self.assertEqual(data["effective_design"], "pitch")
        self.assertFalse(data["effective_show_branding"])
        self.assertFalse(data["designs_locked"])

    def test_the_public_cv_carries_the_effective_values(self):
        self.store(design="minimal", show_branding=False)
        self.go_live()

        data = self.public()
        self.assertEqual(data["design"], "classic")
        self.assertTrue(data["show_branding"])

        self.pro()
        data = self.public(ip="10.0.0.10")
        self.assertEqual(data["design"], "minimal")
        self.assertFalse(data["show_branding"])
        # Never the stored-vs-effective split on the public page.
        self.assertNotIn("effective_design", data)
        self.assertNotIn("designs_locked", data)

    def test_choosing_a_design_clears_the_cached_public_cv(self):
        self.go_live()
        self.pro()
        self.assertEqual(self.public()["design"], "classic")  # now cached

        response = self.patch({"design": "pitch"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.public(ip="10.0.0.11")["design"], "pitch")


class PrintingIsNeverGatedTests(CVDesignTestCase):

    def test_the_reads_a_print_needs_answer_on_free(self):
        self.go_live()
        self.store(design="pitch")
        settings = self.get_settings()
        self.assertTrue(settings["designs_locked"])
        response = self._get(ip="10.0.0.12")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["data"]["design"], "classic")
