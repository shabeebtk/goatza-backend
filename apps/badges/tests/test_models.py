from django.core.exceptions import ValidationError

from apps.badges.models import Badge, BadgeTier
from apps.badges.tests.base import BadgesTestBase


class BadgeModelTests(BadgesTestBase):

    def badge(self, **fields):
        values = {
            "key": "new_badge", "name": "New badge", "description": "Counts",
            "icon": "mdi:star", "unit": "sessions", "unit_singular": "session",
            "counter": "training_sessions",
        }
        values.update(fields)
        return Badge(**values)

    def test_a_valid_badge_saves(self):
        self.badge().save()
        self.assertTrue(Badge.objects.filter(key="new_badge").exists())
        self.assertEqual(Badge.objects.get(key="new_badge").area, "training")

    def test_an_unknown_counter_is_refused(self):
        with self.assertRaisesMessage(ValidationError, "Choose a counter"):
            self.badge(counter="goals").save()

    def test_the_param_is_required_exactly_when_the_counter_needs_one(self):
        with self.assertRaisesMessage(ValidationError, "needs a param"):
            self.badge(counter="category_count").save()
        with self.assertRaisesMessage(ValidationError, "takes no param"):
            self.badge(param="ball_mastery").save()
        self.badge(counter="category_count", param="ball_mastery").save()

    def test_a_category_param_must_exist(self):
        with self.assertRaisesMessage(ValidationError, "isn't a training category key"):
            self.badge(counter="category_made", param="juggling").save()

    def test_the_name_is_two_to_forty_characters(self):
        with self.assertRaisesMessage(ValidationError, "2–40"):
            self.badge(name="A").save()

    def test_the_key_is_read_only_once_saved(self):
        badge = self.badge()
        badge.save()
        badge.key = "renamed"
        with self.assertRaisesMessage(ValidationError, "can't be changed"):
            badge.save()
        badge.refresh_from_db()
        badge.name = "Renamed fine"
        badge.save()


class BadgeTierModelTests(BadgesTestBase):

    def setUp(self):
        super().setUp()
        self.badge = self.make_badge("tiers", "training_sessions", {"bronze": 10, "silver": 50})

    def test_thresholds_must_rise_against_the_siblings(self):
        with self.assertRaisesMessage(ValidationError, "Thresholds must rise"):
            BadgeTier.objects.create(badge=self.badge, tier="gold", threshold=50)
        BadgeTier.objects.create(badge=self.badge, tier="gold", threshold=51)

    def test_a_lower_tier_above_a_higher_one_is_refused(self):
        bronze = self.badge.tiers.get(tier="bronze")
        bronze.threshold = 60
        with self.assertRaisesMessage(ValidationError, "Thresholds must rise"):
            bronze.save()

    def test_a_tier_once_per_badge(self):
        with self.assertRaises(ValidationError):
            BadgeTier.objects.create(badge=self.badge, tier="silver", threshold=80)

    def test_the_threshold_range(self):
        badge = self.make_badge("range", "training_sessions", {})
        with self.assertRaises(ValidationError):
            BadgeTier.objects.create(badge=badge, tier="bronze", threshold=0)
        with self.assertRaises(ValidationError):
            BadgeTier.objects.create(badge=badge, tier="bronze", threshold=10_000_001)


class BadgeAdminFormsetTests(BadgesTestBase):
    """The inline formset checks the whole new set: at least one tier, rising."""

    def formset(self, badge, rows):
        from apps.badges.admin import BadgeTierFormSet, BadgeTierForm
        from django.forms.models import inlineformset_factory

        FormSet = inlineformset_factory(
            Badge, BadgeTier, form=BadgeTierForm, formset=BadgeTierFormSet,
            fields=("tier", "threshold"), extra=0, can_delete=True,
        )
        existing = list(badge.tiers.order_by("threshold"))
        data = {
            "tiers-TOTAL_FORMS": str(len(rows)),
            "tiers-INITIAL_FORMS": str(len(existing)),
            "tiers-MIN_NUM_FORMS": "0",
            "tiers-MAX_NUM_FORMS": "3",
        }
        for index, (tier, threshold, delete) in enumerate(rows):
            if index < len(existing):
                data[f"tiers-{index}-id"] = str(existing[index].id)
            data[f"tiers-{index}-badge"] = str(badge.id)
            data[f"tiers-{index}-tier"] = tier
            data[f"tiers-{index}-threshold"] = str(threshold)
            if delete:
                data[f"tiers-{index}-DELETE"] = "on"
        return FormSet(data, instance=badge, prefix="tiers")

    def test_raising_every_threshold_in_one_save_is_allowed(self):
        badge = self.make_badge("raise", "training_sessions", {"bronze": 10, "silver": 50, "gold": 150})
        formset = self.formset(badge, [("bronze", 200, False), ("silver", 400, False), ("gold", 900, False)])
        self.assertTrue(formset.is_valid(), formset.non_form_errors() or formset.errors)
        formset.save()
        self.assertEqual(
            dict(badge.tiers.values_list("tier", "threshold")),
            {"bronze": 200, "silver": 400, "gold": 900},
        )

    def test_a_set_that_does_not_rise_is_refused(self):
        badge = self.make_badge("flat", "training_sessions", {"bronze": 10, "silver": 50})
        formset = self.formset(badge, [("bronze", 60, False), ("silver", 50, False)])
        self.assertFalse(formset.is_valid())
        self.assertIn("Thresholds must rise", str(formset.non_form_errors()))

    def test_at_least_one_tier(self):
        badge = self.make_badge("empty", "training_sessions", {"bronze": 10})
        formset = self.formset(badge, [("bronze", 10, True)])
        self.assertFalse(formset.is_valid())
        self.assertIn("at least one tier", str(formset.non_form_errors()))
