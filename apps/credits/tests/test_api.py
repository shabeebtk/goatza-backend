"""GET /billing/credits and /billing/credits/history."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.credits.models import CreditGrantState
from apps.credits.services import credit_service
from apps.credits.tests.base import CreditsTestBase

KEYS = {
    "credits_open", "boosts_open", "can_manage", "balance", "expiring_soon",
    "lots", "packs", "plans", "subscription", "scheduled", "monthly",
}


class WalletTests(CreditsTestBase):

    def wallet(self, user=None, org=None):
        if org is not None:
            response = self.club(user or self.owner, "get", "credits", org=org)
        else:
            response = self.person(user or self.p1, "get", "credits")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_a_person_with_credits_open(self):
        now = timezone.now()
        late = self.give(credits=200, days=200, now=now)
        soon = self.give(credits=40, days=10, now=now)

        data = self.wallet()

        self.assertEqual(set(data), KEYS)
        self.assertEqual(
            (data["credits_open"], data["boosts_open"], data["can_manage"], data["balance"]),
            (True, False, True, 240),
        )
        self.assertEqual(data["expiring_soon"]["credits"], 40)
        self.assertEqual([lot["id"] for lot in data["lots"]], [str(soon.pk), str(late.pk)])
        self.assertEqual(
            set(data["lots"][0]),
            {"id", "source", "credits_total", "credits_remaining", "expires_at", "created_at"},
        )
        self.assertEqual(
            [pack["key"] for pack in data["packs"]],
            ["credits_100", "credits_550", "credits_1200"],
        )
        self.assertEqual(data["packs"][1], {
            "key": "credits_550", "name": "550 credits", "credits": 500,
            "bonus_credits": 50, "total": 550, "amount": 49900,
            "currency": "INR", "highlight": "Popular",
        })
        self.assertEqual(data["plans"], [{
            "key": "credits_person_300", "name": "Credits 300 / month",
            "monthly_credits": 300, "amount": 24900, "currency": "INR",
        }])
        self.assertIsNone(data["subscription"])
        self.assertIsNone(data["monthly"])

    def test_nothing_expiring_within_30_days_says_nothing(self):
        self.give(credits=20, days=45)
        self.assertIsNone(self.wallet()["expiring_soon"])

    def test_closed_offers_nothing(self):
        self.give(credits=20)
        self.switch(credits_open=False)
        data = self.wallet()
        self.assertFalse(data["credits_open"])
        self.assertEqual((data["packs"], data["plans"], data["monthly"]), ([], [], None))
        self.assertEqual(data["balance"], 20)

    def test_pro_monthly_and_the_credits_subscription(self):
        self.make_sub(self.p1, plan_key="player_pro")
        sub = self.make_sub(self.p1, plan_key="credits_person_300")
        later = timezone.now() + timedelta(days=12)
        CreditGrantState.objects.create(user=self.p1, next_grant_at=later)

        data = self.wallet()

        self.assertEqual(data["monthly"], {"credits": 50, "next_grant_at": later})
        self.assertEqual(data["subscription"]["id"], str(sub.pk))
        self.assertEqual(data["subscription"]["plan_key"], "credits_person_300")
        self.assertIsNone(data["scheduled"])

    def test_a_club_owner_and_a_member(self):
        self.give(self.club_account, credits=500)
        owner = self.wallet(org=self.org)
        self.assertTrue(owner["can_manage"])
        self.assertEqual(owner["balance"], 500)
        self.assertEqual(
            [pack["key"] for pack in owner["packs"]],
            ["credits_100", "credits_550", "credits_1200", "credits_3000"],
        )
        self.assertEqual([plan["key"] for plan in owner["plans"]], ["credits_club_1500"])

        coach = self.wallet(user=self.coach, org=self.org)
        self.assertFalse(coach["can_manage"])
        self.assertEqual(coach["balance"], 500)
        response = self.pack_checkout("credits_550", user=self.coach, org=self.org)
        self.assert_code(response, "forbidden", 403)

    def test_constant_queries(self):
        self.client.force_authenticate(user=self.p1)
        self.client.get("/billing/credits")  # warm the catalog cache
        self.give(credits=10)
        with CaptureQueriesContext(connection) as few:
            self.client.get("/billing/credits")
        for days in range(2, 12):
            self.give(credits=10, days=days)
        with CaptureQueriesContext(connection) as many:
            self.client.get("/billing/credits")
        self.assertEqual(len(many), len(few))


class HistoryTests(CreditsTestBase):

    def test_pages_of_20_newest_first(self):
        now = timezone.now()
        for step in range(25):
            self.give(credits=step + 1, days=60, now=now + timedelta(seconds=step))

        first = self.person(self.p1, "get", "credits/history").data["data"]
        self.assertEqual(len(first["results"]), 20)
        self.assertEqual(first["results"][0]["amount"], 25)
        self.assertEqual(
            set(first["results"][0]),
            {"id", "kind", "amount", "balance_after", "reason", "created_at"},
        )
        second = self.person(
            self.p1, "get", f"credits/history?cursor={first['next_cursor']}"
        ).data["data"]
        self.assertEqual([row["amount"] for row in second["results"]], [5, 4, 3, 2, 1])
        self.assertIsNone(second["next_cursor"])

    def test_signs_and_kinds(self):
        self.give(credits=100)
        credit_service.spend(self.me, 30, reason="Boost · trial", ref_type="boost", ref_id="1")
        rows = self.person(self.p1, "get", "credits/history").data["data"]["results"]
        self.assertEqual(
            [(row["kind"], row["amount"], row["balance_after"]) for row in rows],
            [("debit", -30, 70), ("credit", 100, 100)],
        )

    def test_a_bad_cursor(self):
        response = self.person(self.p1, "get", "credits/history?cursor=junk")
        self.assert_code(response, "invalid_cursor", 400)

    def test_a_club_member_reads_the_clubs(self):
        self.give(self.club_account, credits=10)
        response = self.club(self.coach, "get", "credits/history", org=self.org)
        self.assertEqual(len(response.data["data"]["results"]), 1)
