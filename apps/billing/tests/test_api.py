"""The two endpoints, the exception handler, and billing.manage."""

from django.core.cache import cache
from django.test import RequestFactory
from rest_framework.exceptions import NotFound, PermissionDenied

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey as K
from apps.billing.errors import PlanError, PlanLimitReached
from apps.billing.models import BillingSettings, Feature, Plan, PlanFeature
from apps.billing.tests.base import BillingTestBase
from apps.highlights.models import Highlight
from apps.organization.permissions import (
    DENIED_MESSAGES,
    ROLE_PERMISSIONS,
    OrgPermission,
    has_org_permission,
    require_org_permission,
)
from apps.orgpages.tests.base import make_user, org_actor
from core.exception_handler import exception_handler
from utils.cache_keys import CacheKeys

PUBLIC = "/public/billing/plans"
ENTITLEMENTS = "/billing/entitlements"


class EntitlementsEndpointTests(BillingTestBase):

    def as_person(self, user):
        self.client.force_authenticate(user=user)
        response = self.client.get(ENTITLEMENTS)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def as_org(self, user):
        response = self.client.get(ENTITLEMENTS, **self._org_headers(user))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def feature(self, data, key):
        return next(row for row in data["features"] if row["key"] == str(key))

    def test_a_person(self):
        Highlight.objects.create(
            user=self.p1, file_url="https://media.example.com/x.mp4", public_id="x"
        )
        # A switch that is still "Soon" (every catalog switch has launched,
        # so one is put back for this read).
        self.set_feature(K.PERSON_CV_DESIGNS, is_available=False)
        data = self.as_person(self.p1)

        self.assertEqual(
            set(data),
            {
                "account", "plans_live", "pricing_visible", "subscriptions_open",
                "plan", "is_pro", "features",
            },
        )
        self.assertEqual(
            data["account"], {"type": "person", "id": str(self.p1.id)}
        )
        self.assertEqual(
            data["plan"],
            {
                "key": "player_free", "name": "Free", "tier": "free",
                "is_default": True, "source": "default",
            },
        )
        self.assertFalse(data["plans_live"])
        self.assertFalse(data["is_pro"])
        self.assertTrue(
            all(row["key"].startswith("person.") for row in data["features"])
        )
        self.assertEqual(
            self.feature(data, K.PERSON_HIGHLIGHTS),
            {
                "key": "person.highlights",
                "name": "Highlight videos",
                "kind": "limit",
                "unit": "highlights",
                "available": True,
                "enforced": True,
                "enabled": True,
                "limit": 10,
                "used": 1,
                "message": (
                    "Your plan includes 10 highlights. Delete one to add another."
                ),
                "upgrade": None,
            },
        )
        designs = self.feature(data, K.PERSON_CV_DESIGNS)
        self.assertEqual(
            (designs["available"], designs["enabled"], designs["limit"], designs["used"]),
            (False, False, None, None),
        )

    def test_an_org_whoever_is_acting(self):
        self.go_live()
        self.make_program()
        data = self.as_org(self.coach)

        self.assertEqual(
            data["account"], {"type": "organization", "id": str(self.org.id)}
        )
        self.assertEqual(data["plan"]["key"], "club_free")
        programs = self.feature(data, K.ORG_PROGRAMS)
        self.assertEqual((programs["limit"], programs["used"]), (5, 1))
        self.assertEqual(programs["upgrade"]["plan_key"], "club_pro")
        self.assertEqual(self.feature(data, K.ORG_MEMBERS)["used"], 3)
        self.assertEqual(self.feature(data, K.ORG_BRANCHES)["used"], 1)
        # No single number: counted per branch, in days, or not at all.
        for key in (K.ORG_FACILITY_PHOTOS, K.ORG_ANALYTICS_DAYS, K.ORG_BULK_MESSAGES):
            self.assertIsNone(self.feature(data, key)["used"], key)
        trials = self.feature(data, K.ORG_ACTIVE_TRIALS)
        self.assertEqual((trials["limit"], trials["used"]), (2, 0))
        self.assertEqual(trials["upgrade"]["value_label"], "No limit")

    def test_the_acting_header_decides_and_not_the_person(self):
        self.go_live()
        self.grant(self.owner, "player_pro")
        self.assertEqual(self.as_person(self.owner)["plan"]["key"], "player_pro")
        self.assertEqual(self.as_org(self.owner)["plan"]["key"], "club_free")

    def test_is_pro_is_the_badge_rule(self):
        self.grant(self.org, "club_pro")
        self.assertFalse(self.as_org(self.owner)["is_pro"])
        self.go_live()
        self.assertTrue(self.as_org(self.owner)["is_pro"])

    def test_a_non_member_is_refused_as_everywhere(self):
        response = self.client.get(ENTITLEMENTS, **self._org_headers(self.p1))
        self.assertEqual(response.status_code, 403)

    def test_signed_out_is_refused(self):
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.get(ENTITLEMENTS).status_code, (401, 403))

    def test_the_catalog_is_read_once(self):
        self.as_person(self.p1)
        with self.assertNumQueries(2):
            # Warm: only the usage counts are queries — a player's highlights
            # and their training routines (person.training_routines). The role
            # comes from the loaded user, and a player has no watchlist meter.
            entitlements.summary(entitlements.account_for_user(self.p1))


