import unittest

from app.toobit_contracts_readonly import ContractSpecError, parse_contract_spec


def sample(status="TRADING"):
    return {
        "contracts": [{
            "symbol": "BTC-SWAP-USDT",
            "status": status,
            "underlying": "BTC",
            "quoteAsset": "USDT",
            "contractMultiplier": "0.001",
            "minTradePrecision": "0.1",
            "inverse": False,
            "categories": ["Crypto"],
            "filters": [
                {"filterType": "LOT_SIZE", "minQty": "0.001", "maxQty": "100", "stepSize": "0.001"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                {"filterType": "MIN_NOTIONAL", "minNotional": "0"}
            ]
        }]
    }


class ToobitContractRulesTests(unittest.TestCase):
    def test_contract_rules_keep_units_explicit_and_expose_permissions(self):
        result = parse_contract_spec(sample(), "BTC-SWAP-USDT")
        self.assertEqual(result["contract_multiplier"], "0.001")
        self.assertEqual(result["min_qty_underlying"], "0.001")
        self.assertEqual(result["quantity_unit"], "contracts")
        self.assertEqual(result["quantity_precision_step"], "0.1")
        self.assertEqual(result["lot_size_unit"], "underlying_asset")
        self.assertIs(result["can_open"], True)
        self.assertIs(result["can_close"], True)

    def test_open_forbidden_contract_is_not_marked_openable(self):
        result = parse_contract_spec(sample("OPEN_FORBIDDEN"), "BTC-SWAP-USDT")
        self.assertIs(result["can_open"], False)
        self.assertIs(result["can_close"], True)

    def test_close_forbidden_contract_remains_openable_only(self):
        result = parse_contract_spec(sample("CLOSE_FORBIDDEN"), "BTC-SWAP-USDT")
        self.assertIs(result["can_open"], True)
        self.assertIs(result["can_close"], False)

    def test_missing_or_duplicate_required_filter_fails_closed(self):
        payload = sample()
        payload["contracts"][0]["filters"].pop()
        with self.assertRaises(ContractSpecError):
            parse_contract_spec(payload, "BTC-SWAP-USDT")

    def test_unknown_or_missing_contract_is_rejected(self):
        with self.assertRaises(ContractSpecError):
            parse_contract_spec({"contracts": []}, "BTC-SWAP-USDT")


if __name__ == "__main__":
    unittest.main()
