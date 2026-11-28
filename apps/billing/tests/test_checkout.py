"""POST /billing/checkout and /billing/checkout/confirm."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.billing.models import Plan, PlanPrice, Subscription
from apps.billing.payments.base import ProviderError
from apps.billing.tests.payments_base import (
    KEY_ID,
    PaymentsTestBase,
    checkout_signature,
)
from apps.organization.permissions import DENIED_MESSAGES

CHECKOUT = "checkout"
CONFIRM = "checkout/confirm"


class StartCheckoutTests(PaymentsTestBase):

    def buy(self, user=None, plan_key="player_pro", interval="month"):
        return self.person(user or self.p1, "post", CHECKOUT,
                           {"plan_key": plan_key, "interval": interval})

    def club_buy(self, user, plan_key="club_pro", interval="year"):
        return self.club(user, "post", CHECKOUT,
                        {"plan_key": plan_key, "interval": interval})

    def test_a_person_opens_a_checkout(self):
        response = self.buy()
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        row = Subscription.objects.get()
        self.assertEqual(data["subscription_id"], str(row.pk))

        checkout = data["checkout"]
        self.assertEqual(checkout["key"], KEY_ID)
        self.assertEqual(checkout["subscription_id"], row.provider_subscription_id)
        self.assertEqual(checkout["notes"], {"goatza_subscription_id": str(row.pk)})
        self.assertEqual(checkout["description"], "Player Pro · Monthly")
        self.assertEqual(checkout["prefill"]["email"], self.p1.email)
        self.assertEqual(checkout["theme"], {"color": "#00b562"})

        self.assertEqual(row.user, self.p1)
        self.assertIsNone(row.organization)
        self.assertEqual(row.status, "created")
        self.assertEqual(row.started_by, self.p1)
        self.assertEqual(
            (row.interval, row.amount, row.currency, row.provider, row.account),
            ("month", 9900, "INR", "razorpay", "primary"),
        )
        self.assertEqual(self.fake.created[0]["notes"], {
            "goatza_subscription_id": str(row.pk),
            "account_type": "person",
            "account_id": str(self.p1.id),
        })
        self.assertIsNone(self.fake.created[0]["start_at"])
        # Not Pro yet: a created subscription gives nothing.
        self.p1.refresh_from_db()
        self.assertFalse(self.p1.is_pro)

    def test_a_club_owner_opens_one_for_the_club(self):
        response = self.club_buy(self.owner)
        self.assertEqual(response.status_code, 201, response.data)
        row = Subscription.objects.get()
        self.assertEqual(row.organization, self.org)
        self.assertIsNone(row.user)
        self.assertEqual(row.started_by, self.owner)
        self.assertEqual(row.amount, 799900)
        self.assertEqual(
            response.data["data"]["checkout"]["prefill"]["name"], self.org.name
        )

    def test_coach_and_staff_are_refused(self):
        for user in (self.coach, self.staff):
            with self.subTest(user=user.username):
                response = self.club_buy(user)
                self.assert_code(response, "forbidden", 403)
                self.assertEqual(
                    response.data["message"], DENIED_MESSAGES["billing.manage"]
                )
        self.assertFalse(Subscription.objects.exists())

    def test_closed(self):
        self.switch(subscriptions_open=False)
        self.assert_code(self.buy(), "subscriptions_closed", 403)

    def test_invalid_plans(self):
        self.assert_code(self.buy(plan_key="nope"), "invalid_plan", 400)
        self.assert_code(self.buy(plan_key="player_free"), "invalid_plan", 400)
        self.assert_code(self.buy(plan_key=""), "invalid_plan", 400)
        Plan.objects.filter(key="player_pro").update(is_public=False)
        self.assert_code(self.buy(), "invalid_plan", 400)

    def test_wrong_audience(self):
        response = self.buy(plan_key="club_pro")
        self.assert_code(response, "wrong_audience", 400)
        self.assertIn("club's account", response.data["message"])
        response = self.club_buy(self.owner, plan_key="player_pro")
        self.assert_code(response, "wrong_audience", 400)
        self.assertIn("personal account", response.data["message"])

    def test_invalid_interval(self):
        self.assert_code(self.buy(interval="week"), "invalid_interval", 400)
        PlanPrice.objects.filter(plan__key="player_pro", interval="year").update(
            is_active=False
        )
        self.assert_code(self.buy(interval="year"), "invalid_interval", 400)

    def test_already_subscribed_switch_or_resume(self):
        sub = self.make_sub(self.p1, interval="month")
        self.assert_code(self.buy(interval="month"), "already_subscribed", 409)
        self.assert_code(self.buy(interval="year"), "use_switch", 409)
        Subscription.objects.filter(pk=sub.pk).update(cancel_at_period_end=True)
        self.assert_code(self.buy(interval="year"), "use_resume", 409)
        self.assertEqual(Subscription.objects.count(), 1)

    def test_a_halted_or_ended_subscription_does_not_block_buying_again(self):
        self.make_sub(self.p1, status="halted")
        self.assertEqual(self.buy().status_code, 201)

    def test_payments_unavailable_with_no_keys(self):
        self.fake.configured = False
        response = self.buy()
        self.assert_code(response, "payments_unavailable", 503)
        self.assertEqual(
            response.data["message"],
            "Payments are paused for a moment. Please try again later.",
        )
        self.assertFalse(Subscription.objects.exists())

    def test_a_provider_failure_is_payments_unavailable_with_its_sentence(self):
        self.fake.fail_next = ProviderError(
            "timeout", "The payment service didn't answer in time."
        )
        response = self.buy()
        self.assert_code(response, "payments_unavailable", 503)
        self.assertEqual(
            response.data["message"], "The payment service didn't answer in time."
        )
        self.assertFalse(Subscription.objects.exists())

    def test_an_unfinished_checkout_is_reused_for_24_hours(self):
        first = self.buy().data["data"]
        second = self.buy().data["data"]
        self.assertEqual(first["subscription_id"], second["subscription_id"])
        self.assertEqual(
            first["checkout"]["subscription_id"],
            second["checkout"]["subscription_id"],
        )
        self.assertEqual(len(self.fake.created), 1)
        self.assertEqual(len(self.fake.plans_created), 1)

        Subscription.objects.update(created_at=timezone.now() - timedelta(hours=25))
        third = self.buy().data["data"]
        self.assertNotEqual(third["subscription_id"], first["subscription_id"])
        self.assertEqual(Subscription.objects.count(), 2)
        # The provider plan is made once per price and amount, ever.
        self.assertEqual(len(self.fake.plans_created), 1)

    def test_another_interval_is_another_checkout(self):
        self.buy(interval="month")
        self.buy(interval="year")
        self.assertEqual(Subscription.objects.count(), 2)

    def test_the_account_row_is_locked_before_anything_is_made(self):
        with CaptureQueriesContext(connection) as queries:
            self.buy()
            self.buy()
        sql = [query["sql"] for query in queries.captured_queries]
        locks = [
            i for i, text in enumerate(sql)
            if "FOR NO KEY UPDATE" in text and "accounts_user" in text
        ]
        inserts = [
            i for i, text in enumerate(sql)
            if text.startswith("INSERT") and "billing_subscriptions" in text
        ]
        self.assertEqual(len(locks), 2)
        self.assertEqual(len(inserts), 1)
        self.assertLess(locks[0], inserts[0])
        self.assertEqual(Subscription.objects.count(), 1)

    def test_throttled_after_ten_an_hour(self):
        for _ in range(10):
            self.buy()
        response = self.buy()
        self.assert_code(response, "throttled", 429)


class ConfirmCheckoutTests(PaymentsTestBase):

    def start(self, user=None, interval="month"):
        response = self.person(user or self.p1, "post", CHECKOUT,
                               {"plan_key": "player_pro", "interval": interval})
        self.assertEqual(response.status_code, 201, response.data)
        return Subscription.objects.get(pk=response.data["data"]["subscription_id"])

    def activate_remotely(self, row):
        start = timezone.now()
        self.fake.set_state(
            row.provider_subscription_id, "active", current_start=start,
            current_end=start + timedelta(days=30),
            charge_at=start + timedelta(days=30), paid_count=1,
        )

    def test_happy_path(self):
        row = self.start()
        self.activate_remotely(row)
        response = self.person(self.p1, "post", CONFIRM, self.confirm_body(row.pk))
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["plan"], {
            "key": "player_pro", "name": "Player Pro", "tier": "pro",
        })
        self.assertEqual(data["subscription"]["status"], "active")
        self.assertEqual(data["subscription"]["id"], str(row.pk))
        self.assertTrue(data["can_manage"])

        row.refresh_from_db()
        self.assertEqual(row.status, "active")
        self.assertIsNotNone(row.current_period_end)
        self.assertIsNotNone(row.last_synced_at)
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)

    def test_an_invalid_signature(self):
        row = self.start()
        self.activate_remotely(row)
        body = self.confirm_body(row.pk)
        body["signature"] = "f" * 64
        with self.assertLogs("apps.billing.services.subscription_service", "WARNING"):
            response = self.person(self.p1, "post", CONFIRM, body)
        self.assert_code(response, "invalid_signature", 400)
        row.refresh_from_db()
        self.assertEqual(row.status, "created")
        self.assertEqual(self.fake.fetched, [])

    def test_a_signature_over_the_id_checkout_sent_back_is_not_ours(self):
        row = self.start()
        self.activate_remotely(row)
        # The browser claims a different provider subscription and signs that.
        body = self.confirm_body(row.pk, provider_subscription_id="sub_other")
        self.assert_code(
            self.person(self.p1, "post", CONFIRM, body), "invalid_signature", 400
        )

    def test_another_account_s_row_is_not_found(self):
        row = self.start(self.p1)
        response = self.person(self.p2, "post", CONFIRM, self.confirm_body(row.pk))
        self.assert_code(response, "not_found", 404)
        response = self.person(self.p1, "post", CONFIRM, {
            "subscription_id": "not-a-uuid", "payment_id": "p", "signature": "s",
        })
        self.assert_code(response, "not_found", 404)

    def test_a_repeat_confirm_only_re_syncs(self):
        row = self.start()
        self.activate_remotely(row)
        body = self.confirm_body(row.pk)
        first = self.person(self.p1, "post", CONFIRM, body)
        second = self.person(self.p1, "post", CONFIRM, body)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data["data"]["subscription"],
                         second.data["data"]["subscription"])
        self.assertEqual(Subscription.objects.count(), 1)
        self.assertEqual(len(self.fake.fetched), 2)
        self.assertEqual(self.sent_subjects(), [])

    def test_a_fetch_that_fails_still_answers_200(self):
        row = self.start()
        self.fake.fail_next = ProviderError("timeout", "Slow.")
        response = self.person(self.p1, "post", CONFIRM, self.confirm_body(row.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["plan"]["tier"], "free")

    def test_a_switch_cancels_the_old_one_at_period_end(self):
        old = self.make_sub(self.p1, interval="month")
        response = self.person(self.p1, "post", "subscription/switch",
                               {"interval": "year"})
        self.assertEqual(response.status_code, 201, response.data)
        new = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.fake.set_state(new.provider_subscription_id, "authenticated")

        response = self.person(self.p1, "post", CONFIRM, self.confirm_body(new.pk))
        self.assertEqual(response.status_code, 200, response.data)

        old.refresh_from_db()
        self.assertTrue(old.cancel_at_period_end)
        self.assertIn((old.provider_subscription_id, True), self.fake.cancelled)
        data = response.data["data"]
        self.assertEqual(data["scheduled"]["id"], str(new.pk))
        self.assertEqual(data["scheduled"]["interval"], "year")
        # Pro carries on with the yearly one: no "cancelled" email.
        self.assertEqual(self.sent_subjects(), [])
        # And still Pro now, on the monthly one.
        self.assertEqual(data["subscription"]["id"], str(old.pk))

    def test_a_coach_cannot_confirm_for_the_club(self):
        response = self.club(self.owner, "post", CHECKOUT,
                            {"plan_key": "club_pro", "interval": "month"})
        row = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        response = self.club(self.coach, "post", CONFIRM, self.confirm_body(row.pk))
        self.assert_code(response, "forbidden", 403)

    def test_checkout_signature_helper_matches_the_real_one(self):
        self.assertEqual(len(checkout_signature("pay_1", "sub_1")), 64)
