import unittest

from app.internal_auth import internal_token_is_configured, valid_internal_bearer


class InternalAuthTests(unittest.TestCase):
    def setUp(self):
        self.token = "0123456789abcdef0123456789abcdef"

    def test_valid_bearer(self):
        self.assertTrue(valid_internal_bearer(self.token, f"Bearer {self.token}"))

    def test_normalizes_copy_paste_whitespace(self):
        self.assertTrue(valid_internal_bearer(f"  {self.token}\\n", f" Bearer {self.token}\\t"))

    def test_accepts_case_insensitive_bearer_scheme(self):
        self.assertTrue(valid_internal_bearer(self.token, f"bearer {self.token}"))

    def test_rejects_wrong_token(self):
        self.assertFalse(valid_internal_bearer(self.token, "Bearer wrong-token"))

    def test_rejects_short_or_non_ascii_configured_token(self):
        self.assertFalse(internal_token_is_configured("short"))
        self.assertFalse(internal_token_is_configured("x" * 31 + "é"))

    def test_rejects_missing_or_malformed_header(self):
        self.assertFalse(valid_internal_bearer(self.token, None))
        self.assertFalse(valid_internal_bearer(self.token, self.token))


if __name__ == "__main__":
    unittest.main()
