"""What an account gets, one test per step of the resolution order."""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone
from redis.exceptions import RedisError

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey as K
from apps.billing.entitlements import account_for_actor, account_for_org, account_for_user
from apps.billing.errors import PlanFeatureRequired, PlanLimitReached
from apps.billing.models import (
    BillingSettings,
    Feature,
    FeatureOverride,
    Plan,
    PlanFeature,
    PlanGrant,
    PlanPrice,
)
from apps.billing.services.grant_service import (
    end_grant,
    end_override,
    grant_plan,
    set_override,
)
from apps.billing.tests.base import BillingTestBase
from apps.orgpages.tests.base import org_actor
from core.actor import Actor
from utils.cache_keys import CacheKeys


class EntitlementsTestBase(BillingTestBase):

    def setUp(self):
        super().setUp()
        self.club = account_for_org(self.org)
        self.person = account_for_user(self.p1)


class AccountTests(EntitlementsTestBase):

    def test_an_org_actor_is_the_org_and_a_user_actor_the_person(self):
        org = account_for_actor(org_actor(self.coach_member))
        self.assertEqual((org.kind, org.id), ("organization", self.org.id))
        person = account_for_actor(Actor(actor_type="user", user=self.p1))
        self.assertEqual((person.kind, person.id), ("person", self.p1.id))


