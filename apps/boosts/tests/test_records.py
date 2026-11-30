"""
Boosts as records (Stage 1): prices, the switch and permissions, who may
boost what, the audience and the estimate, start, cancel, stop and end.
"""

import json
from datetime import date, timedelta
from unittest.mock import patch

from django.utils import timezone

from apps.accounts.models import UserProfile
from apps.billing.models import Feature
from apps.boosts import errors
from apps.boosts.catalog import PRICES
from apps.boosts.models import Boost, BoostPrice
from apps.boosts.services import audience, boost_service, eligibility
from apps.boosts.selectors.boost_selectors import boost_payload
from apps.boosts.tests.base import BoostsTestBase
from apps.credits.models import CreditTransaction
from apps.credits.services import credit_service
from apps.moderation.models import Block
from apps.organization.models import Organization, OrganizationProfile
from apps.posts.models import Post
from apps.recruitments.models import Recruitment
from apps.squads.tests.base import child_birthdate, make_user


def body(response):
    return json.loads(json.dumps(response.data, default=str))


class PricesTests(BoostsTestBase):

    def test_the_prices_are_seeded_and_served(self):
        self.assertEqual(BoostPrice.objects.count(), 12)
        for target_type, by_days in PRICES.items():
            for days, credits in by_days.items():
                self.assertEqual(
                    BoostPrice.objects.get(target_type=target_type, days=days).credits,
                    credits,
                )
        data = body(self.api(self.p1, "get", "prices"))["data"]
        self.assertTrue(data["boosts_open"])
        self.assertTrue(data["credits_open"])
        self.assertEqual(data["prices"]["trial"], {"3": 150, "7": 300, "14": 500})
        self.assertEqual(data["prices"]["profile"], {"3": 75, "7": 150, "14": 250})
        self.assertEqual(data["radius_choices"], [25, 50, 100, 250])

    def test_an_edited_price_is_what_a_boost_costs(self):
        BoostPrice.objects.filter(target_type="post", days=7).update(credits=120)
        boost = self.start("post", self.post(self.p2))
        self.assertEqual(boost.credits, 120)
        self.assertEqual(boost.debit.amount, -120)

    def test_an_inactive_price_refuses_those_days(self):
        BoostPrice.objects.filter(target_type="post", days=7).update(is_active=False)
        self.give(self.account(self.p2), 500)
        response = self.api(self.p2, "post", "", {
            "target_type": "post", "target_id": str(self.post(self.p2).pk), "days": 7,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid_days")


class SwitchAndPermissionTests(BoostsTestBase):

    def test_closed_refuses_starting_and_the_estimate_says_so(self):
        self.switch(boosts_open=False)
        post = self.post(self.p2)
        self.give(self.account(self.p2), 500)
        response = self.api(self.p2, "post", "", {
            "target_type": "post", "target_id": str(post.pk), "days": 3,
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["data"]["code"], "boosts_closed")
        estimate = body(self.api(
            self.p2, "get", "estimate", target_type="post", target_id=str(post.pk)
        ))["data"]
        self.assertFalse(estimate["eligible"])
        self.assertEqual(estimate["reason"], errors.BOOSTS_CLOSED_MESSAGE)

    def test_a_member_without_billing_manage_cannot_start_or_stop(self):
        trial = self.trial()
        self.give(self.club_account, 1000)
        response = self.api(self.coach, "post", "", {
            "target_type": "trial", "target_id": str(trial.pk), "days": 3,
        }, org=self.org)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["data"]["code"], "forbidden")
        self.assertEqual(response.data["message"], "Only an owner can boost for the club.")

        boost = self.start("trial", trial)
        response = self.api(self.coach, "post", f"{boost.pk}/cancel", org=self.org)
        self.assertEqual(response.status_code, 403)
        # Any member reads.
        listed = self.api(self.coach, "get", "", org=self.org)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.data["data"]["results"]), 1)


