"""Read-only public Toobit USDT-M contract trading-rule lookup."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

import httpx
from fastapi import APIRouter, HTTPException

TOOBIT_BASE = "https://api.toobit.com"
SYMBOL_RE = re.compile(r"^[A-Z0-9]+-SWAP-USDT$")
router = APIRouter()


class ContractSpecError(ValueError):
    pass


def _positive_decimal(value: object, field: str, *, allow_zero: bool = False) -> str:
    if isinstance(value, bool) or value is None:
        raise ContractSpecError(f"invalid_{field}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ContractSpecError(f"invalid_{field}") from None
    if not number.is_finite() or number < 0 or (number == 0 and not allow_zero):
        raise ContractSpecError(f"invalid_{field}")
    return format(number.normalize(), "f")


def parse_contract_spec(payload: object, symbol: str) -> dict[str, object]:
    """Extract only documented trading rules; quantities keep their documented units."""
    if not isinstance(payload, dict):
        raise ContractSpecError("invalid_exchange_info")
    contracts = payload.get("contracts")
    if not isinstance(contracts, list):
        raise ContractSpecError("invalid_contract_list")
    matches = [row for row in contracts if isinstance(row, dict) and str(row.get("symbol", "")).upper() == symbol]
    if len(matches) != 1:
        raise ContractSpecError("contract_not_found_or_ambiguous")
    row = matches[0]
    status = str(row.get("status") or "").upper()
    if status not in {"TRADING", "ONLINE", "API_TRADE_FORBIDDEN", "OPEN_FORBIDDEN", "CLOSE_FORBIDDEN", "OFFLINE"}:
        raise ContractSpecError("invalid_contract_status")
    if row.get("inverse") is not False:
        raise ContractSpecError("unsupported_inverse_contract")
    multiplier = _positive_decimal(row.get("contractMultiplier"), "contract_multiplier")
    precision = _positive_decimal(row.get("minTradePrecision"), "min_trade_precision")
    filters = row.get("filters")
    if not isinstance(filters, list):
        raise ContractSpecError("invalid_contract_filters")
    by_type: dict[str, dict[str, object]] = {}
    for item in filters:
        if not isinstance(item, dict):
            raise ContractSpecError("invalid_filter_row")
        kind = str(item.get("filterType") or "").upper()
        if kind in {"LOT_SIZE", "MIN_NOTIONAL", "PRICE_FILTER"}:
            if kind in by_type:
                raise ContractSpecError("duplicate_contract_filter")
            by_type[kind] = item
    lot = by_type.get("LOT_SIZE")
    price = by_type.get("PRICE_FILTER")
    notional = by_type.get("MIN_NOTIONAL")
    if not isinstance(lot, dict) or not isinstance(price, dict) or not isinstance(notional, dict):
        raise ContractSpecError("required_contract_filter_missing")
    result: dict[str, object] = {
        "symbol": symbol,
        "status": status,
        "underlying": str(row.get("underlying") or ""),
        "quote_asset": str(row.get("quoteAsset") or ""),
        "contract_multiplier": multiplier,
        "quantity_precision_step": precision,
        "quantity_unit": "contracts",
        "lot_size_unit": "underlying_asset",
        "min_qty_underlying": _positive_decimal(lot.get("minQty"), "min_qty"),
        "max_qty_underlying": _positive_decimal(lot.get("maxQty"), "max_qty"),
        "step_size_underlying": _positive_decimal(lot.get("stepSize"), "step_size"),
        "tick_size_price": _positive_decimal(price.get("tickSize"), "tick_size"),
        "min_notional_usdt": _positive_decimal(notional.get("minNotional"), "min_notional", allow_zero=True),
        "can_open": status in {"TRADING", "CLOSE_FORBIDDEN"},
        "can_close": status in {"TRADING", "OPEN_FORBIDDEN"},
        "inverse": bool(row.get("inverse", False)),
        "categories": row.get("categories", []) if isinstance(row.get("categories", []), list) else [],
    }
    return result


@router.get("/api/market/contracts/{symbol}")
async def toobit_contract_rules(symbol: str):
    normalized = str(symbol or "").strip().upper()
    if not SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="Invalid Toobit USDT-M futures symbol")
    try:
        async with httpx.AsyncClient(base_url=TOOBIT_BASE, timeout=httpx.Timeout(12.0, connect=5.0)) as client:
            response = await client.get("/api/v1/exchangeInfo")
            response.raise_for_status()
            payload = response.json()
        spec = parse_contract_spec(payload, normalized)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail="Toobit exchange information request failed") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Unable to read Toobit contract rules") from exc
    return {
        "status": "connected",
        "mode": "PUBLIC_READ_ONLY_CONTRACT_RULES",
        "source": "Toobit GET /api/v1/exchangeInfo",
        "specification": spec,
    }