class ResolutionTests(EntitlementsTestBase):

    def test_plans_off_is_todays_behaviour_for_everyone(self):
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
        self.assertIsNone(entitlements.limit_of(self.club, K.ORG_ACTIVE_TRIALS))
        self.assertIsNone(entitlements.limit_of(self.club, K.ORG_BRANCHES))
        self.assertTrue(entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT))
        self.assertTrue(entitlements.is_enabled(self.club, K.ORG_BULK_MESSAGES))
        self.assertFalse(entitlements.is_enabled(self.club, K.ORG_PRO_BADGE))
        self.assertEqual(entitlements.limit_of(self.person, K.PERSON_HIGHLIGHTS), 10)

        # A grant changes nothing while plans are off.
        self.grant(self.org, "club_pro")
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
        self.assertIsNone(entitlements.limit_of(self.club, K.ORG_BRANCHES))

    def test_every_default_is_what_each_service_already_does(self):
        """Deploying this phase changes nothing for anyone."""
        from apps.organization.services.organization_member_service import (
            MAX_ACTIVE_MEMBERS,
        )
        from apps.orgpages import constants as C
        from apps.squads.services.squad_service import SquadService

        for key, ceiling in (
            (K.ORG_SQUADS, SquadService.MAX_SQUADS_PER_ORG),
            (K.ORG_MEMBERS, MAX_ACTIVE_MEMBERS),
            (K.ORG_PROGRAMS, C.MAX_PROGRAMS),
            (K.ORG_FACILITY_PHOTOS, C.MAX_PHOTOS_PER_LOCATION),
            (K.ORG_FEATURED_PLAYERS, C.MAX_FEATURED_PLAYERS),
            (K.ORG_ACTIVE_TRIALS, None),
            (K.ORG_BRANCHES, None),
        ):
            self.assertEqual(
                entitlements.effective_limit(self.club, key, ceiling=ceiling),
                ceiling, key,
            )

    def test_live_gives_the_default_plan(self):
        self.go_live()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_ACTIVE_TRIALS), 2)
        self.assertFalse(entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT))
        self.assertEqual(entitlements.limit_of(self.person, K.PERSON_HIGHLIGHTS), 10)

    def test_a_feature_not_enforced_is_the_default(self):
        self.go_live()
        self.set_feature(K.ORG_SQUADS, enforced=False)
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)

    def test_an_unavailable_switch_is_off_for_everyone(self):
        self.go_live()
        # Every catalog switch has launched; put one back to "Soon".
        self.set_feature(K.PERSON_CV_DESIGNS, is_available=False)
        self.grant(self.p1, "player_pro")
        self.assertFalse(entitlements.is_enabled(self.person, K.PERSON_CV_DESIGNS))
        # Even for an override.
        self.override(self.p1, K.PERSON_CV_DESIGNS, enabled=True)
        self.assertFalse(entitlements.is_enabled(self.person, K.PERSON_CV_DESIGNS))

        self.set_feature(K.PERSON_CV_DESIGNS, is_available=True)
        self.assertTrue(entitlements.is_enabled(self.person, K.PERSON_CV_DESIGNS))

    def test_availability_does_not_touch_a_limit(self):
        self.go_live()
        self.set_feature(K.ORG_SQUADS, is_available=False)
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)

    def test_an_override_beats_the_plan(self):
        self.go_live()
        self.override(self.org, K.ORG_SQUADS, limit=9)
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 9)
        # And a grant, both ways.
        self.grant(self.org, "club_pro")
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 9)

        self.override(self.org, K.ORG_MEMBERS, no_limit=True)
        self.assertIsNone(entitlements.limit_of(self.club, K.ORG_MEMBERS))
        self.override(self.org, K.ORG_APPLICANT_EXPORT, enabled=False)
        self.assertFalse(entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT))

    def test_an_override_that_ended_is_ignored(self):
        self.go_live()
        row = self.override(self.org, K.ORG_SQUADS, limit=9)
        with self.captureOnCommitCallbacks(execute=True):
            end_override(row)
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)

    def test_a_grant_beats_the_default_plan(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
        self.assertIsNone(entitlements.limit_of(self.club, K.ORG_ACTIVE_TRIALS))
        self.assertTrue(entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT))
        plan = entitlements.current_plan(self.club)
        self.assertEqual(
            (plan.key, plan.tier, plan.is_default, plan.source),
            ("club_pro", "pro", False, "grant"),
        )
        # Nobody else got it.
        self.assertEqual(
            entitlements.current_plan(account_for_user(self.p1)).key, "player_free"
        )

    def test_the_latest_starting_grant_wins(self):
        self.go_live()
        Plan.objects.create(
            key="club_mid", audience="organization", name="Club Mid", tier="pro"
        )
        now = timezone.now()
        self.grant(self.org, "club_mid", starts_at=now - timedelta(days=1))
        self.grant(self.org, "club_pro", starts_at=now - timedelta(days=5))
        self.assertEqual(entitlements.current_plan(self.club).key, "club_mid")

    def test_expired_revoked_and_future_grants_are_ignored(self):
        self.go_live()
        now = timezone.now()
        self.grant(
            self.org, "club_pro",
            starts_at=now - timedelta(days=9), ends_at=now - timedelta(days=1),
        )
        self.grant(self.org, "club_pro", starts_at=now + timedelta(days=1))
        revoked = self.grant(self.org, "club_pro")
        with self.captureOnCommitCallbacks(execute=True):
            end_grant(revoked)

        self.assertEqual(entitlements.current_plan(self.club).source, "default")
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)

    def test_a_grant_that_runs_out_inside_the_cache_is_over_at_once(self):
        self.go_live()
        self.grant(
            self.org, "club_pro", ends_at=timezone.now() + timedelta(hours=1)
        )
        self.assertEqual(entitlements.current_plan(self.club).key, "club_pro")

        later = timezone.now() + timedelta(hours=2)
        with patch("apps.billing.entitlements.timezone.now", return_value=later):
            # Straight from the cached rows: no bust, no query.
            with self.assertNumQueries(0):
                self.assertEqual(
                    entitlements.current_plan(self.club).key, "club_free"
                )

    def test_a_missing_plan_feature_is_not_included(self):
        self.go_live()
        PlanFeature.objects.filter(
            plan__key="club_free",
            feature__key__in=["org.squads", "org.applicant_export"],
        ).delete()
        cache.clear()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 0)
        self.assertFalse(entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT))

    def test_a_missing_feature_row_is_the_default_and_logged_once(self):
        self.go_live()
        PlanFeature.objects.filter(feature__key="org.squads").delete()
        Feature.objects.filter(key="org.squads").delete()
        cache.clear()

        with self.assertLogs(
            "apps.billing.selectors.catalog_selectors", level="ERROR"
        ) as logs:
            self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
            self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
            self.assertIsNone(
                entitlements.check_limit(self.club, K.ORG_SQUADS, 10, ceiling=50)
            )
        self.assertEqual(len(logs.records), 1)
        self.assertIn("org.squads", logs.output[0])

        keys = [row["key"] for row in entitlements.summary(self.club)["features"]]
        self.assertIn("org.squads", keys)

    def test_a_missing_default_plan_is_the_feature_default(self):
        self.go_live()
        Plan.objects.filter(key="club_free").update(is_default=False)
        cache.clear()
        with self.assertLogs(
            "apps.billing.selectors.catalog_selectors", level="ERROR"
        ) as logs:
            self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)
            self.assertTrue(
                entitlements.is_enabled(self.club, K.ORG_APPLICANT_EXPORT)
            )
            plan = entitlements.current_plan(self.club)
        self.assertEqual((plan.key, plan.name), ("club_free", "Free"))
        self.assertEqual(len(logs.records), 1)

    def test_no_settings_row_means_everything_is_off(self):
        BillingSettings.objects.all().delete()
        cache.clear()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 50)

    def test_asking_a_person_about_an_org_feature_blocks_nobody(self):
        self.go_live()
        with self.assertLogs("apps.billing.selectors.catalog_selectors", level="ERROR"):
            self.assertTrue(
                entitlements.is_enabled(self.person, K.ORG_APPLICANT_EXPORT)
            )