class EligibilityTests(BoostsTestBase):

    def verdict(self, target_type, target, actor=None):
        target = eligibility.load_target(target_type, target.pk)
        if actor is None:
            return eligibility.target_ok(target_type, target)
        return eligibility.check(actor, target_type, target)

    def test_trial_refusals(self):
        cases = [
            (dict(visibility=Recruitment.Visibility.FOLLOWERS_ONLY), eligibility.TRIAL_NOT_PUBLIC),
            (dict(visibility=Recruitment.Visibility.PRIVATE), eligibility.TRIAL_NOT_PUBLIC),
            (dict(status=Recruitment.Status.CLOSED),
             eligibility.TRIAL_REASONS["not_active"]),
            (dict(application_deadline=timezone.now() - timedelta(days=1)),
             eligibility.TRIAL_REASONS["deadline_passed"]),
            (dict(application_deadline=None, day=date(2021, 3, 1)),
             eligibility.TRIAL_REASONS["trial_over"]),
        ]
        for overrides, reason in cases:
            trial = self.trial(**overrides)
            verdict = self.verdict("trial", trial)
            self.assertFalse(verdict.ok, overrides)
            self.assertEqual(verdict.reason, reason, overrides)
        trial = self.trial()
        self.assertTrue(self.verdict("trial", trial).ok)
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=True)
        self.assertEqual(
            self.verdict("trial", trial).reason, eligibility.TRIAL_REASONS["club_suspended"]
        )

    def test_post_refusals(self):
        deleted = self.post(self.p2, is_deleted=True)
        followers = self.post(self.p2, visibility=Post.Visibility.FOLLOWERS)
        self.assertEqual(self.verdict("post", deleted).reason, eligibility.POST_DELETED)
        self.assertEqual(self.verdict("post", followers).reason, eligibility.POST_NOT_PUBLIC)
        mine = self.post(self.p2)
        self.assertTrue(self.verdict("post", mine, self.actor(self.p2)).ok)
        self.assertEqual(
            self.verdict("post", mine, self.actor(self.p1)).reason,
            eligibility.NOT_YOURS["post"],
        )

    def test_page_refusals(self):
        self.assertTrue(self.verdict("page", self.org, self.club_actor()).ok)
        OrganizationProfile.objects.filter(organization=self.org).update(is_public_profile=False)
        self.assertEqual(self.verdict("page", self.org).reason, eligibility.PAGE_PRIVATE)
        OrganizationProfile.objects.filter(organization=self.org).update(is_public_profile=True)
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=True)
        self.assertEqual(self.verdict("page", self.org).reason, eligibility.PAGE_UNAVAILABLE)
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=False, is_active=False)
        self.assertEqual(self.verdict("page", self.org).reason, eligibility.PAGE_UNAVAILABLE)

    def test_profile_refusals(self):
        self.assertTrue(self.verdict("profile", self.p2, self.actor(self.p2)).ok)
        self.assertEqual(
            self.verdict("profile", self.p2, self.actor(self.p1)).reason,
            eligibility.NOT_YOURS["profile"],
        )
        UserProfile.objects.filter(user=self.p2).update(is_public_profile=False)
        self.assertEqual(self.verdict("profile", self.p2).reason, eligibility.PROFILE_PRIVATE)
        UserProfile.objects.filter(user=self.p2).update(is_public_profile=True)
        type(self.p2).objects.filter(pk=self.p2.pk).update(deletion_requested_at=timezone.now())
        self.assertEqual(self.verdict("profile", self.p2).reason, eligibility.PROFILE_UNAVAILABLE)
        type(self.p2).objects.filter(pk=self.p2.pk).update(
            deletion_requested_at=None, is_active=False
        )
        self.assertEqual(self.verdict("profile", self.p2).reason, eligibility.PROFILE_UNAVAILABLE)