class PublicPlansTests(BillingTestBase):

    def get(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(PUBLIC)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_nothing_is_shown_while_pricing_is_hidden(self):
        self.assertEqual(self.get(), {
            "pricing_visible": False,
            "subscriptions_open": False,
            "plans": {"person": [], "organization": []},
        })

    def test_the_plans(self):
        self.switch(pricing_visible=True)
        # A switch that is still "Soon" (every catalog switch has launched,
        # so one is put back for this read).
        self.set_feature(K.ORG_ENQUIRY_TOOLS, is_available=False)
        data = self.get()

        self.assertEqual(
            [plan["key"] for plan in data["plans"]["person"]],
            ["player_free", "player_pro"],
        )
        free, pro = data["plans"]["organization"]
        self.assertEqual((free["key"], pro["key"]), ("club_free", "club_pro"))
        self.assertEqual(
            pro["prices"],
            [
                {"currency": "INR", "interval": "month", "amount": 99900},
                {"currency": "INR", "interval": "year", "amount": 799900},
            ],
        )
        self.assertEqual(free["prices"], [])
        self.assertEqual(
            [row["key"] for row in pro["features"]],
            list(
                Feature.objects.filter(audience="organization")
                .order_by("sort_order").values_list("key", flat=True)
            ),
        )

        def row(plan, key):
            return next(r for r in plan["features"] if r["key"] == str(key))

        self.assertEqual(row(free, K.ORG_SQUADS), {
            "key": "org.squads", "name": "Squads", "kind": "limit", "unit": "squads",
            "available": True, "enabled": True, "limit": 2, "display": "",
        })
        self.assertIsNone(row(pro, K.ORG_ACTIVE_TRIALS)["limit"])
        self.assertTrue(row(pro, K.ORG_ACTIVE_TRIALS)["enabled"])
        # Coming: Pro's own value is shown, marked as not here yet.
        self.assertEqual(
            (row(pro, K.ORG_ENQUIRY_TOOLS)["enabled"],
             row(pro, K.ORG_ENQUIRY_TOOLS)["available"]),
            (True, False),
        )
        self.assertFalse(row(free, K.ORG_MONTHLY_CREDITS)["enabled"])

    def test_the_display_text(self):
        self.switch(pricing_visible=True)
        free, pro = self.get()["plans"]["person"]
        for plan, text in ((free, "Count only"), (pro, "Full list")):
            row = next(
                r for r in plan["features"] if r["key"] == "person.profile_viewers"
            )
            self.assertEqual(row["display"], text)

        free, pro = self.get()["plans"]["organization"]
        for plan, limit, text in ((free, 7, "7 days"), (pro, 90, "90 days")):
            row = next(
                r for r in plan["features"] if r["key"] == "org.analytics_days"
            )
            self.assertEqual((row["limit"], row["display"]), (limit, text))

    def test_hidden_plans_and_features_are_left_out(self):
        self.switch(pricing_visible=True)
        Plan.objects.filter(key="club_pro").update(is_public=False)
        self.set_feature(K.ORG_SQUADS, show_on_pricing=False)
        plans = self.get()["plans"]["organization"]
        self.assertEqual([plan["key"] for plan in plans], ["club_free"])
        self.assertNotIn(
            "org.squads", [row["key"] for row in plans[0]["features"]]
        )

    def test_it_is_cached_and_an_admin_save_clears_it(self):
        self.switch(pricing_visible=True)
        self.get()
        with self.assertNumQueries(0):
            self.client.get(PUBLIC)

        solo = BillingSettings.get_solo()
        solo.pricing_visible = False
        with self.captureOnCommitCallbacks(execute=True):
            solo.save()
        self.assertIsNone(cache.get(CacheKeys.billing_public_plans()))
        self.assertEqual(self.get()["plans"]["organization"], [])

    def test_a_price_change_is_live_at_once(self):
        self.switch(pricing_visible=True)
        self.get()
        price = Plan.objects.get(key="club_pro").prices.get(interval="month")
        price.amount = 149900
        with self.captureOnCommitCallbacks(execute=True):
            price.save()
        pro = self.get()["plans"]["organization"][1]
        self.assertEqual(pro["prices"][0]["amount"], 149900)

    def test_a_missing_value_is_not_included(self):
        self.switch(pricing_visible=True)
        PlanFeature.objects.filter(
            plan__key="club_free", feature__key__in=["org.squads", "org.pro_badge"]
        ).delete()
        cache.clear()
        free = self.get()["plans"]["organization"][0]
        by_key = {row["key"]: row for row in free["features"]}
        self.assertEqual(
            (by_key["org.squads"]["limit"], by_key["org.squads"]["enabled"]), (0, False)
        )
        self.assertFalse(by_key["org.pro_badge"]["enabled"])


class ExceptionHandlerTests(BillingTestBase):

    def context(self):
        return {"request": RequestFactory().get("/"), "view": None}

    def test_a_plan_error_is_answered_in_the_envelope(self):
        self.go_live()
        exc = PlanLimitReached(
            entitlements.account_for_org(self.org), K.ORG_SQUADS,
            message="Your plan includes 2 squads.", limit=2, used=2,
        )
        response = exception_handler(exc, self.context())
        self.assert_plan_limit(response, K.ORG_SQUADS, limit=2, used=2)
        self.assertEqual(
            set(response.data["data"]),
            {
                "code", "errors", "feature", "feature_name", "audience", "limit",
                "used", "plan", "upgrade", "pricing_visible", "subscriptions_open",
            },
        )

    def test_everything_else_is_drfs_own(self):
        response = exception_handler(PermissionDenied("No."), self.context())
        self.assertEqual((response.status_code, response.data), (403, {"detail": "No."}))
        response = exception_handler(NotFound(), self.context())
        self.assertEqual(response.status_code, 404)
        self.assertIsNone(exception_handler(ValueError("bug"), self.context()))

    def test_it_is_never_mistaken_for_a_permission_refusal(self):
        self.assertFalse(issubclass(PlanError, PermissionDenied))


class BillingPermissionTests(BillingTestBase):

    def test_only_owners_have_it(self):
        manage = OrgPermission.BILLING_MANAGE.value
        self.assertEqual(manage, "billing.manage")
        self.assertIn(manage, ROLE_PERMISSIONS["owner"])
        self.assertNotIn(manage, ROLE_PERMISSIONS["coach"])
        self.assertNotIn(manage, ROLE_PERMISSIONS["staff"])
        self.assertTrue(has_org_permission(self.owner_member, manage))
        self.assertFalse(has_org_permission(self.staff_member, manage))

    def test_the_refusal_has_its_own_sentence(self):
        self.assertEqual(
            DENIED_MESSAGES["billing.manage"],
            "Only the organization's owners can manage the plan.",
        )
        with self.assertRaises(PermissionDenied) as caught:
            require_org_permission(
                org_actor(self.coach_member), OrgPermission.BILLING_MANAGE
            )
        self.assertEqual(
            str(caught.exception.detail),
            "Only the organization's owners can manage the plan.",
        )

    def test_a_grant_can_give_it_to_one_person(self):
        self.staff_member.permission_overrides = {"grant": ["billing.manage"]}
        self.staff_member.save()
        self.assertTrue(
            has_org_permission(self.staff_member, OrgPermission.BILLING_MANAGE)
        )

    def test_it_is_in_the_owners_my_permissions(self):
        self.client.force_authenticate(user=self.owner)
        rows = self.client.get("/organizations/list").data["data"]
        rows = rows if isinstance(rows, list) else rows["organizations"]
        row = next(r for r in rows if r["username"] == "brightacademy")
        self.assertIn("billing.manage", row["my_permissions"])


class PurgeTests(BillingTestBase):

    def test_a_purged_persons_grants_and_overrides_go(self):
        from apps.accounts.management.commands.purge_deleted_accounts import Command
        from apps.billing.models import FeatureOverride, PlanGrant

        self.go_live()
        gone = make_user("goner")
        self.grant(gone, "player_pro")
        self.override(gone, K.PERSON_HIGHLIGHTS, limit=12)
        self.grant(self.p1, "player_pro")
        gone.refresh_from_db()
        self.assertTrue(gone.is_pro)

        with self.captureOnCommitCallbacks(execute=True):
            Command()._purge(gone)

        self.assertFalse(PlanGrant.objects.filter(user=gone).exists())
        self.assertFalse(FeatureOverride.objects.filter(user=gone).exists())
        self.assertTrue(PlanGrant.objects.filter(user=self.p1).exists())
        gone.refresh_from_db()
        self.assertFalse(gone.is_pro)
