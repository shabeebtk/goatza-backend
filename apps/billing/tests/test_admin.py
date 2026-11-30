"""
The founder's switchboard. These render the real admin pages and post the real
forms: every rule the services hold has to hold here too.
"""

from datetime import timedelta

from django.conf import settings
from django.contrib import admin
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey as K
from apps.billing.models import (
    BillingSettings,
    Feature,
    FeatureOverride,
    Plan,
    PlanFeature,
    PlanGrant,
)
from apps.billing.tests.base import PlansMixin, account_of
from apps.organization.models import Organization


# The plain static storage, for the reason apps/pwa/tests/test_admin.py gives.
@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    },
)
class AdminTestBase(PlansMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.admin_user = User.objects.create_superuser(
            email="founder@example.com", password="pass1234"
        )
        self.client.force_login(self.admin_user)
        self.player = User.objects.create_user(
            email="player@example.com", password="pass1234", username="adminplayer"
        )
        self.org = Organization.objects.create(
            name="Admin FC", username="adminfc", type=Organization.Type.CLUB
        )

    def url(self, model, page, *args):
        return reverse(f"admin:billing_{model}_{page}", args=args)

    def form(self, url):
        """The page's own form values, so a post sends back what it was shown."""
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = {}
        form = response.context["adminform"].form
        for name, field in form.fields.items():
            data[form.add_prefix(name)] = self._plain(form[name].value())
        for formset in response.context["inline_admin_formsets"]:
            formset = formset.formset
            for name in formset.management_form.fields:
                key = formset.management_form.add_prefix(name)
                data[key] = formset.management_form[name].value()
            for row in formset.forms:
                for name in row.fields:
                    data[row.add_prefix(name)] = self._plain(row[name].value())
        # What a browser sends: no unticked boxes and no empty values. By
        # identity, because 0 is a value (a management form is full of them).
        return {
            key: value for key, value in data.items()
            if value is not None and value is not False
        }

    @staticmethod
    def _plain(value):
        return str(value) if hasattr(value, "hex") else value

    def save(self, url, data):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data, follow=False)

    def assert_saved(self, response):
        self.assertEqual(
            response.status_code, 302,
            getattr(response, "context", None) and response.context.get("errors"),
        )


class SwitchboardTests(AdminTestBase):

    def test_everything_is_registered_with_help_on_every_field(self):
        for model in (
            BillingSettings, Feature, Plan, PlanGrant, FeatureOverride
        ):
            self.assertIn(model, admin.site._registry)
        for model in (Feature, Plan, PlanGrant, FeatureOverride, BillingSettings):
            for field in model._meta.concrete_fields:
                if field.name in ("id", "created_at", "updated_at"):
                    continue
                self.assertTrue(field.help_text, f"{model.__name__}.{field.name}")

    def test_the_list_opens_the_one_row(self):
        response = self.client.get(self.url("billingsettings", "changelist"))
        self.assertRedirects(
            response, self.url("billingsettings", "change", 1)
        )

    def test_it_can_be_neither_added_nor_deleted(self):
        self.assertEqual(
            self.client.get(self.url("billingsettings", "add")).status_code, 403
        )
        self.assertEqual(
            self.client.get(self.url("billingsettings", "delete", 1)).status_code, 403
        )

    def test_flipping_a_switch_is_live_at_once(self):
        account = account_of(self.org)
        self.assertEqual(entitlements.limit_of(account, K.ORG_SQUADS), 50)
        self.assert_saved(self.save(
            self.url("billingsettings", "change", 1), {"plans_live": "on"}
        ))
        self.assertEqual(entitlements.limit_of(account, K.ORG_SQUADS), 2)
        self.assertFalse(BillingSettings.get_solo().pricing_visible)


class FeatureAdminTests(AdminTestBase):

    def test_the_list_and_its_switches(self):
        url = self.url("feature", "changelist")
        response = self.client.get(url, {"audience": "organization"})
        self.assertContains(response, "org.squads")
        self.assertContains(response, "No limit")      # org.active_trials' default
        self.assertNotContains(response, "person.highlights")

        formset = response.context["cl"].formset
        data = {}
        for name in formset.management_form.fields:
            data[formset.management_form.add_prefix(name)] = (
                formset.management_form[name].value()
            )
        for form in formset.forms:
            for name in form.fields:
                value = form[name].value()
                if value is not None and value is not False:
                    data[form.add_prefix(name)] = self._plain(value)
            if form.instance.key == "org.squads":
                data.pop(form.add_prefix("enforced"))
        data["_save"] = "Save"

        self.switch(plans_live=True)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{url}?audience=organization", data)
        self.assertEqual(response.status_code, 302)

        self.assertFalse(Feature.objects.get(key="org.squads").enforced)
        self.assertTrue(Feature.objects.get(key="org.members").enforced)
        # Straight into force: the save cleared the cache.
        self.assertEqual(
            entitlements.limit_of(account_of(self.org), K.ORG_SQUADS), 50
        )

    def test_the_key_is_read_only_once_it_exists(self):
        feature = Feature.objects.get(key="org.squads")
        response = self.client.get(self.url("feature", "change", feature.pk))
        self.assertNotIn("key", response.context["adminform"].form.fields)
        self.assertIn(
            "key",
            self.client.get(
                self.url("feature", "add")
            ).context["adminform"].form.fields,
        )

    def test_a_broken_message_is_a_form_error(self):
        feature = Feature.objects.get(key="org.squads")
        url = self.url("feature", "change", feature.pk)
        data = self.form(url)
        data["limit_message"] = "You have {cuont}."
        response = self.save(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "{cuont}")

    def test_changing_the_words(self):
        feature = Feature.objects.get(key="org.squads")
        url = self.url("feature", "change", feature.pk)
        data = self.form(url)
        data["limit_message"] = "Only {count} on {plan}."
        self.assert_saved(self.save(url, data))
        feature.refresh_from_db()
        self.assertEqual(feature.limit_message, "Only {count} on {plan}.")


