import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app.toobit_spot_inventory import (
    SQLiteSpotInventory, SpotInsufficientAvailableBalance, SpotInventoryError,
    SpotReservationConflict,
)


class SpotInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "spot.sqlite3")
        self.inventory = SQLiteSpotInventory(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def reserve(self, **kw):
        args = dict(reservation_key="r1", client_order_id="o1", asset="USDT",
                    amount="60", exchange_available="100",
                    observed_at=datetime.now(timezone.utc).isoformat())
        args.update(kw)
        return self.inventory.reserve(**args)

    def test_reservation_is_durable_and_idempotent(self):
        first = self.reserve()
        again = SQLiteSpotInventory(self.path).reserve(
            reservation_key="r1", client_order_id="o1", asset="USDT",
            amount="60", exchange_available="100",
            observed_at=datetime.now(timezone.utc).isoformat())
        self.assertEqual(first, again)
        self.assertEqual(SQLiteSpotInventory(self.path).reserved_amount("USDT"), 60)

    def test_prevents_oversubscription_across_orders(self):
        self.reserve()
        with self.assertRaises(SpotInsufficientAvailableBalance):
            self.reserve(reservation_key="r2", client_order_id="o2", amount="50")

    def test_assets_are_isolated(self):
        self.reserve()
        self.reserve(reservation_key="r2", client_order_id="o2", asset="BTC",
                     amount="0.5", exchange_available="1")
        self.assertEqual(self.inventory.reserved_amount("USDT"), 60)
        self.assertEqual(self.inventory.reserved_amount("BTC"), .5)

    def test_stale_balance_fails_closed(self):
        with self.assertRaisesRegex(SpotInventoryError, "stale"):
            self.reserve(observed_at="2020-01-01T00:00:00+00:00")

    def test_naive_timestamp_fails_closed(self):
        with self.assertRaisesRegex(SpotInventoryError, "timezone"):
            self.reserve(observed_at="2026-12-25T00:00:00")

    def test_payload_reuse_is_rejected(self):
        self.reserve()
        with self.assertRaises(SpotReservationConflict):
            self.reserve(amount="55")

    def test_unknown_reservation_stays_reserved_until_reconciled(self):
        self.reserve()
        self.inventory.transition("r1", "SUBMITTED")
        self.inventory.transition("r1", "UNKNOWN")
        self.assertEqual(self.inventory.reserved_amount("USDT"), 60)
        with self.assertRaises(SpotReservationConflict):
            self.inventory.transition("r1", "RESERVED")

    def test_release_requires_exchange_evidence_and_is_audited(self):
        self.reserve()
        with self.assertRaises(SpotReservationConflict):
            self.inventory.transition("r1", "RELEASED")
        self.inventory.transition("r1", "RELEASED", exchange_evidence_id="exchange-order-not-found")
        self.assertEqual(self.inventory.reserved_amount("USDT"), 0)
        self.assertEqual(self.inventory.audit("r1")[0]["exchange_evidence_id"], "exchange-order-not-found")
        with self.assertRaises(SpotReservationConflict):
            self.inventory.transition("r1", "SUBMITTED")

    def test_consumed_requires_fill_evidence(self):
        self.reserve()
        self.inventory.transition("r1", "SUBMITTED")
        with self.assertRaises(SpotReservationConflict):
            self.inventory.transition("r1", "CONSUMED")
        self.inventory.transition("r1", "CONSUMED", exchange_evidence_id="trade-fill-123")
        self.assertEqual(self.inventory.reserved_amount("USDT"), 0)


if __name__ == "__main__":
    unittest.main()