class CacheTests(EntitlementsTestBase):

    def test_a_dead_cache_reads_postgres(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        with patch(
            "apps.billing.selectors.catalog_selectors.cache"
        ) as broken:
            broken.get.side_effect = RedisError("down")
            broken.set.side_effect = RedisError("down")
            broken.delete_many.side_effect = RedisError("down")
            with self.assertLogs(
                "apps.billing.selectors.catalog_selectors", level="ERROR"
            ):
                self.assertEqual(entitlements.limit_of(self.club, K.ORG_BRANCHES), 10)
                self.assertEqual(
                    entitlements.limit_of(self.person, K.PERSON_HIGHLIGHTS), 10
                )

    def test_an_entry_of_another_shape_is_a_miss(self):
        self.go_live()
        cache.set(CacheKeys.billing_catalog(), {"from": "another deploy"}, 60)
        with self.assertLogs("apps.billing.selectors.catalog_selectors", level="ERROR"):
            self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)

    def test_a_warm_cache_costs_no_queries(self):
        self.go_live()
        entitlements.limit_of(self.club, K.ORG_SQUADS)
        with self.assertNumQueries(0):
            entitlements.limit_of(self.club, K.ORG_SQUADS)
            entitlements.is_enabled(self.club, K.ORG_BULK_MESSAGES)
            entitlements.upgrade_for(self.club, K.ORG_BRANCHES)

    def test_an_edit_clears_the_catalog_after_commit(self):
        self.go_live()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)

        row = PlanFeature.objects.get(
            plan__key="club_free", feature__key="org.squads"
        )
        row.limit = 4
        with self.captureOnCommitCallbacks() as callbacks:
            row.save()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 2)
        for callback in callbacks:
            callback()
        self.assertEqual(entitlements.limit_of(self.club, K.ORG_SQUADS), 4)

    def test_every_catalog_model_clears_both_catalog_keys(self):
        rows = (
            Feature.objects.get(key="org.squads"),
            Plan.objects.get(key="club_free"),
            PlanFeature.objects.first(),
            PlanPrice.objects.first(),
            BillingSettings.get_solo(),
        )
        for row in rows:
            cache.set(CacheKeys.billing_catalog(), "x", 60)
            cache.set(CacheKeys.billing_public_plans(), "x", 60)
            with self.captureOnCommitCallbacks(execute=True):
                row.save()
            label = type(row).__name__
            self.assertNotEqual(cache.get(CacheKeys.billing_catalog()), "x", label)
            self.assertIsNone(cache.get(CacheKeys.billing_public_plans()), label)

    def test_a_grant_clears_only_its_own_account(self):
        self.go_live()
        mine = CacheKeys.billing_account("organization", self.org.id)
        other = CacheKeys.billing_account("person", self.p1.id)
        cache.set(mine, {"grants": [], "overrides": []}, 60)
        cache.set(other, "untouched", 60)

        grant = self.grant(self.org, "club_pro")
        self.assertEqual(cache.get(other), "untouched")
        self.assertEqual(entitlements.current_plan(self.club).key, "club_pro")

        with self.captureOnCommitCallbacks(execute=True):
            grant.delete()
        self.assertEqual(entitlements.current_plan(self.club).key, "club_free")


