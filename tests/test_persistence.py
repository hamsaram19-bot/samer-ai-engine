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
