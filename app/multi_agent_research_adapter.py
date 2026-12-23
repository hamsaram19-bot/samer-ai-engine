"""Safe conversion of live Toobit read-only data into research inputs."""
from __future__ import annotations

import math
from typing import Any


def orderbook_metrics(payload: Any, *, now_ms: int, max_age_ms: int = 30_000) -> tuple[float | None, float | None]:
    """Return (spread_bps, top-10 quantity imbalance) only from a fresh valid book."""
    if not isinstance(payload, dict) or not isinstance(payload.get("b"), list) or not isinstance(payload.get("a"), list):
        return None, None
    stamp = payload.get("t")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None, None
    age = now_ms - int(stamp)
    if age < -5_000 or age > max_age_ms:
        return None, None

    def levels(rows: list[Any]) -> list[tuple[float, float]]:
        result = []
        for row in rows[:10]:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                return []
            try:
                price, quantity = float(row[0]), float(row[1])
            except (TypeError, ValueError, OverflowError):
                return []
            if not math.isfinite(price) or not math.isfinite(quantity) or price <= 0 or quantity <= 0:
                return []
            result.append((price, quantity))
        return result

    bids, asks = levels(payload["b"]), levels(payload["a"])
    if not bids or not asks:
        return None, None
    best_bid, best_ask = max(x[0] for x in bids), min(x[0] for x in asks)
    bid_qty, ask_qty = sum(x[1] for x in bids), sum(x[1] for x in asks)
    if best_bid <= 0 or best_ask <= best_bid or bid_qty <= 0 or ask_qty <= 0:
        return None, None
    mid = (best_bid + best_ask) / 2
    spread_bps = (best_ask - best_bid) / mid * 10_000
    imbalance = (bid_qty - ask_qty) / (bid_qty + ask_qty)
    if not math.isfinite(spread_bps) or not math.isfinite(imbalance):
        return None, None
    return spread_bps, max(-1.0, min(1.0, imbalance))


def funding_rate_value(payload: Any, futures_symbol: str) -> float | None:
    """Extract one unambiguous Toobit funding rate for the requested contract."""
    rows = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
    matches = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("symbol") or "").strip().upper() == futures_symbol.upper()
        and row.get("rate") is not None
    ]
    if len(matches) != 1:
        return None
    try:
        value = float(matches[0]["rate"])
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def open_interest_delta(sample: Any, *, minimum_gap_ms: int = 300_000,
                        maximum_gap_ms: int = 900_000) -> float | None:
    """Accept only a recent measured OI delta, never a guessed single-sample value."""
    if not isinstance(sample, dict):
        return None
    gap = sample.get("sample_gap_ms")
    value = sample.get("oi_change_pct")
    if isinstance(gap, bool) or not isinstance(gap, int) or not minimum_gap_ms <= gap <= maximum_gap_ms:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def configured_risk_fraction(raw: str | None) -> float | None:
    """Parse an explicitly configured fraction (0.01 means 1%); missing is not guessed."""
    if raw is None or not str(raw).strip():
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and 0 < value <= 1 else None
