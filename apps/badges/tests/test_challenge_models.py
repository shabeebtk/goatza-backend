"""Challenge models, the reward badge (``sync_badge``) and the admin."""

import datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, override_settings
from django.utils import timezone

from apps.badges.admin import BadgeAdminForm, ChallengeAdminForm
from apps.badges.models import Badge, Challenge, ChallengeEntry
from apps.badges.services.challenge_service import ChallengeService
from apps.badges.tests.challenges_base import ChallengesTestBase


class ChallengeModelTests(ChallengesTestBase):

    def challenge(self, **fields):
        values = {
            "slug": "spring", "name": "Spring", "description": "", "icon": "mdi:flower",
            "counter": "training_sessions", "target": 10, "unit": "sessions",
            "unit_singular": "session", "starts_on": datetime.date(2027, 3, 1),
            "ends_on": datetime.date(2027, 3, 31),
        }
        values.update(fields)
        return Challenge(**values)

    def test_a_valid_challenge_saves_without_a_badge_until_synced(self):
        challenge = self.challenge()
        challenge.save()
        self.assertIsNone(challenge.badge)
        self.assertFalse(challenge.is_published)

    def test_the_end_is_not_before_the_start(self):
        with self.assertRaisesMessage(ValidationError, "can't be before the start"):
            self.challenge(ends_on=datetime.date(2027, 2, 28)).save()
        self.challenge(slug="one-day", ends_on=datetime.date(2027, 3, 1)).save()

    def test_at_most_92_days(self):
        start = datetime.date(2027, 1, 1)
        self.challenge(slug="ninety-two", starts_on=start,
                       ends_on=start + datetime.timedelta(days=91)).save()
        with self.assertRaisesMessage(ValidationError, "at most 92 days"):
            self.challenge(slug="ninety-three", starts_on=start,
                           ends_on=start + datetime.timedelta(days=92)).save()

    def test_only_a_windowable_counter(self):
        for counter in ("longest_streak_weeks", "programs_completed"):
            with self.assertRaisesMessage(ValidationError, "can't be counted between dates"):
                self.challenge(counter=counter).save()
        with self.assertRaisesMessage(ValidationError, "can't be counted between dates"):
            self.challenge(counter="challenge_completed", param="spring").save()
        with self.assertRaisesMessage(ValidationError, "Choose a counter"):
            self.challenge(counter="goals").save()

    def test_the_param_rules(self):
        with self.assertRaisesMessage(ValidationError, "needs a param"):
            self.challenge(counter="category_count").save()
        with self.assertRaisesMessage(ValidationError, "takes no param"):
            self.challenge(param="ball_mastery").save()
        with self.assertRaisesMessage(ValidationError, "isn't a training category key"):
            self.challenge(counter="category_made", param="juggling").save()
        self.challenge(counter="category_made", param="shooting").save()

    def test_the_name_and_target_ranges(self):
        with self.assertRaisesMessage(ValidationError, "2–60"):
            self.challenge(name="A").save()
        with self.assertRaisesMessage(ValidationError, "2–60"):
            self.challenge(name="x" * 61).save()
        for target in (0, 1_000_001):
            with self.assertRaises(ValidationError):
                self.challenge(target=target).save()
        self.challenge(name="x" * 60, target=1_000_000).save()

    def test_the_slug_is_read_only_once_saved(self):
        challenge = self.challenge()
        challenge.save()
        challenge.slug = "summer"
        with self.assertRaisesMessage(ValidationError, "slug can't be changed"):
            challenge.save()
        challenge.refresh_from_db()
        challenge.name = "Spring sprint"
        challenge.save()

    def test_one_entry_per_player(self):
        challenge = self.make_challenge()
        self.enter(challenge)
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            self.enter(challenge)


