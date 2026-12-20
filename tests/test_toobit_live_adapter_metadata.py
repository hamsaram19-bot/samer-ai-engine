import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from app.toobit_live_adapter import (
    _get_meta,
    _save_meta,
    _save_verified_protection_ids,
    _replace_verified_protection_ids,
    _replace_one_verified_protection_id,
)
from app.toobit_tpsl_lifecycle import ProtectionVerificationError


class VerifiedProtectionMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "orders.sqlite")
        _save_meta(
            self.db_path, "entry-123", "LONG", "90", "MARK_PRICE",
            "SELL", "120", "MARK_PRICE",
        )
        self.stop = {
            "order_id": "sl-101",
            "stop_client_order_id": "sl-client-101",
        }
        self.take_profit = {
            "order_id": "tp-202",
            "take_profit_client_order_id": "tp-client-202",
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_verified_exchange_ids_and_quantity_persist(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-101")
        self.assertEqual(meta["stop_loss_client_order_id"], "sl-client-101")
        self.assertEqual(meta["take_profit_order_id"], "tp-202")
        self.assertEqual(meta["take_profit_client_order_id"], "tp-client-202")
        self.assertEqual(meta["protected_quantity"], "0.4")

    def test_missing_exchange_identity_is_rejected(self):
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_incomplete"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123",
                stop={"order_id": "sl-101"},
                take_profit=self.take_profit,
                protected_quantity=Decimal("0.4"),
            )

    def test_identity_collision_is_rejected(self):
        duplicate = {
            "order_id": "sl-101",
            "take_profit_client_order_id": "sl-client-101",
        }
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_collision"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123", stop=self.stop,
                take_profit=duplicate, protected_quantity=Decimal("0.4"),
            )

    def test_existing_exchange_identity_cannot_silently_change(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        changed_stop = {**self.stop, "order_id": "sl-replacement"}
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_changed"
        ):
            _save_verified_protection_ids(
                self.db_path, "entry-123", stop=changed_stop,
                take_profit=self.take_profit, protected_quantity=Decimal("0.7"),
            )

    def test_amended_ids_replace_previous_ids_only_with_compare_and_swap(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        replacement_stop = {
            "order_id": "sl-301",
            "stop_client_order_id": "sl-client-301",
        }
        replacement_tp = {
            "order_id": "tp-402",
            "take_profit_client_order_id": "tp-client-402",
        }
        _replace_verified_protection_ids(
            self.db_path, "entry-123",
            expected_stop_order_id="sl-101",
            expected_stop_client_order_id="sl-client-101",
            expected_take_profit_order_id="tp-202",
            expected_take_profit_client_order_id="tp-client-202",
            stop=replacement_stop, take_profit=replacement_tp,
            protected_quantity=Decimal("0.7"),
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-301")
        self.assertEqual(meta["take_profit_order_id"], "tp-402")
        self.assertEqual(meta["protected_quantity"], "0.7")

    def test_each_amended_leg_identity_can_be_persisted_before_the_other_leg(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        _replace_one_verified_protection_id(
            self.db_path, "entry-123", leg="STOP_LOSS",
            expected_order_id="sl-101",
            expected_client_order_id="sl-client-101",
            replacement={
                "order_id": "sl-301",
                "stop_client_order_id": "sl-client-301",
            },
        )
        meta = _get_meta(self.db_path, "entry-123")
        self.assertEqual(meta["stop_loss_order_id"], "sl-301")
        self.assertEqual(meta["take_profit_order_id"], "tp-202")
        self.assertEqual(meta["protected_quantity"], "0.4")

    def test_one_leg_amendment_compare_and_swap_rejects_stale_id(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_stale"
        ):
            _replace_one_verified_protection_id(
                self.db_path, "entry-123", leg="TAKE_PROFIT",
                expected_order_id="wrong-tp",
                expected_client_order_id="tp-client-202",
                replacement={
                    "order_id": "tp-402",
                    "take_profit_client_order_id": "tp-client-402",
                },
            )

    def test_amended_ids_reject_stale_expected_identity(self):
        _save_verified_protection_ids(
            self.db_path, "entry-123", stop=self.stop,
            take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
        )
        with self.assertRaisesRegex(
            ProtectionVerificationError, "identity_stale"
        ):
            _replace_verified_protection_ids(
                self.db_path, "entry-123",
                expected_stop_order_id="old-stop",
                expected_stop_client_order_id="sl-client-101",
                expected_take_profit_order_id="tp-202",
                expected_take_profit_client_order_id="tp-client-202",
                stop={"order_id": "sl-301", "stop_client_order_id": "sl-client-301"},
                take_profit={"order_id": "tp-402", "take_profit_client_order_id": "tp-client-402"},
                protected_quantity=Decimal("0.7"),
            )

    def test_missing_entry_metadata_is_rejected(self):
        with self.assertRaisesRegex(
            ProtectionVerificationError, "metadata_missing"
        ):
            _save_verified_protection_ids(
                self.db_path, "unknown-entry", stop=self.stop,
                take_profit=self.take_profit, protected_quantity=Decimal("0.4"),
            )


if __name__ == "__main__":
    unittest.main()
