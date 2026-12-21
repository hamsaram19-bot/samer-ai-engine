import os
import tempfile
import unittest
from unittest.mock import patch

from app import persistence


class SQLitePersistenceTests(unittest.TestCase):
    def test_round_trip_paper_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "samer.sqlite3")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": path}, clear=False):
                payload = {"balance": 123.45, "positions": {}, "enabled": False}
                persistence.save_paper_state(payload)
                self.assertEqual(persistence.load_paper_state(), payload)

    def test_no_database_configured_is_explicitly_disabled(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": ""}, clear=True):
            self.assertFalse(persistence.sqlite_enabled())
            self.assertIsNone(persistence.load_paper_state())

    def test_railway_volume_mount_is_default_database_location(self):
        with patch.dict(os.environ, {"RAILWAY_VOLUME_MOUNT_PATH": "/data"}, clear=True):
            self.assertEqual(persistence.database_path(), persistence.Path("/data/samer.sqlite3"))
            self.assertTrue(persistence.sqlite_enabled())

    def test_explicit_sqlite_path_overrides_railway_volume_default(self):
        with patch.dict(os.environ, {
            "SAMER_SQLITE_PATH": "/custom/db.sqlite3",
            "RAILWAY_VOLUME_MOUNT_PATH": "/data",
        }, clear=True):
            self.assertEqual(persistence.database_path(), persistence.Path("/custom/db.sqlite3"))


    def test_volume_round_trip_uses_temporary_file_and_cleans_it(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.sqlite3")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}, clear=True):
                result = persistence.verify_volume_round_trip()
                self.assertEqual(result, {
                    "configured": True, "writable": True, "round_trip": True, "cleaned": True
                })
                self.assertEqual(os.listdir(directory), ["samer.sqlite3"] if os.path.exists(database) else [])
                self.assertFalse(os.path.exists(database))

    def test_volume_round_trip_reports_missing_configuration(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": ""}, clear=True):
            self.assertEqual(persistence.verify_volume_round_trip(), {
                "configured": False, "writable": False, "round_trip": False, "cleaned": True
            })

    def test_volume_restart_marker_survives_reopen_and_is_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.sqlite3")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}, clear=True):
                marker_id = persistence.create_volume_restart_marker()
                self.assertEqual(len(marker_id), 32)
                self.assertTrue(persistence.verify_volume_restart_marker(marker_id))
                self.assertFalse(persistence.verify_volume_restart_marker("0" * 32))
                self.assertTrue(persistence.cleanup_volume_restart_marker(marker_id))
                self.assertFalse(persistence.verify_volume_restart_marker(marker_id))
                self.assertFalse(os.path.exists(os.path.join(directory, ".samer-volume-restart-marker.json")))

    def test_volume_restart_marker_can_be_verified_and_cleaned_without_returning_id(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.sqlite3")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}, clear=True):
                persistence.create_volume_restart_marker()
                self.assertTrue(persistence.verify_volume_restart_marker())
                self.assertTrue(persistence.cleanup_volume_restart_marker())
                self.assertFalse(persistence.verify_volume_restart_marker())

    def test_volume_restart_marker_requires_configured_storage(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": ""}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "not_configured"):
                persistence.create_volume_restart_marker()
            self.assertFalse(persistence.verify_volume_restart_marker("0" * 32))
            self.assertFalse(persistence.cleanup_volume_restart_marker("0" * 32))

    def test_oi_history_round_trip_is_separate_from_paper_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "samer.sqlite3")
            history = {
                "BTC-SWAP-USDT": [
                    {"time_ms": 1_800_000_000_000, "open_interest": 100.5, "price": 50000.0},
                    {"time_ms": 1_800_000_900_000, "open_interest": 101.5, "price": 50100.0},
                ],
                "ETH-SWAP-USDT": [
                    {"time_ms": 1_800_000_000_000, "open_interest": 200.0, "price": 3000.0},
                ],
            }
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": path}, clear=True):
                paper_state = {"balance": 123.45, "positions": {}, "trades": []}
                persistence.save_paper_state(paper_state)
                self.assertEqual(persistence.save_oi_history(history), 2)
                self.assertEqual(persistence.load_oi_history(), history)
                self.assertEqual(persistence.load_paper_state(), paper_state)

    def test_oi_history_selective_update_and_stale_symbol_pruning(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "samer.sqlite3")
            first = {
                "BTC-SWAP-USDT": [
                    {"time_ms": 1000, "open_interest": 10.0, "price": 100.0},
                ],
                "ETH-SWAP-USDT": [
                    {"time_ms": 1000, "open_interest": 20.0, "price": 200.0},
                ],
            }
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": path}, clear=True):
                persistence.save_oi_history(first)
                updated = {
                    "BTC-SWAP-USDT": [
                        {"time_ms": 2000, "open_interest": 11.0, "price": 101.0},
                    ],
                }
                self.assertEqual(
                    persistence.save_oi_history(updated, symbols=["BTC-SWAP-USDT"]), 1
                )
                self.assertEqual(persistence.load_oi_history(), updated)

    def test_oi_history_rejects_invalid_or_unbounded_samples(self):
        invalid = {
            "BTC-SWAP-USDT": [
                {"time_ms": 1000, "open_interest": float("nan"), "price": 100.0},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {
                "SAMER_SQLITE_PATH": os.path.join(directory, "samer.sqlite3")
            }, clear=True):
                with self.assertRaisesRegex(ValueError, "invalid_oi_history_open_interest"):
                    persistence.save_oi_history(invalid)
                with self.assertRaisesRegex(ValueError, "invalid_oi_history_symbol"):
                    persistence.save_oi_history({
                        "BTC": [{"time_ms": 1000, "open_interest": 1.0, "price": 1.0}]
                    })

    def test_oi_history_no_database_configuration_is_explicitly_disabled(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": ""}, clear=True):
            self.assertEqual(persistence.load_oi_history(), {})
            self.assertEqual(
                persistence.save_oi_history({
                    "BTC-SWAP-USDT": [
                        {"time_ms": 1000, "open_interest": 1.0, "price": 1.0}
                    ]
                }),
                0,
            )

    def test_oi_history_load_skips_corrupt_symbol_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "samer.sqlite3")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": path}, clear=True):
                conn = persistence._connect()
                with conn:
                    conn.execute(
                        """CREATE TABLE samer_oi_history (
                            symbol TEXT PRIMARY KEY, samples_json TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )"""
                    )
                    conn.execute(
                        "INSERT INTO samer_oi_history VALUES (?, ?, ?)",
                        ("BTC-SWAP-USDT", "{not-json", "now"),
                    )
                conn.close()
                self.assertEqual(persistence.load_oi_history(), {})

    def test_push_subscriptions_are_deduplicated_and_removable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "samer.sqlite3")
            subscription = {
                "endpoint": "https://push.example.test/subscription/1",
                "keys": {"p256dh": "A" * 24, "auth": "B" * 16},
            }
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": path}, clear=False):
                self.assertEqual(persistence.save_push_subscription(subscription), 1)
                self.assertEqual(persistence.save_push_subscription(subscription), 1)
                self.assertEqual(persistence.list_push_subscriptions(), [subscription])
                self.assertTrue(persistence.delete_push_subscription(subscription["endpoint"]))
                self.assertEqual(persistence.list_push_subscriptions(), [])

    def test_rejects_non_https_push_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": os.path.join(directory, "db.sqlite3")}, clear=False):
                with self.assertRaisesRegex(ValueError, "invalid_push_endpoint"):
                    persistence.save_push_subscription({
                        "endpoint": "http://example.test",
                        "keys": {"p256dh": "A" * 24, "auth": "B" * 16},
                    })


if __name__ == "__main__":
    unittest.main()
