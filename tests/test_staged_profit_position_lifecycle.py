from decimal import Decimal
import unittest

from app.toobit_live_adapter import _select_verified_lifecycle_entry

from app.staged_profit_position_lifecycle import (
    StagedPositionLifecycleError,
    resolve_staged_position_lifecycle,
)


def entry(*, client="entry-client-1", exchange="entry-exchange-1", qty="1.00",
          symbol="BTC-SWAP-USDT", side="LONG", protected="1.00"):
    return {
        "client_order_id": client,
        "exchange_order_id": exchange,
        "symbol": symbol,
        "position_side": side,
        "state": "FILLED",
        "executed_quantity": qty,
        "lifecycle_verified": True,
        "protection": {
            "stop_loss_order_id": "sl-1",
            "stop_loss_client_order_id": "sl-client-1",
            "take_profit_order_id": "tp-1",
            "take_profit_client_order_id": "tp-client-1",
            "stop_price": "90",
            "take_profit_price": "120",
            "protected_quantity": protected,
        },
    }


class StagedPositionLifecycleTests(unittest.TestCase):
    def test_local_identity_and_quantity_do_not_replace_authoritative_lifecycle_proof(self):
        unverified = entry()
        unverified["lifecycle_verified"] = False
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "entry_lifecycle_not_authoritatively_verified"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00", entry_orders=[unverified],
                stage_intents=[],
            )

    def test_selects_resolved_entry_not_first_historical_candidate(self):
        older = entry(client="older-client", exchange="older-exchange")
        older["funding_cashflow_usdt"] = "9.99"
        older["trade_reconciliation"] = {"opening_net_commission_usdt": "0.99"}
        current = entry(client="current-client", exchange="current-exchange")
        current["funding_cashflow_usdt"] = "-0.12"
        current["trade_reconciliation"] = {"opening_net_commission_usdt": "0.03"}
        lifecycle = {
            "client_order_id": "current-client",
            "exchange_order_id": "current-exchange",
        }
        selected = _select_verified_lifecycle_entry(lifecycle, [older, current])
        self.assertIs(selected, current)
        self.assertEqual(selected["funding_cashflow_usdt"], "-0.12")
        self.assertEqual(
            selected["trade_reconciliation"]["opening_net_commission_usdt"], "0.03"
        )

    def test_rejects_non_unique_resolved_entry_identity(self):
        duplicate = entry()
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "resolved_entry_identity_not_unique"
        ):
            _select_verified_lifecycle_entry(
                {"client_order_id": "entry-client-1", "exchange_order_id": "entry-exchange-1"},
                [duplicate, dict(duplicate)],
            )

    def test_resolves_exact_unique_entry_lifecycle(self):
        result = resolve_staged_position_lifecycle(
            symbol="btc-swap-usdt", position_side="long",
            exchange_contracts="1.00", entry_orders=[entry()],
            stage_intents=[],
        )
        self.assertEqual(
            result["position_key"],
            "toobit-entry:entry-client-1:entry-exchange-1",
        )
        self.assertEqual(result["expected_remaining_quantity"], "1.00")

    def test_verified_prior_stage_is_subtracted_from_remaining_quantity(self):
        result = resolve_staged_position_lifecycle(
            symbol="BTC-SWAP-USDT", position_side="LONG",
            exchange_contracts="0.75", entry_orders=[entry(protected="0.75")],
            stage_intents=[{
                "position_key": "toobit-entry:entry-client-1:entry-exchange-1",
                "state": "VERIFIED", "requested_quantity": "0.25",
                "executed_quantity": "0.25",
            }],
        )
        self.assertEqual(result["verified_staged_close_quantity"], "0.25")
        self.assertEqual(result["expected_remaining_quantity"], "0.75")

    def test_rejects_nonterminal_or_ambiguous_stage_intent(self):
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "staged_close_outcome_not_fully_verified"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00", entry_orders=[entry()],
                stage_intents=[{
                    "position_key": "toobit-entry:entry-client-1:entry-exchange-1",
                    "state": "AMBIGUOUS", "requested_quantity": "0.25",
                    "executed_quantity": "0",
                }],
            )

    def test_rejects_protection_quantity_drift(self):
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "remaining_position_protection_quantity_mismatch"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00", entry_orders=[entry(protected="0.90")],
                stage_intents=[],
            )

    def test_rejects_untracked_or_quantity_mismatched_position(self):
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "no_exact_bot_lifecycle_match"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="0.99", entry_orders=[entry()],
                stage_intents=[],
            )

    def test_unreconciled_entry_order_state_blocks_position_mapping(self):
        pending = entry(client="pending-client", exchange="pending-exchange")
        pending["state"] = "UNKNOWN"
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "entry_order_state_not_reconciled"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00", entry_orders=[entry(), pending],
                stage_intents=[],
            )

    def test_unresolved_historical_entry_makes_attribution_ambiguous(self):
        broken = entry(client="old-client", exchange="old-exchange")
        broken.pop("protection")
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "entry_protection_metadata_missing"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00", entry_orders=[entry(), broken],
                stage_intents=[],
            )

    def test_rejects_multiple_exact_entry_matches(self):
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "entry_lifecycle_match_ambiguous"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="1.00",
                entry_orders=[entry(), entry(client="entry-client-2", exchange="entry-exchange-2")],
                stage_intents=[],
            )

    def test_canceled_unfilled_entry_is_not_a_position_candidate(self):
        canceled = entry(client="canceled-client", exchange="canceled-exchange")
        canceled["state"] = "CANCELED"
        canceled["executed_quantity"] = "0"
        result = resolve_staged_position_lifecycle(
            symbol="BTC-SWAP-USDT", position_side="LONG",
            exchange_contracts="1.00", entry_orders=[canceled, entry()],
            stage_intents=[],
        )
        self.assertEqual(result["client_order_id"], "entry-client-1")

    def test_does_not_match_opposite_side_or_symbol(self):
        with self.assertRaises(StagedPositionLifecycleError):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="SHORT",
                exchange_contracts="1.00", entry_orders=[entry()],
                stage_intents=[],
            )

    def test_rejects_verified_stage_with_nonmatching_executed_quantity(self):
        with self.assertRaisesRegex(
            StagedPositionLifecycleError, "verified_stage_quantity_mismatch"
        ):
            resolve_staged_position_lifecycle(
                symbol="BTC-SWAP-USDT", position_side="LONG",
                exchange_contracts="0.75", entry_orders=[entry(protected="0.75")],
                stage_intents=[{
                    "position_key": "toobit-entry:entry-client-1:entry-exchange-1",
                    "state": "VERIFIED", "requested_quantity": "0.25",
                    "executed_quantity": "0.20",
                }],
            )


if __name__ == "__main__":
    unittest.main()
