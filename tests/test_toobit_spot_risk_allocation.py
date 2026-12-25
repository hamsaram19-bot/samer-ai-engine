import unittest
from decimal import Decimal

from app.toobit_spot_worker import _allocate_candidate_risk


def candidate(symbol):
    return {
        "symbol": symbol, "eligible": True, "side": "BUY",
        "quantity": "1", "entry_reference": "100",
        "quote_notional": "100", "unit_risk_quote": "20",
        "_quantity_step": "0.01", "_minimum_notional": "5",
        "exchange_order_submitted": False,
    }


class SpotRiskAllocationTests(unittest.TestCase):
    def allocate(self, rows, *, existing="0", cap="5", multiplier="1"):
        return _allocate_candidate_risk(
            rows, equity=Decimal("1000"),
            existing_open_risk=Decimal(existing),
            max_portfolio_risk_pct=Decimal(cap),
            risk_multiplier=Decimal(multiplier),
        )

    def test_multiple_candidates_share_one_portfolio_budget(self):
        rows = self.allocate([candidate("BTCUSDT"), candidate("ETHUSDT"), candidate("SOLUSDT")])
        self.assertEqual([row["quantity"] for row in rows], ["1", "1", "0.5"])
        self.assertEqual(
            sum(Decimal(row["allocated_portfolio_risk_quote"]) for row in rows),
            Decimal("50.00"),
        )

    def test_existing_managed_open_risk_reduces_remaining_headroom(self):
        rows = self.allocate([candidate("BTCUSDT")], existing="40")
        self.assertEqual(rows[0]["quantity"], "0.5")
        self.assertEqual(Decimal(rows[0]["allocated_portfolio_risk_quote"]), Decimal("10.00"))

    def test_candidates_stop_when_shared_portfolio_budget_is_exhausted(self):
        rows = self.allocate([
            candidate("BTCUSDT"), candidate("ETHUSDT"),
            candidate("SOLUSDT"), candidate("XRPUSDT"),
        ])
        self.assertEqual(rows[2]["quantity"], "0.5")
        self.assertFalse(rows[3]["eligible"])
        self.assertEqual(rows[3]["reason"], "PORTFOLIO_RISK_CAP_REACHED")
        self.assertEqual(rows[3]["quantity"], "0")

    def test_risk_state_multiplier_is_applied_once(self):
        rows = self.allocate([candidate("BTCUSDT")], multiplier="0.5")
        self.assertEqual(rows[0]["quantity"], "0.50")
        self.assertEqual(Decimal(rows[0]["allocated_portfolio_risk_quote"]), Decimal("10.00"))

    def test_noneligible_candidates_do_not_consume_risk_budget(self):
        blocked = candidate("BTCUSDT")
        blocked.update({"eligible": False, "side": "NEUTRAL", "quantity": "0"})
        rows = self.allocate([blocked, candidate("ETHUSDT")])
        self.assertEqual(rows[1]["quantity"], "1")

    def test_early_rejected_symbol_needs_no_sizing_metadata(self):
        blocked = {"symbol": "BADUSDT", "eligible": False,
                   "side": "NEUTRAL", "reason": "SPOT_SYMBOL_NOT_TRADING"}
        rows = self.allocate([blocked, candidate("ETHUSDT")])
        self.assertEqual(rows[0]["reason"], "SPOT_SYMBOL_NOT_TRADING")
        self.assertEqual(rows[1]["quantity"], "1")


if __name__ == "__main__":
    unittest.main()
