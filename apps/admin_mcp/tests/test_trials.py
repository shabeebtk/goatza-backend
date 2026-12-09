"""
post_trials: every trial through the app's own serializer and service, as the
configured org's owner, in one engine run; a preview saves nothing, a commit
saves each valid trial, an invalid one is reported and skipped.
"""

from unittest.mock import MagicMock

from django.test import override_settings

from apps.admin_mcp.engine import recorder
from apps.admin_mcp.models import InboxItem
from apps.admin_mcp.tests.base import (
    MEDIA,
    AdminMcpTestCase,
    call,
    make_inbox_item,
    make_user,
    org_with_owner,
)
from apps.admin_mcp.tools.base import REGISTRY, ToolError, validate_args

STORAGE = "apps.admin_mcp.engine.media.get_storage_service"


class TrialsTestCase(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        from apps.sports.models import Sport, SportPosition

        recorder.install()
        self.ops = make_user("ops", allowed=True)
        self.org, self.member = org_with_owner("goatzatrials")
        self.sport = Sport.objects.create(name="Football", icon_name="mdi:soccer")
        self.position = SportPosition.objects.create(sport=self.sport, name="Striker")
        self.storage = MagicMock()
        self.patch(STORAGE, return_value=self.storage)

    def trial(self, **overrides):
        body = {
            "title": "Kochi U15 Open Trials",
            "short_description": "Open selection trials for the U15 squad.",
            "description": "Bring boots and water.",
            "recruitment_type": "open_trial",
            "sport_id": str(self.sport.id),
            "positions": [{"position_id": str(self.position.id), "is_primary": True}],
            "sessions": [{
                "date": "2030-06-15", "start_time": "09:00", "venue_name": "Ambedkar Stadium",
                "location": {
                    "provider": "google", "external_id": "ChIJkochi", "name": "Ambedkar Stadium",
                    "type": "place", "city": "Kochi", "latitude": 9.9312, "longitude": 76.2673,
                },
            }],
            "age_categories": [{"title": "U15", "min_birth_year": 2015, "max_birth_year": 2016}],
            "contacts": [{"name": "Coach", "contact_type": "phone", "value": "+919876543210"}],
        }
        body.update(overrides)
        return body

    def post(self, trials, *, commit=False, **args):
        spec = REGISTRY["post_trials"]
        payload = {"trials": trials, "commit": commit, **args}
        self.assertEqual(validate_args(spec.input_schema, payload), [], payload)
        if not commit:
            return spec.handler(call(self.ops, **payload)).payload
        with self.captureOnCommitCallbacks(execute=False):
            return spec.handler(call(self.ops, **payload)).payload

    def trials(self):
        from apps.recruitments.models import Recruitment

        return Recruitment.objects.filter(organization=self.org)


class PreviewCommitTests(TrialsTestCase):

    def test_a_preview_saves_nothing_and_shows_the_trial(self):
        out = self.post([self.trial()])

        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["mode"], "preview")
        self.assertEqual(out["org"], "@goatzatrials")
        self.assertEqual(out["would_save"], 1)
        self.assertEqual(out["skipped"], 0)
        self.assertIn("rolled back", out["links_note"])
        report = out["trials"][0]
        self.assertTrue(report["ok"], report)
        self.assertNotIn("id", report)
        preview = report["preview"]
        self.assertEqual(preview["title"], "Kochi U15 Open Trials")
        self.assertEqual(preview["org"], "@goatzatrials")
        self.assertEqual(preview["status"], "active")
        self.assertEqual(preview["sessions"][0]["date"], "2030-06-15")
        self.assertEqual(preview["age_categories"][0]["birth_years"], [2015, 2016])
        self.assertEqual(preview["fee"], "Free")
        self.assertTrue(report["url"].startswith("https://goatza.test/r/"), report["url"])
        self.assertEqual(self.trials().count(), 0)

    def test_a_commit_saves_under_the_configured_org_with_its_media(self):
        image = make_inbox_item()

        out = self.post([self.trial(media=[{"inbox_id": image.short_id}])], commit=True)

        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["saved"], 1)
        self.assertNotIn("links_note", out)
        report = out["trials"][0]
        trial = self.trials().get()
        self.assertEqual(report["id"], str(trial.pk))
        self.assertEqual(report["url"], f"https://goatza.test/r/{trial.pk}")
        self.assertEqual(trial.status, "active")
        self.assertEqual(trial.created_by_member, self.member)
        media = trial.media.get()
        self.assertTrue(media.public_id.startswith(f"organizations/{self.org.id}/recruitments/"))
        self.assertEqual(media.file_url, f"{MEDIA}/{media.public_id}")
        self.assertEqual(report["preview"]["media_count"], 1)
        image.refresh_from_db()
        self.assertEqual(image.used_for_id, str(trial.pk))
        self.assertEqual(image.used_for_label, "Kochi U15 Open Trials")
        self.storage.copy_object.assert_called()

    def test_another_org_is_refused(self):
        with self.assertRaisesMessage(ToolError, "Trials can only be posted as: @goatzatrials."):
            self.post([self.trial()], org="someclub")

    def test_the_org_may_be_named_with_its_at(self):
        out = self.post([self.trial()], org="@GoatzaTrials")
        self.assertEqual(out["org"], "@goatzatrials")

    @override_settings(ADMIN_MCP_TRIALS_ORGS=[])
    def test_nothing_configured_is_refused(self):
        with self.assertRaisesMessage(ToolError, "ADMIN_MCP_TRIALS_ORGS is empty"):
            self.post([self.trial()])