class AudienceTests(BoostsTestBase):

    def start_body(self, target_type, target, **options):
        return {"target_type": target_type, "target_id": str(target.pk), "days": 3, **options}

    def test_the_radius_must_be_one_of_the_choices(self):
        post = self.post(self.p2)
        self.give(self.account(self.p2), 500)
        response = self.api(self.p2, "post", "", self.start_body("post", post, radius_km=30))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid")
        response = self.api(self.p2, "post", "", self.start_body("post", post, radius_km=250))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["audience"]["radius_km"], 250)

    def test_no_location_is_refused(self):
        self.place(self.p2, None)
        post = self.post(self.p2)
        self.give(self.account(self.p2), 500)
        response = self.api(self.p2, "post", "", self.start_body("post", post))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "no_location")
        self.assertEqual(
            response.data["message"], "Add a location first, so we know who's nearby."
        )
        # A pin on the post is a location.
        pinned = self.post(self.p2, latitude=9.97, longitude=76.28)
        response = self.api(self.p2, "post", "", self.start_body("post", pinned))
        self.assertEqual(response.status_code, 201, response.data)

    def test_a_trial_is_always_its_own_sport(self):
        self.give(self.club_account, 1000)
        response = self.api(self.owner, "post", "", self.start_body(
            "trial", self.trial(), same_sport=False
        ), org=self.org)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["message"], audience.TRIAL_SPORT_MESSAGE)

    def test_who_defaults_and_fixed_values(self):
        self.assertEqual(self.start("post", self.post(self.p2)).audience["who"], "everyone")
        self.assertEqual(self.start("page", self.org).audience["who"], "everyone")
        self.assertEqual(self.start("profile", self.p3).audience["who"], "clubs_coaches_scouts")
        self.assertEqual(self.start("trial", self.trial()).audience["who"], "players")
        self.give(self.account(self.p1), 500)
        response = self.api(self.p1, "post", "", self.start_body("profile", self.p1, who="players"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid")

    def test_the_estimate_leaves_out_the_owner_blocked_and_inactive(self):
        post = self.post(self.p2)

        def people():
            data = body(self.api(
                self.p2, "get", "estimate", target_type="post", target_id=str(post.pk)
            ))["data"]
            self.assertTrue(data["eligible"], data)
            return data["people"]

        # p1, p3 and the academy (a post reaches clubs too); never p2.
        self.assertEqual(people(), 3)
        Block.objects.create(blocker_user=self.p1, blocked_user=self.p2)
        self.assertEqual(people(), 2)
        type(self.p3).objects.filter(pk=self.p3.pk).update(is_active=False)
        self.assertEqual(people(), 1)

    def test_rounding(self):
        self.assertEqual(audience.round_people(3), 3)
        self.assertEqual(audience.round_people(14), 10)
        self.assertEqual(audience.round_people(456), 460)
        self.assertEqual(audience.round_people(1234), 1200)


class StartTests(BoostsTestBase):

    def test_starting_spends_the_price_and_makes_an_active_boost(self):
        self.give(self.account(self.p2), 500)
        post = self.post(self.p2, "Match day highlights")
        response = self.api(self.p2, "post", "", {
            "target_type": "post", "target_id": str(post.pk), "days": 7,
        })
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        boost = Boost.objects.get(pk=data["id"])
        self.assertEqual(boost.status, Boost.Status.ACTIVE)
        self.assertEqual(boost.ends_at - boost.starts_at, timedelta(days=7))
        self.assertEqual(boost.title, "Match day highlights")
        self.assertEqual(boost.debit.ref_type, "boost")
        self.assertEqual(boost.debit.ref_id, str(boost.pk))
        self.assertEqual(boost.debit.amount, -100)
        self.assertEqual(credit_service.balance(self.account(self.p2)), 400)
        # Shown days count the day you are in: just started, all 7 are left.
        self.assertEqual(data["days_left"], 7)

    def test_not_enough_credits_leaves_no_boost_and_no_debit(self):
        self.give(self.account(self.p2), 50)
        response = self.api(self.p2, "post", "", {
            "target_type": "post", "target_id": str(self.post(self.p2).pk), "days": 7,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "not_enough_credits")
        self.assertEqual(response.data["data"]["balance"], 50)
        self.assertEqual(response.data["data"]["needed"], 100)
        self.assertFalse(Boost.objects.exists())
        self.assertFalse(CreditTransaction.objects.filter(kind="debit").exists())

    def test_a_second_boost_of_the_same_target_is_refused(self):
        post = self.post(self.p2)
        self.start("post", post)
        balance = credit_service.balance(self.account(self.p2))
        response = self.api(self.p2, "post", "", {
            "target_type": "post", "target_id": str(post.pk), "days": 3,
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["data"]["code"], "already_boosted")
        self.assertEqual(credit_service.balance(self.account(self.p2)), balance)

    def test_a_double_tap_is_one_boost_and_one_spend(self):
        post = self.post(self.p2)
        self.start("post", post)
        balance = credit_service.balance(self.account(self.p2))
        # The pre-check misses (a racing request); the constraint catches it.
        with patch.object(boost_service, "_active_boost_of", return_value=None):
            response = self.api(self.p2, "post", "", {
                "target_type": "post", "target_id": str(post.pk), "days": 3,
            })
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["data"]["code"], "already_boosted")
        self.assertEqual(Boost.objects.count(), 1)
        self.assertEqual(credit_service.balance(self.account(self.p2)), balance)
        self.assertEqual(CreditTransaction.objects.filter(kind="debit").count(), 1)

    def test_under_18_accounts_can_boost(self):
        minor = make_user("young", birthdate=child_birthdate())
        self.place(minor, (9.97, 76.28))
        self.plays(minor)
        self.give(self.account(minor), 200)
        response = self.api(minor, "post", "", {
            "target_type": "profile", "target_id": str(minor.pk), "days": 3,
        })
        self.assertEqual(response.status_code, 201, response.data)


class CancelTests(BoostsTestBase):

    def test_day_one_of_seven_gives_six_sevenths_back_rounded_down(self):
        boost = self.start("post", self.post(self.p2), credits=100)
        cancelled = boost_service.cancel(
            self.actor(self.p2), boost.pk, now=boost.starts_at + timedelta(hours=1)
        )
        self.assertEqual(cancelled.status, Boost.Status.CANCELLED)
        self.assertEqual(cancelled.refunded_credits, 85)     # floor(100 × 6 / 7)
        self.assertEqual(credit_service.balance(self.account(self.p2)), 85)

    def test_the_last_day_gives_nothing_back(self):
        boost = self.start("post", self.post(self.p2), credits=100)
        cancelled = boost_service.cancel(
            self.actor(self.p2), boost.pk, now=boost.ends_at - timedelta(hours=1)
        )
        self.assertEqual(cancelled.refunded_credits, 0)

    def test_an_expired_lot_keeps_nothing_and_refunded_credits_says_so(self):
        account = self.account(self.p2)
        self.give(account, 60, days=2)       # spent first: it expires first
        self.give(account, 100, days=30)
        boost = self.start("post", self.post(self.p2), credits=0)
        # 3 days later the 60-credit lot has expired. 3 whole days left →
        # 42 asked back; only the 40 taken from the live lot can return.
        cancelled = boost_service.cancel(
            self.actor(self.p2), boost.pk,
            now=boost.starts_at + timedelta(days=3, hours=1),
        )
        self.assertEqual(cancelled.refunded_credits, 40)
        refund = CreditTransaction.objects.get(refund_of=boost.debit)
        self.assertEqual(refund.amount, 40)

    def test_only_the_payer_cancels(self):
        boost = self.start("post", self.post(self.p2))
        response = self.api(self.p3, "post", f"{boost.pk}/cancel")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["data"]["code"], "not_found")
        response = self.api(self.p2, "post", f"{boost.pk}/cancel")
        self.assertEqual(response.status_code, 200, response.data)
        response = self.api(self.p2, "post", f"{boost.pk}/cancel")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["data"]["code"], "not_active")


class StopAndEndTests(BoostsTestBase):

    def test_an_admin_stop_refunds_the_unused_days_or_everything(self):
        first = self.start("post", self.post(self.p2), credits=100)
        stopped = boost_service.stop(
            first, reason=Boost.StopReason.ADMIN, now=first.starts_at + timedelta(hours=1)
        )
        self.assertEqual(stopped.status, Boost.Status.STOPPED)
        self.assertEqual(stopped.stop_reason, "admin")
        self.assertEqual(stopped.refunded_credits, 85)

        second = self.start("post", self.post(self.p3), credits=100)
        stopped = boost_service.stop(second, reason=Boost.StopReason.ADMIN, refund_all=True)
        self.assertEqual(stopped.refunded_credits, 100)
        self.assertIsNone(boost_service.stop(second, reason=Boost.StopReason.ADMIN))

    def test_end_due_ends_without_a_refund(self):
        boost = self.start("post", self.post(self.p2), credits=100)
        self.assertEqual(boost_service.end_due(boost.ends_at - timedelta(minutes=1)), [])
        ended = boost_service.end_due(boost.ends_at + timedelta(seconds=1))
        self.assertEqual([row.pk for row in ended], [boost.pk])
        boost.refresh_from_db()
        self.assertEqual(boost.status, Boost.Status.ENDED)
        self.assertEqual(boost.refunded_credits, 0)
        self.assertEqual(credit_service.balance(self.account(self.p2), boost.ends_at), 0)
        self.assertEqual(boost_service.end_due(boost.ends_at + timedelta(seconds=2)), [])


class CatalogTests(BoostsTestBase):

    def test_monthly_credits_are_available(self):
        for key in ("person.monthly_credits", "org.monthly_credits"):
            self.assertTrue(Feature.objects.get(key=key).is_available, key)


class DaysLeftTests(BoostsTestBase):
    """The payload's days_left counts UP (the day you are in counts); the
    refund still counts whole unused days only."""

    def test_just_started_shows_every_day(self):
        for days in (3, 7, 14):
            boost = self.start("post", self.post(self.p2), days=days)
            self.assertEqual(boost_payload(boost)["days_left"], days, days)

    def test_part_of_a_day_counts_as_a_day(self):
        boost = self.start("post", self.post(self.p2), days=3)
        shown = boost_service.days_left_shown
        self.assertEqual(shown(boost, now=boost.ends_at - timedelta(days=2, hours=1)), 3)
        self.assertEqual(shown(boost, now=boost.ends_at - timedelta(days=2)), 2)
        self.assertEqual(shown(boost, now=boost.ends_at - timedelta(hours=5)), 1)
        self.assertEqual(shown(boost, now=boost.ends_at), 0)
        self.assertEqual(shown(boost, now=boost.ends_at + timedelta(hours=1)), 0)

    def test_ended_cancelled_and_stopped_show_none(self):
        ended = self.start("post", self.post(self.p2), days=3)
        boost_service.end_due(ended.ends_at + timedelta(seconds=1))
        ended.refresh_from_db()
        self.assertEqual(ended.status, Boost.Status.ENDED)

        cancelled = self.start("post", self.post(self.p2), days=7)
        cancelled = boost_service.cancel(self.actor(self.p2), cancelled.pk)
        self.assertEqual(cancelled.status, Boost.Status.CANCELLED)

        stopped = self.start("post", self.post(self.p3), days=14)
        stopped = boost_service.stop(stopped, reason=Boost.StopReason.ADMIN)
        self.assertEqual(stopped.status, Boost.Status.STOPPED)

        for boost in (ended, cancelled, stopped):
            self.assertEqual(boost_payload(boost)["days_left"], 0, boost.status)

    def test_shown_seven_refunds_six_sevenths(self):
        boost = self.start("post", self.post(self.p2), days=7, credits=100)
        now = boost.ends_at - timedelta(days=6, hours=23)
        self.assertEqual(boost_service.days_left_shown(boost, now=now), 7)
        self.assertEqual(boost_service.whole_days_left(boost, now=now), 6)
        self.assertEqual(boost_service.refund_amount(boost, now=now), 100 * 6 // 7)
        cancelled = boost_service.cancel(self.actor(self.p2), boost.pk, now=now)
        self.assertEqual(cancelled.refunded_credits, 100 * 6 // 7)
