import unittest

from app.browser_session import (
    SESSION_TTL_SECONDS,
    issue_session_cookie_value,
    verify_session_cookie_value,
)


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.token = "0123456789abcdef0123456789abcdef"
        self.now = 1_800_000_000

    def test_signed_session_is_valid_until_expiry(self):
        cookie = issue_session_cookie_value(self.token, self.now)
        self.assertTrue(verify_session_cookie_value(self.token, cookie, self.now))
        self.assertTrue(
            verify_session_cookie_value(
                self.token, cookie, self.now + SESSION_TTL_SECONDS - 1
            )
        )
        self.assertFalse(
            verify_session_cookie_value(
                self.token, cookie, self.now + SESSION_TTL_SECONDS
            )
        )

    def test_cookie_is_bound_to_internal_token(self):
        cookie = issue_session_cookie_value(self.token, self.now)
        self.assertFalse(
            verify_session_cookie_value("abcdef0123456789abcdef0123456789", cookie, self.now)
        )

    def test_rejects_malformed_and_expired_values(self):
        self.assertFalse(verify_session_cookie_value(self.token, "bad", self.now))
        expired = issue_session_cookie_value(self.token, self.now - SESSION_TTL_SECONDS)
        self.assertFalse(verify_session_cookie_value(self.token, expired, self.now))

    def test_rejects_expiry_beyond_allowed_window(self):
        far_future = issue_session_cookie_value(self.token, self.now + 1)
        self.assertFalse(verify_session_cookie_value(self.token, far_future, self.now))


if __name__ == "__main__":
    unittest.main()
