import os
import unittest
from unittest.mock import patch

from app.toobit_live_adapter import _credentials


class ToobitLiveAdapterCredentialTests(unittest.TestCase):
    def test_credentials_preserve_valid_key_characters(self):
        with patch.dict(os.environ, {
            "TOOBIT_API_KEY": "  tRnfV-123\\t\\r\\n\\v\\f ",
            "TOOBIT_API_SECRET": "  sEcRet-456\\t\\r\\n\\v\\f ",
        }, clear=False):
            key, secret = _credentials()
        self.assertEqual(key, "tRnfV-123")
        self.assertEqual(secret, "sEcRet-456")


if __name__ == "__main__":
    unittest.main()
