"""
utils.otp_validation: six digits from `secrets`, compared as strings.

Four digits was 10,000 codes; with the per-address throttle that is guessable
for a patient attacker. Six is a million. The compare is a STRING compare
because a client sending the code as a JSON number has already dropped a
leading zero, and accepting 4213 for "004213" would quietly shrink the space.
"""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from utils import otp_validation
from utils.otp_validation import OTP_LENGTH, generate_otp, verify_otp

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "otp-validation-tests",
    }
}

EMAIL = "otp-player@example.com"


@override_settings(CACHES=LOCMEM)
class OtpGenerationTests(TestCase):

    def setUp(self):
        cache.clear()

    def test_the_code_is_six_ascii_digits(self):
        self.assertEqual(OTP_LENGTH, 6)
        for _ in range(50):
            code = generate_otp(EMAIL)
            self.assertEqual(len(code), 6, code)
            self.assertTrue(code.isascii() and code.isdigit(), code)

    def test_it_comes_from_secrets_not_random(self):
        with patch.object(otp_validation.secrets, "randbelow", return_value=42) as rb:
            code = generate_otp(EMAIL)

        rb.assert_called_once_with(10 ** 6)
        # Zero-padded: a small draw is still six characters.
        self.assertEqual(code, "000042")

    def test_the_issued_code_verifies_once(self):
        code = generate_otp(EMAIL)

        self.assertTrue(verify_otp(EMAIL, code))
        self.assertFalse(verify_otp(EMAIL, code))


@override_settings(CACHES=LOCMEM)
class OtpVerificationTests(TestCase):

    def setUp(self):
        cache.clear()
        with patch.object(otp_validation.secrets, "randbelow", return_value=4213):
            self.code = generate_otp(EMAIL)  # "004213"

    def test_a_leading_zero_is_kept(self):
        self.assertEqual(self.code, "004213")
        self.assertTrue(verify_otp(EMAIL, "004213"))

    def test_a_number_that_lost_its_leading_zeros_does_not_verify(self):
        self.assertFalse(verify_otp(EMAIL, 4213))
        self.assertFalse(verify_otp(EMAIL, "4213"))
        # And the miss did not spend the code.
        self.assertTrue(verify_otp(EMAIL, "004213"))

    def test_surrounding_whitespace_from_a_paste_is_forgiven(self):
        self.assertTrue(verify_otp(EMAIL, "  004213\n"))

    def test_the_wrong_length_or_non_digits_never_verify(self):
        for bad in ("04213", "0042130", "00421a", "００４２１３", "", None):
            with self.subTest(bad=bad):
                self.assertFalse(verify_otp(EMAIL, bad))

    def test_an_old_four_digit_code_is_refused(self):
        self.assertFalse(verify_otp(EMAIL, "4213"))

    def test_a_code_for_another_purpose_does_not_verify(self):
        self.assertFalse(verify_otp(EMAIL, "004213", purpose="account_deletion"))

    def test_an_integer_code_of_six_digits_verifies(self):
        # A JSON number with no leading zero is still a valid six-digit code.
        cache.clear()
        with patch.object(otp_validation.secrets, "randbelow", return_value=987654):
            generate_otp(EMAIL)

        self.assertTrue(verify_otp(EMAIL, 987654))
