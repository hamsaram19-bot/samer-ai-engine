import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app.toobit_atr_protection import (
    _PROTECTION_LEASE_NAME,
    _PROTECTION_LEASE_SECONDS,
    _PROTECTION_LEASE_STALE_SECONDS,
    _acquire_protection_lease,
    _protection_db_connect,
    _protection_repair_state,
)


class ToobitProtectionLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "samer.db")
        self.env_patch = patch.dict(os.environ, {"SAMER_SQLITE_PATH": self.db_path})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def _insert_lease(self, expires_at):
        db = _protection_db_connect()
        try:
            db.execute(
                "INSERT OR REPLACE INTO samer_protection_leases(lease_name, owner, expires_at) VALUES(?, ?, ?)",
                (_PROTECTION_LEASE_NAME, "old-owner", expires_at),
            )
        finally:
            db.close()

    def test_active_lease_is_not_stolen(self):
        now = time.time()
        self._insert_lease(now + _PROTECTION_LEASE_SECONDS - 1)
        self.assertFalse(_acquire_protection_lease("new-owner"))

    def test_stale_lease_is_reclaimed_after_heartbeat_grace(self):
        now = time.time()
        stale_expiry = now + _PROTECTION_LEASE_SECONDS - _PROTECTION_LEASE_STALE_SECONDS - 1
        self._insert_lease(stale_expiry)
        self.assertTrue(_acquire_protection_lease("new-owner"))
        db = _protection_db_connect()
        try:
            row = db.execute(
                "SELECT owner FROM samer_protection_leases WHERE lease_name=?",
                (_PROTECTION_LEASE_NAME,),
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(row[0], "new-owner")

    def test_repair_state_reports_lease_and_intent_counts_without_owner(self):
        now = time.time()
        self._insert_lease(now + _PROTECTION_LEASE_SECONDS)
        db = _protection_db_connect()
        try:
            db.execute(
                "INSERT INTO samer_protection_intents(intent_key,state,created_at,updated_at,detail) VALUES(?,?,?,?,?)",
                ("BTC-SWAP-USDT|LONG|1", "VERIFIED", now, now, "verified"),
            )
            db.execute(
                "INSERT INTO samer_protection_intents(intent_key,state,created_at,updated_at,detail) VALUES(?,?,?,?,?)",
                ("ETH-SWAP-USDT|SHORT|2", "SUBMITTING", now - 60, now - 60, None),
            )
        finally:
            db.close()
        state = _protection_repair_state()
        self.assertTrue(state["lease_active"])
        self.assertFalse(state["lease_stale_by_heartbeat"])
        self.assertEqual(state["intent_counts"], {"VERIFIED": 1, "SUBMITTING": 1})
        self.assertEqual(state["unresolved_intent_count"], 1)
        self.assertNotIn("owner", state)


if __name__ == "__main__":
    unittest.main()