class PlanAdminTests(AdminTestBase):

    def setUp(self):
        super().setUp()
        self.free = Plan.objects.get(key="club_free")
        self.pro = Plan.objects.get(key="club_pro")

    def inline_prefix(self, data, plan, feature_key):
        row = PlanFeature.objects.get(plan=plan, feature__key=feature_key)
        key = next(
            k for k, v in data.items() if k.endswith("-id") and v == str(row.pk)
        )
        return key[: -len("-id")]

    def test_the_page_shows_every_feature_and_price(self):
        response = self.client.get(self.url("plan", "change", self.pro.pk))
        self.assertContains(response, "Squads")
        self.assertContains(response, "Limit (squads)")
        # Nothing is "Soon" any more: monthly credits launched with boosts
        # (billing 0010), enquiry tools in Phase 3B.
        self.assertContains(response, "Boost credits every month")
        self.assertNotContains(response, "Boost credits every month (soon)")
        self.assertContains(response, "Enquiry export + reminders")
        self.assertNotContains(response, "Enquiry export + reminders (soon)")
        self.assertContains(response, "₹999.00")

    def test_editing_a_value_is_live_at_once(self):
        self.switch(plans_live=True)
        url = self.url("plan", "change", self.free.pk)
        data = self.form(url)
        prefix = self.inline_prefix(data, self.free, "org.squads")
        data[f"{prefix}-limit"] = "4"
        self.assert_saved(self.save(url, data))
        self.assertEqual(
            entitlements.limit_of(account_of(self.org), K.ORG_SQUADS), 4
        )
        # The other rows kept their values, the ones with "no limit" included.
        self.assertEqual(
            PlanFeature.objects.get(
                plan=self.free, feature__key="org.members"
            ).limit, 3,
        )

    def test_an_empty_limit_means_no_limit(self):
        self.switch(plans_live=True)
        url = self.url("plan", "change", self.free.pk)
        data = self.form(url)
        data[f"{self.inline_prefix(data, self.free, 'org.squads')}-limit"] = ""
        self.assert_saved(self.save(url, data))
        self.assertIsNone(
            entitlements.limit_of(account_of(self.org), K.ORG_SQUADS)
        )

    def test_a_second_default_is_a_form_error_and_not_a_500(self):
        url = self.url("plan", "change", self.pro.pk)
        data = self.form(url)
        data["is_default"] = "on"
        response = self.save(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already the default")
        self.pro.refresh_from_db()
        self.assertFalse(self.pro.is_default)

    def test_a_new_plan_gets_a_row_per_feature(self):
        url = self.url("plan", "add")
        data = self.form(url)
        data.update({
            "key": "club_max", "audience": "organization", "name": "Club Max",
            "tier": "pro", "sort_order": "50",
        })
        self.assert_saved(self.save(url, data))
        plan = Plan.objects.get(key="club_max")
        self.assertEqual(
            plan.plan_features.count(),
            Feature.objects.filter(audience="organization").count(),
        )

    def test_changing_a_price(self):
        url = self.url("plan", "change", self.pro.pk)
        data = self.form(url)
        price = self.pro.prices.get(interval="month")
        key = next(
            k for k, v in data.items()
            if k.startswith("prices-") and k.endswith("-id") and v == str(price.pk)
        )
        data[f"{key[:-3]}-amount"] = "149900"
        self.assert_saved(self.save(url, data))
        price.refresh_from_db()
        self.assertEqual(price.amount, 149900)

    def test_two_active_prices_alike_are_a_form_error(self):
        url = self.url("plan", "change", self.free.pk)
        data = self.form(url)
        data["prices-TOTAL_FORMS"] = "2"
        for index in (0, 1):
            data.update({
                f"prices-{index}-plan": str(self.free.pk),
                f"prices-{index}-currency": "INR",
                f"prices-{index}-interval": "month",
                f"prices-{index}-amount": "100",
                f"prices-{index}-is_active": "on",
            })
        response = self.save(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "one active price per currency")
        self.assertFalse(self.free.prices.exists())


class GrantAdminTests(AdminTestBase):

    def add(self, **fields):
        now = timezone.now()
        return self.save(self.url("plangrant", "add"), {
            "plan": str(Plan.objects.get(key="club_pro").pk),
            "starts_at_0": now.date().isoformat(),
            "starts_at_1": "00:00:00",
            "reason": "Pilot club",
            **fields,
        })

    def test_giving_a_plan(self):
        self.switch(plans_live=True)
        self.assert_saved(self.add(organization=str(self.org.pk)))
        grant = PlanGrant.objects.get()
        self.assertEqual(grant.created_by, self.admin_user)
        self.assertEqual(grant.organization, self.org)
        self.org.refresh_from_db()
        self.assertTrue(self.org.is_pro)

    def test_the_rules_are_form_errors(self):
        for fields in (
            {},                                                     # nobody
            {"organization": str(self.org.pk), "user": str(self.player.pk)},
            {"user": str(self.player.pk)},                          # a club plan
        ):
            response = self.add(**fields)
            self.assertEqual(response.status_code, 200, fields)
        self.assertFalse(PlanGrant.objects.exists())

    def test_whose_it_is_cannot_change(self):
        grant = self.grant(self.org, "club_pro")
        response = self.client.get(self.url("plangrant", "change", grant.pk))
        fields = response.context["adminform"].form.fields
        self.assertNotIn("organization", fields)
        self.assertNotIn("user", fields)

    def test_active_now_and_end_now(self):
        self.switch(plans_live=True)
        live = self.grant(self.org, "club_pro")
        over = self.grant(
            self.player, "player_pro",
            starts_at=timezone.now() - timedelta(days=5),
            ends_at=timezone.now() - timedelta(days=1),
        )
        later = self.grant(
            self.player, "player_pro", starts_at=timezone.now() + timedelta(days=5)
        )
        url = self.url("plangrant", "changelist")

        def listed(value):
            result = self.client.get(url, {"active": value}).context["cl"].result_list
            return {row.pk for row in result}

        self.assertEqual(listed("yes"), {live.pk})
        self.assertEqual(listed("no"), {over.pk, later.pk})

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {
                "action": "end_now",
                "_selected_action": [str(live.pk), str(over.pk), str(later.pk)],
            })
        live.refresh_from_db(), over.refresh_from_db(), later.refresh_from_db()
        self.assertIsNotNone(live.revoked_at)
        self.assertIsNone(over.revoked_at)          # already over: left as it was
        self.assertIsNotNone(later.revoked_at)      # never starts now
        self.org.refresh_from_db()
        self.assertFalse(self.org.is_pro)

    def test_an_org_with_a_grant_can_still_be_deleted_here(self):
        self.grant(self.org, "club_pro")
        response = self.client.get(
            reverse("admin:organization_organization_delete", args=[self.org.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("plan grant", str(response.context["perms_lacking"]))


class OverrideAdminTests(AdminTestBase):

    def add(self, key, **fields):
        return self.save(self.url("featureoverride", "add"), {
            "organization": str(self.org.pk),
            "feature": str(Feature.objects.get(key=str(key)).pk),
            "enabled": "unknown",
            **fields,
        })

    def test_giving_an_exception_and_ending_it(self):
        self.switch(plans_live=True)
        self.assert_saved(self.add(K.ORG_SQUADS, limit="9"))
        row = FeatureOverride.objects.get()
        self.assertEqual((row.limit, row.created_by), (9, self.admin_user))
        account = account_of(self.org)
        self.assertEqual(entitlements.limit_of(account, K.ORG_SQUADS), 9)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url("featureoverride", "changelist"), {
                "action": "end_now", "_selected_action": [str(row.pk)],
            })
        self.assertEqual(entitlements.limit_of(account, K.ORG_SQUADS), 2)

    def test_the_rules_are_form_errors(self):
        self.assert_saved(self.add(K.ORG_SQUADS, limit="9"))
        for key, fields in (
            (K.ORG_SQUADS, {"limit": "3"}),                 # a second active one
            (K.ORG_MEMBERS, {}),                            # says nothing
            (K.ORG_MEMBERS, {"limit": "3", "no_limit": "on"}),
            (K.ORG_APPLICANT_EXPORT, {"limit": "3"}),       # a switch
            (K.PERSON_HIGHLIGHTS, {"limit": "3"}),          # a person's feature
        ):
            response = self.add(key, **fields)
            self.assertEqual(response.status_code, 200, (key, fields))
        self.assertEqual(FeatureOverride.objects.count(), 1)

    def test_the_list_reads(self):
        self.assert_saved(self.add(K.ORG_MEMBERS, no_limit="on"))
        self.assert_saved(self.add(K.ORG_APPLICANT_EXPORT, enabled="false"))
        response = self.client.get(self.url("featureoverride", "changelist"))
        self.assertContains(response, "No limit")
        self.assertContains(response, "Admin FC")
