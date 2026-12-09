"""
import_training_library as a tool: the same import as the management command
(apps/training/services/library_import.py), previewed and committed by the
engine. The command's own output is covered by the training app's
test_catalog_commands, which must still pass unchanged.
"""

import io
import json
import os

from django.core.management import call_command

from apps.admin_mcp.tests.base import AdminMcpTestCase, call, make_user
from apps.admin_mcp.tools.base import REGISTRY, validate_args

STARTER = os.path.join("apps", "training", "data", "library_starter.json")


class ImportLibraryToolTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        from apps.sports.models import Sport

        Sport.objects.create(name="Football", icon_name="mdi:soccer")
        call_command("seed_training_catalog", stdout=io.StringIO())
        self.ops = make_user("ops", allowed=True)
        with open(STARTER, encoding="utf-8") as handle:
            self.starter = json.load(handle)

    def run_tool(self, **args):
        spec = REGISTRY["import_training_library"]
        self.assertEqual(validate_args(spec.input_schema, args), [], args)
        return spec.handler(call(self.ops, **args)).payload

    def test_a_preview_reports_every_row_and_saves_nothing(self):
        from apps.training.models import Exercise, TrainingRoutine

        out = self.run_tool(payload=self.starter, publish=True)

        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["mode"], "preview")
        self.assertEqual(out["counts"]["exercises"], {"created": 12, "updated": 0, "skipped": 0})
        self.assertEqual(out["counts"]["routines"], {"created": 2, "updated": 0, "skipped": 0})
        self.assertEqual(len([r for r in out["rows"] if r["kind"] == "exercises"]), 12)
        self.assertNotIn("dry_run", out)
        self.assertIn("nothing was saved", out["note"])
        self.assertFalse(Exercise.objects.exists())
        self.assertFalse(TrainingRoutine.objects.exists())

    def test_a_commit_saves_and_a_second_commit_updates(self):
        from apps.training.models import Exercise

        first = self.run_tool(payload=self.starter, publish=True, commit=True)
        again = self.run_tool(payload=self.starter, publish=True, commit=True)

        self.assertEqual(first["status"], "ok", first)
        self.assertEqual(first["mode"], "commit")
        self.assertEqual(Exercise.objects.filter(owner__isnull=True, is_published=True).count(), 12)
        self.assertEqual(again["counts"]["exercises"], {"created": 0, "updated": 12, "skipped": 0})

    def test_a_bad_row_is_skipped_with_its_reason(self):
        from apps.training.models import Exercise

        payload = {"version": 1, "exercises": [
            {"slug": "good-one", "name": "Good one", "category": "strength", "measure": "reps",
             "level": "beginner", "sports": [], "defaults": {"reps": 10}},
            {"slug": "bad-one", "name": "Bad one", "category": "nope", "measure": "reps", "level": "beginner"},
        ]}

        out = self.run_tool(payload=payload, commit=True)

        self.assertEqual(out["counts"]["exercises"], {"created": 1, "updated": 0, "skipped": 1})
        skipped = [r for r in out["rows"] if r["result"] == "skipped"]
        self.assertEqual(skipped[0]["slug"], "bad-one")
        self.assertTrue(skipped[0]["reason"])
        self.assertTrue(any("bad-one" in line for line in out["reasons"]))
        self.assertTrue(Exercise.objects.filter(slug="good-one", is_published=False).exists())

    def test_a_payload_that_is_not_version_one_is_refused(self):
        spec = REGISTRY["import_training_library"]
        self.assertTrue(validate_args(spec.input_schema, {"payload": {"version": 2}}))

        out = spec.handler(call(self.ops, payload={"version": 2})).payload

        self.assertEqual(out["status"], "error")
        self.assertEqual(out["error"], 'The file must be an object with "version": 1.')
