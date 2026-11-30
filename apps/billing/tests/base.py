"""
Shared fixtures for the billing tests.

``PlansMixin`` seeds the catalog (it is already there after a migration; a
TransactionTestCase earlier in a run may have flushed it), and clears the cache
on the way in AND out: the local-memory cache outlives a test's rolled-back
rows, so a test that switched plans on would otherwise switch them on for
whatever runs next.
"""

from django.core.cache import cache

from apps.accounts.models import User
from apps.billing.catalog import seed_catalog
from apps.billing.entitlements import account_for_org, account_for_user
from apps.billing.models import (
    BillingSettings,
    Feature,
    Plan,
    PlanFeature,
    PlanPrice,
)
from apps.billing.selectors.catalog_selectors import forget_logged
from apps.billing.services.grant_service import grant_plan, set_override
from apps.orgpages.tests.base import PageTestBase


def seed(reset=False):
    return seed_catalog(
        Feature, Plan, PlanFeature, PlanPrice, BillingSettings, reset=reset
    )


def account_of(owner):
    if isinstance(owner, User):
        return account_for_user(owner)
    return account_for_org(owner)


class PlansMixin:

    def setUp(self):
        cache.clear()
        forget_logged()
        self.addCleanup(cache.clear)
        self.addCleanup(forget_logged)
        seed()
        super().setUp()

    # ---- the switchboard ----

    def switch(self, **switches):
        BillingSettings.get_solo()
        BillingSettings.objects.update(**switches)
        cache.clear()

    def go_live(self):
        self.switch(plans_live=True, pricing_visible=True)

    def set_value(self, plan_key, feature_key, **values):
        changed = PlanFeature.objects.filter(
            plan__key=plan_key, feature__key=str(feature_key)
        ).update(**values)
        self.assertEqual(changed, 1)
        cache.clear()

    def set_feature(self, feature_key, **values):
        self.assertEqual(
            Feature.objects.filter(key=str(feature_key)).update(**values), 1
        )
        cache.clear()

    # ---- what an account has ----

    def grant(self, owner, plan_key, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return grant_plan(account_of(owner), plan_key, **kwargs)

    def override(self, owner, feature_key, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return set_override(account_of(owner), feature_key, **kwargs)

    # ---- a plan refusal ----

    def assert_plan_limit(self, response, feature, *, limit, used,
                          plan="club_free", upgrade="club_pro", message=None):
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(response.data["success"])
        data = response.data["data"]
        self.assertEqual(data["code"], "plan_limit")
        self.assertEqual(data["feature"], str(feature))
        self.assertEqual(data["limit"], limit)
        self.assertEqual(data["used"], used)
        self.assertEqual(data["plan"]["key"], plan)
        self.assertEqual(
            data["errors"], {"non_field_errors": response.data["message"]}
        )
        if upgrade is None:
            self.assertIsNone(data["upgrade"])
        else:
            self.assertEqual(data["upgrade"]["plan_key"], upgrade)
        if message is not None:
            self.assertEqual(response.data["message"], message)
        return data

    def assert_plan_required(self, response, feature, *, plan="club_free",
                             upgrade="club_pro"):
        self.assertEqual(response.status_code, 403, response.data)
        data = response.data["data"]
        self.assertEqual(data["code"], "plan_required")
        self.assertEqual(data["feature"], str(feature))
        self.assertIsNone(data["limit"])
        self.assertIsNone(data["used"])
        self.assertEqual(data["plan"]["key"], plan)
        self.assertEqual(data["upgrade"]["plan_key"], upgrade)
        self.assertIs(data["upgrade"]["value"], True)
        self.assertEqual(data["upgrade"]["value_label"], "Included")
        return data


class BillingTestBase(PlansMixin, PageTestBase):
    """An academy (owner, coach, staff, one branch) and three adult players."""
