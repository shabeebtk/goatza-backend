"""
0012 names ``person.training_pro_library`` "Pro drills, routines & programs"
(Training T3 programs), changing only a name nobody edited.
"""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps as django_apps
from rest_framework.test import APITestCase

from apps.billing.catalog import FEATURES
from apps.billing.catalog import FeatureKey as K
from apps.billing.models import Feature
from apps.billing.tests.base import PlansMixin

KEY = str(K.PERSON_TRAINING_PRO_LIBRARY)
OLD_NAME = "Pro drills & Goatza routines"
NEW_NAME = "Pro drills, routines & programs"
MIGRATION = "apps.billing.migrations.0012_training_pro_library_name"


def name():
    return Feature.objects.get(key=KEY).name


class TrainingProLibraryNameTests(PlansMixin, APITestCase):

    def run_function(self, attribute):
        function = getattr(import_module(MIGRATION), attribute)
        with patch("apps.billing.signals.enqueue") as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            changed = function(django_apps, None)
        enqueue.assert_not_called()  # words decide no entitlement: no badge sync
        return changed

    def test_the_catalog_carries_the_new_name(self):
        row = next(
            feature for rows in FEATURES.values() for feature in rows if feature["key"] == KEY
        )
        self.assertEqual(row["name"], NEW_NAME)
        self.assertEqual(name(), NEW_NAME)  # a fresh database is seeded with it

    def test_it_renames_an_untouched_row_and_back(self):
        Feature.objects.filter(key=KEY).update(name=OLD_NAME)
        self.assertEqual(self.run_function("rename"), 1)
        self.assertEqual(name(), NEW_NAME)
        self.assertEqual(self.run_function("rename"), 0)  # again: nothing to do

        self.assertEqual(self.run_function("rename_back"), 1)
        self.assertEqual(name(), OLD_NAME)

    def test_a_founders_edit_is_kept_both_ways(self):
        Feature.objects.filter(key=KEY).update(name="Pro training")
        self.assertEqual(self.run_function("rename"), 0)
        self.assertEqual(self.run_function("rename_back"), 0)
        self.assertEqual(name(), "Pro training")
