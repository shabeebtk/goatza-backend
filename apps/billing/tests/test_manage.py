"""POST /billing/subscription/cancel, /switch and /resume."""

from datetime import timedelta

from django.utils import timezone

from apps.billing.models import PlanPrice, Subscription
from apps.billing.payments.base import ProviderError
from apps.billing.tests.payments_base import PaymentsTestBase

CANCEL = "subscription/cancel"
SWITCH = "subscription/switch"
RESUME = "subscription/resume"


class CancelTests(PaymentsTestBase):

    def test_cancel_at_period_end(self):
        sub = self.make_sub(self.p1)
        response = self.person(self.p1, "post", CANCEL)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertTrue(data["subscription"]["cancel_at_period_end"])
        self.assertIsNone(data["subscription"]["next_charge_at"])
        self.assertEqual(data["plan"]["tier"], "pro")
        self.assertEqual(self.fake.cancelled, [(sub.provider_subscription_id, True)])
        sub.refresh_from_db()
        self.assertTrue(sub.cancel_at_period_end)
        self.assertIsNotNone(sub.cancelled_at)
        self.assertEqual(self.sent_subjects(), ["Player Pro is cancelled"])
        self.p1.refresh_from_db()
        self.assertTrue(self.p1.is_pro)

    def test_a_repeat_is_a_no_op(self):
        self.make_sub(self.p1)
        self.person(self.p1, "post", CANCEL)
        response = self.person(self.p1, "post", CANCEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.fake.cancelled), 1)
        self.assertEqual(len(self.sent_subjects()), 1)

    def test_nothing_to_cancel(self):
        self.assert_code(self.person(self.p1, "post", CANCEL), "nothing_to_cancel", 409)
        self.make_sub(self.p2, status="cancelled")
        self.assert_code(self.person(self.p2, "post", CANCEL), "nothing_to_cancel", 409)
        self.make_sub(self.p3, status="halted")
        self.assert_code(self.person(self.p3, "post", CANCEL), "nothing_to_cancel", 409)

    def test_pending_can_be_cancelled(self):
        self.make_sub(self.p1, status="pending")
        self.assertEqual(self.person(self.p1, "post", CANCEL).status_code, 200)

    def test_only_billing_manage_cancels_for_a_club(self):
        self.make_sub(self.org)
        for user in (self.coach, self.staff):
            self.assert_code(self.club(user, "post", CANCEL), "forbidden", 403)
        self.assertEqual(self.club(self.owner, "post", CANCEL).status_code, 200)
        self.assertEqual(self.sent_to("Club Pro is cancelled"), [[self.owner.email]])

    def test_a_waiting_resume_is_cancelled_too(self):
        old = self.make_sub(self.p1, cancel_at_period_end=True)
        waiting = self.make_sub(
            self.p1, status="authenticated", starts_at=old.current_period_end,
            replaces=old,
        )
        response = self.person(self.p1, "post", CANCEL)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn((waiting.provider_subscription_id, False), self.fake.cancelled)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, "cancelled")
        self.assertIsNone(response.data["data"]["scheduled"])
        self.assertEqual(self.sent_subjects(), ["Player Pro is cancelled"])

    def test_a_provider_failure_is_503(self):
        self.make_sub(self.p1)
        self.fake.fail_next = ProviderError("unavailable", "Down.")
        self.assert_code(self.person(self.p1, "post", CANCEL), "payments_unavailable", 503)
        self.assertFalse(Subscription.objects.get().cancel_at_period_end)