class ValidationTests(TrialsTestCase):

    def test_errors_come_back_per_field(self):
        out = self.post([self.trial(title="", sport_id="00000000-0000-0000-0000-000000000000",
                                    contacts=[{"contact_type": "phone", "value": "12"}])])

        report = out["trials"][0]
        self.assertFalse(report["ok"])
        errors = report["errors"]
        self.assertIn("title", errors)
        self.assertIn("contacts[0].non_field_errors", errors)
        self.assertEqual(out["would_save"], 0)
        self.assertEqual(out["skipped"], 1)

    def test_one_invalid_trial_never_blocks_the_others(self):
        out = self.post(
            [self.trial(title="First"), self.trial(title=""), self.trial(title="Third")],
            commit=True,
        )

        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["saved"], 2)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual([r["ok"] for r in out["trials"]], [True, False, True])
        self.assertEqual(sorted(self.trials().values_list("title", flat=True)), ["First", "Third"])

    def test_a_media_failure_skips_that_trial_and_deletes_its_copies(self):
        good = make_inbox_item()
        used = make_inbox_item(used=True)

        out = self.post(
            [self.trial(title="With bad media", media=[{"inbox_id": good.short_id}, {"inbox_id": used.short_id}]),
             self.trial(title="Fine")],
            commit=True,
        )

        self.assertEqual(out["saved"], 1)
        self.assertIn("already used", out["trials"][0]["errors"]["media"][0])
        copied = [c.args[1] for c in self.storage.copy_object.call_args_list]
        self.assertEqual(len(copied), 2)
        self.assertEqual(sorted(c.args[0] for c in self.storage.delete_file.call_args_list), sorted(copied))
        good.refresh_from_db()
        self.assertIsNone(good.used_at)
        self.assertEqual(list(self.trials().values_list("title", flat=True)), ["Fine"])

    def test_a_place_without_coordinates_carries_the_hint(self):
        no_coords = {"provider": "google", "external_id": "ChIJnew", "name": "Ambedkar Stadium",
                     "type": "place", "city": "Kochi"}
        at_session = self.trial()
        at_session["sessions"] = [{**at_session["sessions"][0], "location": no_coords}]

        out = self.post([self.trial(title="Trial venue", location=no_coords), at_session, self.trial(title="Fine")])

        for report in out["trials"][:2]:
            self.assertFalse(report["ok"], report)
            self.assertEqual(report["errors"]["location"], ["Latitude and Longitude are required"])
            self.assertEqual(report["hint"], "Look the venue up with find_place → place_location.")
        self.assertTrue(out["trials"][2]["ok"])
        self.assertNotIn("hint", out["trials"][2])

    def test_the_hint_reads_any_location_key_and_only_a_coordinates_error(self):
        from apps.admin_mcp.tools.trials import LOCATION_HINT, location_hint

        required = ["Latitude and Longitude are required"]
        hinted = [
            {"location": required},
            {"sessions[1].location": required},
            {"location.latitude": ["Invalid latitude/longitude values"]},
        ]
        plain = [
            {"title": required},
            {"location": ["This field may not be blank."]},
            {"relocation": required},
            {},
        ]
        for errors in hinted:
            self.assertEqual(location_hint(errors), LOCATION_HINT, errors)
        for errors in plain:
            self.assertIsNone(location_hint(errors), errors)

    def test_the_schema_sends_every_location_to_the_place_tools(self):
        schema = REGISTRY["post_trials"].input_schema["properties"]["trials"]["items"]
        help_text = (
            "Needs latitude and longitude: get it with find_place → place_location and pass its "
            "`location` as is. Never invent coordinates."
        )

        self.assertIn(help_text, schema["properties"]["location"]["description"])
        session = schema["properties"]["sessions"]["items"]["properties"]["location"]
        self.assertIn(help_text, session["description"])

    def test_the_schema_caps_media_and_refuses_unknown_fields(self):
        schema = REGISTRY["post_trials"].input_schema
        too_many = {"trials": [self.trial(media=[{"inbox_id": "x"}] * 11)]}
        unknown = {"trials": [self.trial(colour="red")]}

        self.assertTrue(validate_args(schema, too_many))
        self.assertTrue(validate_args(schema, unknown))


