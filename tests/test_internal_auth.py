import unittest

from app.internal_auth import internal_token_is_configured, valid_internal_bearer


class InternalBearerAuthTests(unittest.TestCase):
    def setUp(self):
        self.token = "samer-test-token-that-is-at-least-32-chars"

    def test_missing_or_short_config_fails_closed(self):
        for token in (None, "", "short", "غیر ASCII" * 4):
            with self.subTest(token=token):
                self.assertFalse(internal_token_is_configured(token))
                self.assertFalse(valid_internal_bearer(token, f"Bearer {self.token}"))

    def test_missing_header_is_rejected(self):
        for header in (None, "", self.token, f"Basic {self.token}", "Bearer "):
            with self.subTest(header=header):
                self.assertFalse(valid_internal_bearer(self.token, header))

    def test_wrong_token_is_rejected(self):
        self.assertFalse(valid_internal_bearer(self.token, "Bearer wrong-token-value"))

    def test_exact_bearer_token_is_accepted(self):
        self.assertTrue(valid_internal_bearer(self.token, f"Bearer {self.token}"))


if __name__ == "__main__":
    unittest.main()