class SyncBadgeTests(ChallengesTestBase):

    def test_the_badge_is_made_from_the_challenge(self):
        challenge = self.make_challenge("spring", name="Spring sprint", sports=[self.football],
                                        order=4, sync=False)
        badge = ChallengeService.sync_badge(challenge)
        challenge.refresh_from_db()
        self.assertEqual(challenge.badge, badge)
        self.assertEqual(badge.key, "challenge_spring")
        self.assertEqual(badge.name, "Spring sprint")
        self.assertEqual(badge.description, "Completed Spring sprint")
        self.assertEqual(badge.icon, "mdi:rocket-launch-outline")
        self.assertEqual((badge.counter, badge.param), ("challenge_completed", "spring"))
        self.assertEqual((badge.unit, badge.unit_singular), ("challenge", "challenge"))
        self.assertTrue(badge.is_active)
        self.assertEqual(badge.order, 4)
        self.assertEqual(badge.area, "challenges")
        self.assertEqual(dict(badge.tiers.values_list("tier", "threshold")), {"gold": 1})
        self.assertEqual(set(badge.sports.all()), {self.football})

    def test_it_keeps_the_badge_in_step(self):
        challenge = self.make_challenge("spring", sports=[self.football])
        badge_id = challenge.badge_id
        challenge.name = "Spring into it"
        challenge.icon = "mdi:flower"
        challenge.save()
        challenge.sports.set([self.football, self.cricket])
        ChallengeService.sync_badge(challenge)

        badge = Badge.objects.get(pk=badge_id)
        self.assertEqual(Badge.objects.filter(counter="challenge_completed").count(), 1)
        self.assertEqual((badge.name, badge.icon), ("Spring into it", "mdi:flower"))
        self.assertEqual(badge.description, "Completed Spring into it")
        self.assertEqual(set(badge.sports.all()), {self.football, self.cricket})

        challenge.sports.set([])
        ChallengeService.sync_badge(challenge)
        self.assertFalse(badge.sports.exists())

    def test_it_puts_the_tier_back(self):
        challenge = self.make_challenge()
        challenge.badge.tiers.all().delete()
        ChallengeService.sync_badge(challenge)
        self.assertEqual(dict(challenge.badge.tiers.values_list("tier", "threshold")), {"gold": 1})

    def test_a_sixty_character_name_fits_the_badge_but_an_admin_badge_stays_at_forty(self):
        challenge = self.make_challenge("long", name="x" * 60)
        self.assertEqual(challenge.badge.name, "x" * 60)
        self.assertEqual(len(challenge.badge.key), len("challenge_long"))
        with self.assertRaisesMessage(ValidationError, "2–40"):
            Badge(key="admin_made", name="y" * 41, description="Counts", icon="mdi:star",
                  unit="sessions", unit_singular="session", counter="training_sessions").save()

    def test_a_sixty_character_slug_makes_a_seventy_character_key(self):
        slug = "s" * 60
        challenge = self.make_challenge(slug)
        self.assertEqual(challenge.badge.key, f"challenge_{slug}")


class ChallengeAdminFormTests(ChallengesTestBase):

    def form(self, **fields):
        data = {
            "slug": "admin-made", "name": "Admin made", "description": "Do it.",
            "icon": "mdi:star", "counter": "training_sessions", "param": "", "target": "5",
            "unit": "sessions", "unit_singular": "session", "starts_on": "2027-02-01",
            "ends_on": "2027-02-28", "sports": [], "order": "0", "is_published": "on",
        }
        data.update(fields)
        return ChallengeAdminForm(data=data)

    def test_the_counter_select_holds_only_windowable_counters(self):
        keys = [key for key, _ in self.form().fields["counter"].choices]
        self.assertIn("training_sessions", keys)
        self.assertIn("category_count", keys)
        for key in ("longest_streak_weeks", "programs_completed", "challenge_completed"):
            self.assertNotIn(key, keys)
        self.assertFalse(self.form(counter="longest_streak_weeks").is_valid())

    def test_the_badge_admin_cannot_pick_challenge_completed(self):
        keys = [key for key, _ in BadgeAdminForm().fields["counter"].choices]
        self.assertNotIn("challenge_completed", keys)
        self.assertIn("training_sessions", keys)

    def test_the_rules_show_as_form_errors(self):
        form = self.form(ends_on="2027-01-01")
        self.assertFalse(form.is_valid())
        self.assertIn("can't be before the start", " ".join(form.non_field_errors()))


