import os
import tempfile
import unittest
from unittest.mock import patch

from app.live_execution import PreparedOrder
from app.order_ledger import SQLiteOrderLedger
from app.toobit_live_adapter import (
    _credentials, _reconcile, _is_definitive_insufficient_margin_rejection,
)


class ToobitLiveAdapterCredentialTests(unittest.TestCase):
    def test_explicit_toobit_balance_rejection_is_not_misclassified_as_ambiguous(self):
        rejected = Exception(
            "toobit_http_400:POST /api/v2/futures/order:-1131:Balance insufficient"
        )
        self.assertTrue(_is_definitive_insufficient_margin_rejection(rejected))
        self.assertTrue(_is_definitive_insufficient_margin_rejection(
            Exception("toobit_rejected_request:-1131:Balance insufficient")
        ))
        self.assertFalse(_is_definitive_insufficient_margin_rejection(
            Exception("toobit_submission_state_unknown:ConnectTimeout")
        ))

    def test_credentials_preserve_valid_key_characters(self):
        with patch.dict(os.environ, {
            "TOOBIT_LIVE_API_KEY": "  tRnfV-123\t\r\n\v\f ",
            "TOOBIT_LIVE_API_SECRET": "  sEcRet-456\t\r\n\v\f ",
        }, clear=False):
            key, secret = _credentials()
        self.assertEqual(key, "tRnfV-123")
        self.assertEqual(secret, "sEcRet-456")


class ToobitLiveAdapterReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_submission_is_reconciled_by_client_order_id(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = SQLiteOrderLedger(os.path.join(directory, "orders.db"))
            intent = PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="2", price=None, client_order_id="samer-reconcile-1",
            )
            ledger.register_submission(intent)
            ledger.mark_unknown(intent.client_order_id)

            class FakeClient:
                async def get_order(self, *, symbol, orig_client_order_id):
                    assert symbol == "BTC-SWAP-USDT"
                    assert orig_client_order_id == intent.client_order_id
                    return {"code": 200, "data": {
                        "symbol": "BTC-SWAP-USDT",
                        "clientOrderId": intent.client_order_id,
                        "orderId": "exchange-123",
                        "status": "PARTIALLY_FILLED",
                        "executedQty": "1",
                    }}

            result = await _reconcile(
                FakeClient(), ledger, os.path.join(directory, "orders.db"),
                intent.client_order_id, intent.symbol,
            )
            self.assertEqual(result["order_state"], "PARTIALLY_FILLED")
            self.assertEqual(result["exchange_order_id"], "exchange-123")
            self.assertEqual(result["executed_quantity"], "1")
            self.assertEqual(result["remaining_quantity"], "1")

    async def test_reconciliation_rejects_mismatched_exchange_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = SQLiteOrderLedger(os.path.join(directory, "orders.db"))
            intent = PreparedOrder(
                symbol="BTC-SWAP-USDT", side="BUY", order_type="MARKET",
                quantity="2", price=None, client_order_id="samer-reconcile-2",
            )
            ledger.register_submission(intent)
            ledger.mark_unknown(intent.client_order_id)

            class FakeClient:
                async def get_order(self, **kwargs):
                    return {"code": 200, "data": {
                        "symbol": "ETH-SWAP-USDT",
                        "clientOrderId": intent.client_order_id,
                        "orderId": "exchange-456",
                        "status": "NEW",
                        "executedQty": "0",
                    }}

            with self.assertRaises(Exception) as raised:
                await _reconcile(
                    FakeClient(), ledger, os.path.join(directory, "orders.db"),
                    intent.client_order_id, intent.symbol,
                )
            self.assertEqual(raised.exception.detail, "exchange_order_identity_mismatch")


if __name__ == "__main__":
    unittest.main()