class DefaultsTests(TrialsTestCase):

    def test_apply_method_defaults(self):
        out = self.post(
            [
                self.trial(title="Contact"),
                self.trial(title="External", external_apply_url="https://forms.example.com/u15"),
                self.trial(title="In app", apply_method="goatza"),
            ],
            commit=True,
        )

        self.assertEqual(out["saved"], 3, out)
        methods = dict(self.trials().values_list("title", "apply_method"))
        self.assertEqual(methods, {"Contact": "contact", "External": "external", "In app": "goatza"})
        self.assertEqual(out["trials"][1]["preview"]["apply"],
                         {"method": "external", "url": "https://forms.example.com/u15"})

    def test_contact_needs_a_contact(self):
        out = self.post([self.trial(contacts=[])])

        self.assertIn("At least one contact required.", str(out["trials"][0]["errors"]))

    def test_the_source_line_ends_the_description(self):
        self.post(
            [self.trial(source={"name": "Kerala FA", "url": "https://kfa.example/posts/77"})],
            commit=True,
        )

        self.assertTrue(
            self.trials().get().description.endswith(
                "Bring boots and water.\n\nSource: Kerala FA · https://kfa.example/posts/77"
            )
        )

    def test_a_source_without_a_description_is_the_description(self):
        self.post([self.trial(description="", source={"name": "Instagram"})], commit=True)

        self.assertEqual(self.trials().get().description, "Source: Instagram")


class DuplicateTests(TrialsTestCase):

    def test_same_title_first_date_and_city_is_flagged(self):
        self.post([self.trial()], commit=True)
        first = self.trials().get()

        out = self.post([self.trial(title="Kochi  U15 open trials!")])

        warnings = out["trials"][0]["warnings"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("same title, first date and city", warnings[0])
        self.assertIn(str(first.pk), warnings[0])
        self.assertTrue(out["trials"][0]["ok"])

    def test_the_same_source_link_is_flagged(self):
        self.post([self.trial(source={"name": "KFA", "url": "https://kfa.example/p/1"})], commit=True)

        out = self.post([self.trial(title="Something else", source={"name": "KFA", "url": "https://kfa.example/p/1"})])

        self.assertIn("same source link", out["trials"][0]["warnings"][0])

    def test_with_recruitments_hidden_the_check_is_skipped_and_says_so(self):
        from datetime import date

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from apps.admin_mcp.engine.guards import Guard, guarded, load_rules
        from apps.admin_mcp.models import BlockRule
        from apps.admin_mcp.tools.trials import duplicate_check

        self.post([self.trial(source={"name": "KFA", "url": "https://kfa.example/p/1"})], commit=True)
        BlockRule.objects.create(target="recruitments.*", mode="hidden")
        rules = load_rules()
        validated = {"title": "Kochi U15 Open Trials", "sessions": [{"date": date(2030, 6, 15)}],
                     "location": {"city": "Kochi"}}

        # Under the engine's own guard: nothing is refused, because nothing
        # hidden is read.
        with CaptureQueriesContext(connection) as queries, guarded(Guard(rules)) as guard:
            warnings = duplicate_check(validated, "https://kfa.example/p/1", rules)

        self.assertEqual(warnings, [
            "Duplicate check skipped: a block rule hides recruitments.Recruitment, recruitments.TrialSession."
        ])
        self.assertEqual(guard.blocked, [])
        self.assertEqual(len(queries), 0)

    def test_without_rules_the_check_runs(self):
        from apps.admin_mcp.engine.guards import load_rules
        from apps.admin_mcp.tools.trials import duplicate_check

        self.post([self.trial(source={"name": "KFA", "url": "https://kfa.example/p/1"})], commit=True)

        warnings = duplicate_check({"title": "Other"}, "https://kfa.example/p/1", load_rules())

        self.assertEqual(len(warnings), 1)
        self.assertIn("same source link", warnings[0])

    def test_a_different_date_is_not_a_duplicate(self):
        self.post([self.trial()], commit=True)
        later = self.trial()
        later["sessions"] = [{**later["sessions"][0], "date": "2030-07-01"}]

        out = self.post([later])

        self.assertEqual(out["trials"][0]["warnings"], [])


class UnusedHelpersTests(TrialsTestCase):

    def test_inbox_items_stay_unused_after_a_preview(self):
        image = make_inbox_item()

        out = self.post([self.trial(media=[{"inbox_id": image.short_id}])])

        self.assertTrue(out["trials"][0]["ok"], out)
        self.assertEqual(out["trials"][0]["preview"]["media_count"], 1)
        self.assertFalse(InboxItem.objects.filter(used_at__isnull=False).exists())
        self.assertEqual(self.storage.method_calls, [])
