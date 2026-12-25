import tempfile, unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from app.toobit_spot_inventory import SQLiteSpotInventory, SpotInventoryError, SpotReservationConflict

class SpotInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.inv=SQLiteSpotInventory(str(Path(self.tmp.name)/"spot.db"))
        self.now=datetime.now(timezone.utc).isoformat()
    def tearDown(self): self.tmp.cleanup()
    def reserve(self,key="r1",client="c1",asset="USDT",amount="60",available="100",when=None):
        return self.inv.reserve(reservation_key=key,client_order_id=client,asset=asset,amount=amount,
            available_balance=available,observed_at=when or self.now,exchange_evidence_id="balance-snapshot-1")
    def test_reservation_locks_asset_balance(self):
        self.reserve()
        with self.assertRaisesRegex(SpotReservationConflict,"insufficient_unreserved"):
            self.reserve("r2","c2",amount="50")
    def test_unknown_reservation_stays_locked(self):
        self.reserve()
        self.inv.transition("r1","SUBMITTED",exchange_evidence_id="submit-ack")
        self.inv.transition("r1","UNKNOWN",exchange_evidence_id="timeout")
        with self.assertRaises(SpotReservationConflict): self.reserve("r2","c2",amount="50")
    def test_release_requires_exchange_evidence(self):
        self.reserve()
        with self.assertRaisesRegex(SpotInventoryError,"evidence_required"):
            self.inv.transition("r1","RELEASED",exchange_evidence_id="")
        released=self.inv.transition("r1","RELEASED",exchange_evidence_id="exchange-cancel-confirmed")
        self.assertEqual(released["state"],"RELEASED")
    def test_stale_snapshot_rejected(self):
        old=(datetime.now(timezone.utc)-timedelta(seconds=90)).isoformat()
        with self.assertRaisesRegex(SpotInventoryError,"stale_or_future"):
            self.reserve(when=old)
    def test_naive_timestamp_rejected(self):
        with self.assertRaisesRegex(SpotInventoryError,"timezone_aware"):
            self.reserve(when="2026-12-25T00:00:00")
    def test_idempotent_reservation(self):
        first=self.reserve(); again=self.reserve()
        self.assertEqual(first["reservation_key"],again["reservation_key"])
    def test_changed_payload_on_same_key_rejected(self):
        self.reserve()
        with self.assertRaises(SpotReservationConflict):
            self.reserve(amount="61")
    def test_asset_isolation(self):
        self.reserve()
        row=self.reserve("r2","c2",asset="BTC",amount="0.5",available="1")
        self.assertEqual(row["asset"],"BTC")

if __name__=="__main__": unittest.main()
