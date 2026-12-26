import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import persistence


class StorageFootprintTests(unittest.TestCase):
    def test_inventory_is_read_only_and_reports_database_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.sqlite3")
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE candle_archive (symbol TEXT, candle TEXT)")
                conn.executemany(
                    "INSERT INTO candle_archive VALUES (?, ?)",
                    [("BTC-SWAP-USDT", "x" * 200)] * 50,
                )
            before = os.path.getsize(database)
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}, clear=True):
                result = persistence.inspect_storage_footprint()
            self.assertTrue(result["configured"])
            self.assertTrue(result["sqlite"]["readable"])
            self.assertGreater(result["sqlite"]["page_count"], 0)
            self.assertEqual(result["database"]["size_bytes"], before)
            self.assertEqual(os.path.getsize(database), before)
            self.assertFalse(result["cleanup_performed"])
            if result["sqlite"]["dbstat_available"]:
                self.assertIn(
                    "candle_archive",
                    [item["name"] for item in result["sqlite"]["tables"]],
                )

    def test_inventory_reports_known_probe_files_without_removing_them(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "samer.sqlite3")
            probe = os.path.join(directory, ".samer-volume-check-leftover.sqlite3")
            with open(probe, "wb") as handle:
                handle.write(b"diagnostic")
            with patch.dict(os.environ, {"SAMER_SQLITE_PATH": database}, clear=True):
                result = persistence.inspect_storage_footprint()
            self.assertEqual(result["totals"]["diagnostic_probe_files"], 1)
            self.assertTrue(os.path.exists(probe))
            self.assertFalse(result["cleanup_performed"])

    def test_inventory_handles_unconfigured_storage(self):
        with patch.dict(os.environ, {"SAMER_SQLITE_PATH": ""}, clear=True):
            result = persistence.inspect_storage_footprint()
        self.assertFalse(result["configured"])
        self.assertFalse(result["sqlite"]["readable"])
        self.assertFalse(result["cleanup_performed"])


if __name__ == "__main__":
    unittest.main()
