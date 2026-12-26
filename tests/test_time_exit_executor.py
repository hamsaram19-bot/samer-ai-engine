from __future__ import annotations

from pathlib import Path

import unittest

from app.time_exit_executor import ToobitTimeExitExecutor
from app.time_exit_ledger import SQLiteTimeExitLedger


NOW = 1_800_000_000_000
CANDIDATE = {
    "status": "MAPPED", "trade_history_verified": True, "lifecycle_verified": True,
    "symbol": "BTC-SWAP-USDT", "position_side": "LONG",
    "position_key": "entry-123", "entry_exchange_order_id": "123",
    "first_open_time_ms": NOW - 6 * 60 * 60 * 1000,
    "exchange_contracts": "2", "available_contracts": "2",
    "protection": {"stop_loss_order_id": "501", "take_profit_order_id": "502"},
}


class FakeToobit:
    def __init__(self, *, final_position="0", submitted_status="FILLED", executed="2"):
        self.position = "2"
        self.final_position = final_position
        self.submitted_status = submitted_status
        self.executed = executed
        self.cancelled = []
        self.closed = []
        self.algos = [
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "501"},
            {"symbol": "BTC-SWAP-USDT", "positionSide": "LONG", "status": "ORDER_NEW", "orderId": "502"},
        ]

    async def get_positions(self, *, symbol, side):
        return {"data": [{
            "symbol": symbol, "side": side,
            "position": self.position, "available": self.position,
        }]}

    async def list_open_algo_orders(self, *, symbol):
        return {"data": list(self.algos)}

    async def create_close_order_v1(self, **kwargs):
        self.closed.append(kwargs)
        self.position = self.final_position
        return {"data": {
            "orderId": "9001", "status": self.submitted_status,
            "executedQty": self.executed,
        }}

    async def cancel_close_order_v1(self, **kwargs):
        self.cancelled.append(kwargs)
        return {"data": {"status": "CANCELED"}}

    async def get_close_order_v1(self, **kwargs):
        return {"data": {
            "orderId": "9001", "status": "CANCELED",
            "executedQty": self.executed,
        }}

    async def cancel_algo_order_v2(self, *, order_id):
        self.algos = [row for row in self.algos if row["orderId"] != order_id]
        return {"data": {"orderId": order_id, "status": "CANCELED"}}


class TimeExitExecutorTests(unittest.IsolatedAsyncioTestCase):
    def make_ledger(self):
        return SQLiteTimeExitLedger(str(self.tmp_path / "time-exit.sqlite3"))
    async def asyncSetUp(self):
        import tempfile
        self.temp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.temp_dir.name)

    async def asyncTearDown(self):
        self.temp_dir.cleanup()


@pytest.mark.asyncio
async def test_full_close_is_verified_only_after_flat_and_tpsl_cleanup(self):
    client = FakeToobit()
    ledger = self.make_ledger()
    result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(
        CANDIDATE, now_ms=NOW
    )
    assert result["state"] == "VERIFIED"
    assert len(client.closed) == 1
    assert {row["orderId"] for row in client.algos} == set()
    assert ledger.get("entry-123")["state"] == "VERIFIED"


@pytest.mark.asyncio
async def test_partial_close_cancels_remainder_and_preserves_protection(self):
    client = FakeToobit(final_position="1", submitted_status="PARTIALLY_FILLED", executed="1")
    ledger = make_ledger(self.tmp_path)
    result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(
        CANDIDATE, now_ms=NOW
    )
    assert result["state"] == "PARTIAL_RECOVERY_REQUIRED"
    assert result["remaining_quantity"] == "1"
    assert result["protection_preserved"] is True
    assert len(client.cancelled) == 1
    assert len(client.algos) == 2
    assert ledger.get("entry-123")["state"] == "PARTIALLY_FILLED"


@pytest.mark.asyncio
async def test_unverified_ownership_never_submits(self):
    client = FakeToobit()
    candidate = {**CANDIDATE, "trade_history_verified": False}
    result = await ToobitTimeExitExecutor(client=client, ledger=make_ledger(tmp_path)).execute(
        candidate, now_ms=NOW
    )
    assert result["state"] == "BLOCKED"
    assert not client.closed


@pytest.mark.asyncio
async def test_position_not_fully_available_never_submits(self):
    class LockedPosition(FakeToobit):
        async def get_positions(self, *, symbol, side):
            return {"data": [{"symbol": symbol, "side": side, "position": "2", "available": "1"}]}
    client = LockedPosition()
    with self.assertRaisesRegex(RuntimeError, "quantity_mismatch_or_not_fully_available"):
        await ToobitTimeExitExecutor(client=client, ledger=make_ledger(tmp_path)).execute(
            CANDIDATE, now_ms=NOW
        )
    assert not client.closed


@pytest.mark.asyncio
async def test_unknown_protection_order_blocks_close(self):
    client = FakeToobit()
    client.algos.append({
        "symbol": "BTC-SWAP-USDT", "positionSide": "LONG",
        "status": "ORDER_NEW", "orderId": "999",
    })
    with self.assertRaisesRegex(RuntimeError, "protection_set_not_exactly_verified"):
        await ToobitTimeExitExecutor(client=client, ledger=make_ledger(tmp_path)).execute(
            CANDIDATE, now_ms=NOW
        )
    assert not client.closed


@pytest.mark.asyncio
async def test_existing_intent_is_never_resubmitted(self):
    client = FakeToobit()
    ledger = make_ledger(tmp_path)
    ledger.register_submission(
        position_key="entry-123", symbol="BTC-SWAP-USDT", position_side="LONG",
        entry_exchange_order_id="123", policy_version="samer-toobit-owned-time-exit-6h-v1",
        client_order_id="SAMER6Hexisting", requested_quantity="2",
    )
    result = await ToobitTimeExitExecutor(client=client, ledger=ledger).execute(
        CANDIDATE, now_ms=NOW
    )
    assert result["reason"] == "existing_intent_no_resubmit"
    assert not client.closed