class SwitchTests(PaymentsTestBase):

    def test_monthly_to_yearly_starts_at_the_period_end(self):
        old = self.make_sub(self.p1, interval="month")
        response = self.person(self.p1, "post", SWITCH, {"interval": "year"})
        self.assertEqual(response.status_code, 201, response.data)
        new = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.assertEqual(new.interval, "year")
        self.assertEqual(new.amount, 79900)
        self.assertEqual(new.starts_at, old.current_period_end)
        self.assertEqual(new.replaces, old)
        self.assertEqual(new.status, "created")
        self.assertEqual(self.fake.created[-1]["start_at"], old.current_period_end)
        self.assertIn("Yearly, from", response.data["data"]["checkout"]["description"])
        # The old one is only cancelled once the new one is authorised.
        self.assertEqual(self.fake.cancelled, [])
        old.refresh_from_db()
        self.assertFalse(old.cancel_at_period_end)

    def test_a_double_tap_reuses_the_checkout(self):
        self.make_sub(self.p1, interval="month")
        first = self.person(self.p1, "post", SWITCH, {"interval": "year"})
        second = self.person(self.p1, "post", SWITCH, {"interval": "year"})
        self.assertEqual(first.data["data"]["subscription_id"],
                         second.data["data"]["subscription_id"])
        self.assertEqual(Subscription.objects.count(), 2)

    def test_refusals(self):
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "nothing_to_switch", 409,
        )
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "week"}),
            "invalid_interval", 400,
        )
        same = self.make_sub(self.p1, interval="month")
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "month"}),
            "nothing_to_switch", 409,
        )
        Subscription.objects.filter(pk=same.pk).update(status="pending")
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "nothing_to_switch", 409,
        )
        Subscription.objects.filter(pk=same.pk).update(
            status="active", cancel_at_period_end=True
        )
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "use_resume", 409,
        )

    def test_a_period_already_over_cannot_be_switched(self):
        self.make_sub(self.p1, period_end=timezone.now() - timedelta(hours=1))
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "nothing_to_switch", 409,
        )

    def test_a_switch_already_waiting(self):
        old = self.make_sub(self.p1, interval="month")
        self.make_sub(self.p1, interval="year", status="authenticated",
                      starts_at=old.current_period_end, replaces=old)
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "nothing_to_switch", 409,
        )

    def test_no_price_for_the_other_interval(self):
        self.make_sub(self.p1, interval="month")
        PlanPrice.objects.filter(plan__key="player_pro", interval="year").update(
            is_active=False
        )
        self.assert_code(
            self.person(self.p1, "post", SWITCH, {"interval": "year"}),
            "invalid_interval", 400,
        )

    def test_a_club_coach_cannot_switch(self):
        self.make_sub(self.org, interval="month")
        self.assert_code(
            self.club(self.coach, "post", SWITCH, {"interval": "year"}),
            "forbidden", 403,
        )


class ResumeTests(PaymentsTestBase):

    def test_resume_starts_at_the_old_period_end(self):
        old = self.make_sub(self.p1, cancel_at_period_end=True)
        response = self.person(self.p1, "post", RESUME)
        self.assertEqual(response.status_code, 201, response.data)
        new = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.assertEqual(new.starts_at, old.current_period_end)
        self.assertEqual(new.price, old.price)
        self.assertEqual(new.interval, "month")
        self.assertEqual(new.replaces, old)

        # Authorised: it is scheduled, and the old one stays set to end.
        self.fake.set_state(new.provider_subscription_id, "authenticated")
        response = self.person(self.p1, "post", "checkout/confirm",
                               self.confirm_body(new.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["scheduled"]["id"], str(new.pk))
        self.assertEqual(self.fake.cancelled, [])
        self.assertEqual(self.sent_subjects(), [])

    def test_a_status_cancelled_one_in_its_period_can_be_resumed(self):
        self.make_sub(self.p1, status="cancelled")
        self.assertEqual(self.person(self.p1, "post", RESUME).status_code, 201)

    def test_resume_uses_the_current_price_when_the_old_one_was_retired(self):
        old = self.make_sub(self.p1, cancel_at_period_end=True)
        PlanPrice.objects.filter(pk=old.price_id).update(is_active=False)
        new_price = PlanPrice.objects.create(
            plan=old.plan, interval="month", currency="INR", amount=12900
        )
        response = self.person(self.p1, "post", RESUME)
        new = Subscription.objects.get(pk=response.data["data"]["subscription_id"])
        self.assertEqual(new.price, new_price)
        self.assertEqual(new.amount, 12900)

    def test_refusals(self):
        self.assert_code(self.person(self.p1, "post", RESUME), "nothing_to_resume", 409)
        old = self.make_sub(self.p1)
        self.assert_code(self.person(self.p1, "post", RESUME), "nothing_to_resume", 409)
        Subscription.objects.filter(pk=old.pk).update(cancel_at_period_end=True)
        self.make_sub(self.p1, status="authenticated",
                      starts_at=old.current_period_end, replaces=old)
        self.assert_code(self.person(self.p1, "post", RESUME), "nothing_to_resume", 409)
        self.make_sub(self.p2, status="cancelled",
                      period_end=timezone.now() - timedelta(days=1))
        self.assert_code(self.person(self.p2, "post", RESUME), "nothing_to_resume", 409)
