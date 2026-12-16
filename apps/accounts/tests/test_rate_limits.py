"""
Rate limits on the auth endpoints (apps/accounts/throttles.py).

The incident behind them: a crowd on one venue's Wi-Fi, or one mobile carrier's
NAT, shares ONE public address. Every app open refreshes the session, the
refresh counted toward the shared per-IP 'anon' budget, and the twenty-first
person was signed out. What is pinned here:

  1. A refresh is limited per TOKEN. One token looping is stopped; any number
     of different people on one address are not.
  2. Ordinary logged-out reads have room for a crowd.
  3. Opening up the per-IP limits did not open up one ACCOUNT: guessing at one
     email is stopped at its own limit, from however many addresses.
  4. Every 429 answers in the app's envelope, with Retry-After, because the web
     client waits that long instead of showing the login page.

Every request names its address, so that a passing test says which limit did
the work: a fresh address each time rules the per-IP one out.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import User, UserProfile
from apps.accounts.throttles import LoginEmailThrottle

REFRESH_URL = "/user/token/refresh"
SIGNUP_URL = "/user/signup"
LOGIN_URL = "/user/login"
VERIFY_URL = "/user/verify/otp"
RESET_URL = "/user/reset/password"
# No throttle of its own, so the default 'anon' budget is what counts. NOT one
# of the /public/ pages: those have a scope of their own (public_profile).
ANON_READ_URL = "/sports/list"

VENUE_WIFI = "203.0.113.7"
EMAIL = "player@example.com"
PASSWORD = "Str0ng-password!"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class RateLimitTestCase(TestCase):
    def setUp(self):
        # LocMem is process-wide: wipe DRF's throttle history between tests.
        cache.clear()
        self.client = APIClient()
        self._next_address = 0

    def make_user(self, email=EMAIL, username="player"):
        user = User.objects.create_user(
            email=email,
            username=username,
            password=PASSWORD,
            role=User.Role.PLAYER,
            is_email_verified=True,
        )
        UserProfile.objects.create(user=user, name="Player")
        return user

    def fresh_address(self):
        """An address nobody has used, so no per-IP limit can be the cause."""
        self._next_address += 1
        return f"198.51.100.{self._next_address}"

    def post(self, url, body=None, *, ip=VENUE_WIFI):
        return self.client.post(url, body or {}, format="json", REMOTE_ADDR=ip)

    def assert_rate_limited(self, res):
        """The whole 429 contract the web client reads."""
        self.assertEqual(res.status_code, 429, res.data)
        self.assertIs(res.data["success"], False)
        self.assertTrue(res.data["message"].startswith("Too many tries."), res.data)
        self.assertNotIn("detail", res.data)
        self.assertEqual(res.data["data"]["code"], "rate_limited")

        retry_after = res.data["data"]["retry_after"]
        self.assertIsInstance(retry_after, int)
        self.assertGreater(retry_after, 0)
        self.assertEqual(res.headers["Retry-After"], str(retry_after))


class TokenRefreshRateLimitTests(RateLimitTestCase):
    def refresh_with(self, raw, *, ip=VENUE_WIFI):
        # A browser of its own each time: the answer sets a new cookie, and the
        # shared client would send THAT one next.
        browser = APIClient()
        browser.cookies["refresh_token"] = str(raw)
        return browser.post(REFRESH_URL, {}, format="json", REMOTE_ADDR=ip)

    def test_one_token_is_stopped_at_the_31st_refresh_in_a_minute(self):
        raw = str(RefreshToken.for_user(self.make_user()))

        # The first rotates it and the rest replay inside the grace window.
        statuses = [self.refresh_with(raw).status_code for _ in range(30)]
        self.assertEqual(statuses, [200] * 30)

        res = self.refresh_with(raw)
        self.assert_rate_limited(res)
        self.assertLessEqual(res.data["data"]["retry_after"], 60)

    def test_the_limit_follows_the_token_not_the_address(self):
        raw = str(RefreshToken.for_user(self.make_user()))
        for _ in range(30):
            self.refresh_with(raw, ip=self.fresh_address())

        self.assert_rate_limited(self.refresh_with(raw, ip=self.fresh_address()))

    def test_25_people_on_one_address_all_refresh(self):
        # The old shared budget was 20 a minute for the whole address.
        tokens = [
            RefreshToken.for_user(
                self.make_user(email=f"p{i}@example.com", username=f"player{i}")
            )
            for i in range(25)
        ]

        statuses = [self.refresh_with(token).status_code for token in tokens]

        self.assertEqual(statuses, [200] * 25)

    def test_refreshing_does_not_spend_the_anon_budget(self):
        self.refresh_with(RefreshToken.for_user(self.make_user()))
        self.post(REFRESH_URL)

        spent = [key for key in cache._cache if "throttle_anon_" in key]
        self.assertEqual(spent, [])

        # And the key is really spelled that way, or the line above proves
        # nothing.
        self.client.get(ANON_READ_URL, REMOTE_ADDR=VENUE_WIFI)
        spent = [key for key in cache._cache if "throttle_anon_" in key]
        self.assertEqual(len(spent), 1)

    def test_a_logged_out_visitor_is_told_there_is_no_session_not_429(self):
        # Every logged-out page load asks once; a crowd of them must get the
        # ordinary 401, which the client reads as "not signed in".
        statuses = {self.post(REFRESH_URL).status_code for _ in range(31)}

        self.assertEqual(statuses, {401})


class AnonymousReadRateLimitTests(RateLimitTestCase):
    def test_21_logged_out_reads_from_one_address_all_answer(self):
        statuses = [
            self.client.get(ANON_READ_URL, REMOTE_ADDR=VENUE_WIFI).status_code
            for _ in range(21)
        ]

        self.assertEqual(statuses, [200] * 21)

    def test_it_is_still_limited(self):
        for _ in range(120):
            self.client.get(ANON_READ_URL, REMOTE_ADDR=VENUE_WIFI)

        self.assert_rate_limited(
            self.client.get(ANON_READ_URL, REMOTE_ADDR=VENUE_WIFI)
        )


class PerEmailRateLimitTests(RateLimitTestCase):
    """Every attempt from a NEW address, so only the email's limit can stop it."""

    def attempts(self, url, body, count):
        return [
            self.post(url, body, ip=self.fresh_address()).status_code
            for _ in range(count)
        ]

    def test_signing_up_one_address_over_and_over(self):
        # No password: refused by the view, so no account and no email, and it
        # counts all the same.
        body = {"email": EMAIL}

        self.assertNotIn(429, self.attempts(SIGNUP_URL, body, 5))
        self.assert_rate_limited(
            self.post(SIGNUP_URL, body, ip=self.fresh_address())
        )
        # Somebody else is not affected.
        other = self.post(
            SIGNUP_URL, {"email": "other@example.com"}, ip=self.fresh_address()
        )
        self.assertNotEqual(other.status_code, 429)

    def test_guessing_one_accounts_password(self):
        self.make_user()
        body = {"email": EMAIL, "password": "wrong"}

        self.assertNotIn(429, self.attempts(LOGIN_URL, body, 10))
        res = self.post(LOGIN_URL, body, ip=self.fresh_address())
        self.assert_rate_limited(res)
        # Fifteen minutes, and the sentence says so rather than "a minute".
        self.assertGreater(res.data["data"]["retry_after"], 14 * 60)
        self.assertIn("15 minutes", res.data["message"])

    def test_another_spelling_of_the_address_is_the_same_address(self):
        self.make_user()
        self.attempts(LOGIN_URL, {"email": EMAIL, "password": "wrong"}, 10)

        self.assert_rate_limited(
            self.post(
                LOGIN_URL,
                {"email": f"  {EMAIL.upper()} ", "password": "wrong"},
                ip=self.fresh_address(),
            )
        )

    def test_the_login_window_is_fifteen_minutes(self):
        self.make_user()
        body = {"email": EMAIL, "password": "wrong"}
        start = 1_800_000_000

        with patch.object(LoginEmailThrottle, "timer", return_value=start) as clock:
            self.attempts(LOGIN_URL, body, 10)

            clock.return_value = start + 14 * 60
            res = self.post(LOGIN_URL, body, ip=self.fresh_address())
            self.assertEqual(res.status_code, 429, res.data)

            clock.return_value = start + 15 * 60 + 1
            res = self.post(LOGIN_URL, body, ip=self.fresh_address())
            self.assertNotEqual(res.status_code, 429, res.data)

    def test_guessing_one_accounts_code(self):
        self.make_user()
        body = {"email": EMAIL, "otp": "000000"}

        self.assertNotIn(429, self.attempts(VERIFY_URL, body, 10))
        self.assert_rate_limited(
            self.post(VERIFY_URL, body, ip=self.fresh_address())
        )

    def test_both_doors_that_spend_a_code_share_one_budget(self):
        # Sign-up and password reset take the SAME code, so switching from one
        # to the other must not buy ten more guesses.
        self.make_user()
        self.attempts(VERIFY_URL, {"email": EMAIL, "otp": "000000"}, 10)

        self.assert_rate_limited(
            self.post(
                RESET_URL,
                {"email": EMAIL, "otp": "000000", "new_password": PASSWORD},
                ip=self.fresh_address(),
            )
        )

    def test_a_body_with_no_usable_email_is_the_views_to_refuse(self):
        for body in ({}, {"email": ""}, {"email": 7}, {"email": None}):
            with self.subTest(body=body):
                res = self.post(LOGIN_URL, body, ip=self.fresh_address())
                self.assertEqual(res.status_code, 400, res.data)


class PerAddressRateLimitTests(RateLimitTestCase):
    """Different people each time, so only the address's limit can stop it."""

    def test_thirty_people_on_one_address_can_sign_up_and_log_in(self):
        for url in (SIGNUP_URL, LOGIN_URL, VERIFY_URL):
            with self.subTest(url=url):
                statuses = [
                    self.post(url, {"email": f"p{i}@example.com"}).status_code
                    for i in range(30)
                ]
                self.assertNotIn(429, statuses)

                self.assert_rate_limited(
                    self.post(url, {"email": "late@example.com"})
                )