# The plain static storage, for the reason apps/pwa/tests/test_admin.py gives.
@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class ChallengeAdminPageTests(ChallengesTestBase):

    def setUp(self):
        super().setUp()
        admin_user = get_user_model().objects.create_superuser(
            email="founder@example.com", password="pass1234"
        )
        self.browser = Client()
        self.browser.force_login(admin_user)

    def add_data(self, **fields):
        data = {
            "slug": "admin-made", "name": "Admin made", "description": "Do it.",
            "icon": "mdi:star", "counter": "training_sessions", "param": "", "target": "5",
            "unit": "sessions", "unit_singular": "session", "starts_on": "2027-02-01",
            "ends_on": "2027-02-28", "sports": [str(self.football.id)], "order": "0",
            "is_published": "on", "_save": "Save",
        }
        data.update(fields)
        return data

    def test_saving_in_the_admin_makes_the_badge_with_the_sports(self):
        response = self.browser.post("/admin/badges/challenge/add/", self.add_data())
        self.assertEqual(response.status_code, 302, response.content.decode()[:2000])
        challenge = Challenge.objects.get(slug="admin-made")
        self.assertIsNotNone(challenge.badge)
        self.assertEqual(challenge.badge.key, "challenge_admin-made")
        self.assertEqual(set(challenge.badge.sports.all()), {self.football})

        # an edit keeps it in step (the slug is not on the change form)
        change = self.add_data(name="Admin renamed", sports=[])
        change.pop("slug")
        response = self.browser.post(f"/admin/badges/challenge/{challenge.id}/change/", change)
        self.assertEqual(response.status_code, 302, response.content.decode()[:2000])
        challenge.refresh_from_db()
        self.assertEqual(challenge.slug, "admin-made")
        self.assertEqual(challenge.badge.name, "Admin renamed")
        self.assertFalse(challenge.badge.sports.exists())

    def test_the_pages_render_and_the_slug_is_read_only_once_saved(self):
        challenge = self.make_challenge()
        other = self.make_player("ravi")
        self.enter(challenge)
        self.enter(challenge, user=other, completed_at=timezone.now(), value_at_completion=3)
        for url in (
            "/admin/badges/challenge/",
            "/admin/badges/challenge/add/",
            f"/admin/badges/challenge/{challenge.id}/change/",
            "/admin/badges/challengeentry/",
            "/admin/badges/challengeentry/?completed=yes",
            f"/admin/badges/challengeentry/{self.entry(challenge).id}/change/",
            f"/admin/badges/badge/{challenge.badge_id}/change/",
        ):
            self.assertEqual(self.browser.get(url).status_code, 200, url)

        listing = self.browser.get("/admin/badges/challenge/").content.decode()
        self.assertIn("Kickoff", listing)
        change_page = self.browser.get(f"/admin/badges/challenge/{challenge.id}/change/").content.decode()
        self.assertNotIn('name="slug"', change_page)
        self.assertIn("the Training home", change_page)
        self.assertIn('name="slug"', self.browser.get("/admin/badges/challenge/add/").content.decode())

        filtered = self.browser.get("/admin/badges/challengeentry/?completed=yes").content.decode()
        self.assertIn("ravi", filtered)
        self.assertNotIn("asha", filtered)

    def test_entries_are_read_only_and_the_badge_is_not_editable_by_hand(self):
        challenge = self.make_challenge()
        self.enter(challenge)
        self.assertEqual(self.browser.get("/admin/badges/challengeentry/add/").status_code, 403)
        badge_page = self.browser.get(f"/admin/badges/badge/{challenge.badge_id}/change/").content.decode()
        self.assertNotIn('name="name"', badge_page)
        response = self.browser.post(f"/admin/badges/badge/{challenge.badge_id}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Badge.objects.filter(pk=challenge.badge_id).exists())

    def test_a_joined_challenge_cannot_be_deleted_and_an_empty_one_takes_its_badge(self):
        joined = self.make_challenge("joined")
        self.enter(joined)
        response = self.browser.post(f"/admin/badges/challenge/{joined.id}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Challenge.objects.filter(pk=joined.pk).exists())

        empty = self.make_challenge("empty")
        badge_id = empty.badge_id
        response = self.browser.post(f"/admin/badges/challenge/{empty.id}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Challenge.objects.filter(pk=empty.pk).exists())
        self.assertFalse(Badge.objects.filter(pk=badge_id).exists())
        self.assertTrue(ChallengeEntry.objects.filter(challenge=joined).exists())