class CheckLimitTests(EntitlementsTestBase):

    def test_room_is_none(self):
        self.go_live()
        self.assertIsNone(
            entitlements.check_limit(self.club, K.ORG_SQUADS, 1, ceiling=50)
        )
        self.assertIsNone(
            entitlements.check_limit(self.club, K.ORG_ACTIVE_TRIALS, 1)
        )

    def test_the_plan_binding_raises(self):
        self.go_live()
        with self.assertRaises(PlanLimitReached) as caught:
            entitlements.check_limit(self.club, K.ORG_SQUADS, 2, ceiling=50)
        self.assertEqual(caught.exception.limit, 2)
        self.assertEqual(caught.exception.used, 2)
        self.assertEqual(str(caught.exception.detail), "Your plan includes 2 squads.")

    def test_over_the_limit_is_refused_the_same(self):
        self.go_live()
        with self.assertRaises(PlanLimitReached) as caught:
            entitlements.check_limit(self.club, K.ORG_SQUADS, 9, ceiling=50)
        self.assertEqual(caught.exception.used, 9)

    def test_the_ceiling_binding_and_a_tie_are_the_callers_own(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.assertEqual(
            entitlements.check_limit(self.club, K.ORG_SQUADS, 50, ceiling=50),
            entitlements.CEILING,
        )
        self.override(self.org, K.ORG_SQUADS, no_limit=True)
        self.assertEqual(
            entitlements.check_limit(self.club, K.ORG_SQUADS, 50, ceiling=50),
            entitlements.CEILING,
        )
        self.assertIsNone(
            entitlements.check_limit(self.club, K.ORG_SQUADS, 49, ceiling=50)
        )

    def test_a_plan_above_the_ceiling_never_goes_past_it(self):
        self.go_live()
        self.set_value("club_free", K.ORG_SQUADS, limit=500)
        self.assertEqual(
            entitlements.effective_limit(self.club, K.ORG_SQUADS, ceiling=50), 50
        )
        self.assertEqual(
            entitlements.check_limit(self.club, K.ORG_SQUADS, 50, ceiling=50),
            entitlements.CEILING,
        )

    def test_todays_cap_is_never_a_plan_refusal(self):
        """Plans off: 10 clips is the app's own number, whatever the ceiling is."""
        self.assertEqual(
            entitlements.check_limit(self.person, K.PERSON_HIGHLIGHTS, 10, ceiling=30),
            entitlements.CEILING,
        )
        self.assertIsNone(
            entitlements.check_limit(self.person, K.PERSON_HIGHLIGHTS, 9, ceiling=30)
        )

    def test_no_limit_and_no_ceiling_is_always_room(self):
        self.assertIsNone(
            entitlements.check_limit(self.club, K.ORG_ACTIVE_TRIALS, 10_000)
        )

    def test_require(self):
        self.assertIsNone(entitlements.require(self.club, K.ORG_APPLICANT_EXPORT))
        self.go_live()
        with self.assertRaises(PlanFeatureRequired) as caught:
            entitlements.require(self.club, K.ORG_APPLICANT_EXPORT)
        self.assertEqual(
            str(caught.exception.detail),
            "Downloading the applicant list isn't included in your plan.",
        )
        self.grant(self.org, "club_pro")
        self.assertIsNone(entitlements.require(self.club, K.ORG_APPLICANT_EXPORT))


class UpgradeTests(EntitlementsTestBase):

    def test_the_plan_with_more_and_its_price(self):
        self.go_live()
        self.assertEqual(
            entitlements.upgrade_for(self.club, K.ORG_BRANCHES),
            {
                "plan_key": "club_pro",
                "plan_name": "Club Pro",
                "value": 10,
                "value_label": "10",
                "price_from": {
                    "amount": 99900, "currency": "INR", "interval": "month",
                },
            },
        )

    def test_the_labels(self):
        self.go_live()
        trials = entitlements.upgrade_for(self.club, K.ORG_ACTIVE_TRIALS)
        self.assertEqual((trials["value"], trials["value_label"]), (None, "No limit"))
        export = entitlements.upgrade_for(self.club, K.ORG_APPLICANT_EXPORT)
        self.assertEqual((export["value"], export["value_label"]), (True, "Included"))

    def test_nothing_better_is_none(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        self.assertIsNone(entitlements.upgrade_for(self.club, K.ORG_BRANCHES))
        self.assertIsNone(entitlements.upgrade_for(self.club, K.ORG_ACTIVE_TRIALS))

    def test_the_cheapest_by_its_monthly_price(self):
        self.go_live()
        for key, amount in (("club_lite", 49900), ("club_max", 299900)):
            plan = Plan.objects.create(
                key=key, audience="organization", name=key, tier="pro"
            )
            PlanFeature.objects.create(
                plan=plan, feature=Feature.objects.get(key="org.branches"), limit=3
            )
            PlanPrice.objects.create(plan=plan, interval="month", amount=amount)
        cache.clear()
        self.assertEqual(
            entitlements.upgrade_for(self.club, K.ORG_BRANCHES)["plan_key"], "club_lite"
        )
        # One that isn't public is never offered.
        Plan.objects.filter(key="club_lite").update(is_public=False)
        cache.clear()
        self.assertEqual(
            entitlements.upgrade_for(self.club, K.ORG_BRANCHES)["plan_key"], "club_pro"
        )

    def test_a_plan_without_a_monthly_price_has_no_price_from(self):
        self.go_live()
        PlanPrice.objects.filter(plan__key="club_pro", interval="month").update(
            is_active=False
        )
        cache.clear()
        self.assertIsNone(
            entitlements.upgrade_for(self.club, K.ORG_BRANCHES)["price_from"]
        )

    def test_no_upgrade_for_something_a_plan_does_not_decide(self):
        # Plans off: buying one would change nothing.
        self.assertIsNone(
            entitlements.upgrade_for(self.person, K.PERSON_HIGHLIGHTS)
        )
        self.go_live()
        # Not built yet ("Soon").
        self.set_feature(K.PERSON_CV_DESIGNS, is_available=False)
        self.assertIsNone(entitlements.upgrade_for(self.person, K.PERSON_CV_DESIGNS))
        # The account's own exception.
        self.override(self.org, K.ORG_SQUADS, limit=3)
        self.assertIsNone(entitlements.upgrade_for(self.club, K.ORG_SQUADS))
        # Not enforced.
        self.set_feature(K.ORG_BRANCHES, enforced=False)
        self.assertIsNone(entitlements.upgrade_for(self.club, K.ORG_BRANCHES))


class MessageTests(EntitlementsTestBase):

    def _message(self, key, limit, plan="Free"):
        return entitlements.render_message(Feature.objects.get(key=str(key)), limit, plan)

    def test_one_is_singular(self):
        self.assertEqual(
            self._message(K.ORG_BRANCHES, 1), "Your plan includes 1 branch."
        )
        self.assertEqual(
            self._message(K.ORG_BRANCHES, 2), "Your plan includes 2 branches."
        )
        self.assertEqual(
            self._message(K.ORG_ANALYTICS_DAYS, 1), "Your plan shows the last 1 day."
        )

    def test_the_placeholders(self):
        feature = Feature(
            kind="limit", name="Squads", unit="squads", unit_singular="squad",
            limit_message="{plan} has {limit}: {count}. {odd}",
        )
        self.assertEqual(
            entitlements.render_message(feature, 2, "Free"),
            "Free has 2: 2 squads. {odd}",
        )

    def test_no_limit_and_no_message_still_read(self):
        self.assertIn("unlimited trials", self._message(K.ORG_ACTIVE_TRIALS, None))
        self.assertEqual(
            self._message(K.PERSON_CV_DESIGNS, None),
            "CV designs isn't included in your plan.",
        )
        self.assertEqual(
            self._message(K.ORG_MONTHLY_CREDITS, 0), "Your plan includes 0 credits."
        )


class GrantRuleTests(EntitlementsTestBase):

    def test_a_plan_of_the_other_audience_is_refused(self):
        with self.assertRaises(ValidationError):
            grant_plan(self.club, "player_pro")
        with self.assertRaises(ValidationError):
            grant_plan(self.person, "club_pro")

    def test_exactly_one_account(self):
        plan = Plan.objects.get(key="club_pro")
        with self.assertRaises(ValidationError):
            PlanGrant.objects.create(plan=plan)
        with self.assertRaises(ValidationError):
            PlanGrant.objects.create(plan=plan, user=self.p1, organization=self.org)

    def test_a_grant_ends_after_it_starts(self):
        now = timezone.now()
        with self.assertRaises(ValidationError):
            grant_plan(self.club, "club_pro", starts_at=now, ends_at=now)

    def test_ending_a_grant_twice_keeps_the_first_time(self):
        grant = self.grant(self.org, "club_pro")
        first = end_grant(grant).revoked_at
        self.assertEqual(end_grant(grant).revoked_at, first)

    def test_an_override_matches_its_feature(self):
        for kwargs in (
            {"enabled": True},                  # a limit is not a switch
            {"limit": 3, "no_limit": True},     # one or the other
            {},                                 # nothing at all
        ):
            with self.assertRaises(ValidationError):
                set_override(self.club, K.ORG_SQUADS, **kwargs)
        for kwargs in ({"limit": 3}, {"no_limit": True}, {}):
            with self.assertRaises(ValidationError):
                set_override(self.club, K.ORG_APPLICANT_EXPORT, **kwargs)
        with self.assertRaises(ValidationError):
            set_override(self.club, K.PERSON_HIGHLIGHTS, limit=3)

    def test_one_active_override_per_account_and_feature(self):
        first = self.override(self.org, K.ORG_SQUADS, limit=3)
        with self.assertRaises(ValidationError):
            set_override(self.club, K.ORG_SQUADS, limit=4)
        end_override(first)
        set_override(self.club, K.ORG_SQUADS, limit=4)
        self.assertEqual(FeatureOverride.objects.count(), 2)
