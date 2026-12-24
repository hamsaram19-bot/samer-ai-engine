"""Conservative completeness checks for Toobit historical funding settlements."""
from __future__ import annotations

import math
import re
from typing import Any

_PERIOD = re.compile(r"^(\d+)([MHD])$", re.IGNORECASE)
_UNIT_MS = {"M": 60_000, "H": 3_600_000, "D": 86_400_000}


def assess_funding_history_coverage(
    candles: list[dict[str, Any]],
    funding_events: list[dict[str, Any]],
    *,
    boundary_tolerance_ms: int = 60_000,
) -> dict[str, Any]:
    """Verify that settlement events span a candle window without a missing interval."""
    if not isinstance(candles, list) or len(candles) < 2:
        return {"verified": False, "reason": "insufficient_candle_window", "events_in_window": 0}
    try:
        start_ms = int(candles[0]["time"])
        end_ms = int(candles[-1]["time"]) + 900_000
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"verified": False, "reason": "invalid_candle_window", "events_in_window": 0}
    if start_ms <= 0 or end_ms <= start_ms:
        return {"verified": False, "reason": "invalid_candle_window", "events_in_window": 0}
    if isinstance(boundary_tolerance_ms, bool) or not isinstance(boundary_tolerance_ms, int) or boundary_tolerance_ms < 0:
        return {"verified": False, "reason": "invalid_boundary_tolerance", "events_in_window": 0}

    normalized: dict[int, tuple[float, str]] = {}
    for event in funding_events if isinstance(funding_events, list) else []:
        if not isinstance(event, dict):
            continue
        try:
            stamp = int(event["time"])
            rate = float(event["rate"])
            period = str(event["period"]).strip().upper()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if stamp <= 0 or not math.isfinite(rate):
            continue
        normalized[stamp] = (rate, period)

    in_window = [(stamp, *normalized[stamp]) for stamp in sorted(normalized) if start_ms <= stamp <= end_ms]
    if len(in_window) < 2:
        return {
            "verified": False, "reason": "insufficient_settlements_in_window",
            "events_in_window": len(in_window), "start_ms": start_ms, "end_ms": end_ms,
        }

    periods = {item[2] for item in in_window}
    if len(periods) != 1:
        return {
            "verified": False, "reason": "mixed_or_unknown_settlement_period",
            "events_in_window": len(in_window), "periods": sorted(periods),
            "start_ms": start_ms, "end_ms": end_ms,
        }
    period_text = next(iter(periods))
    match = _PERIOD.fullmatch(period_text)
    if not match:
        return {
            "verified": False, "reason": "unknown_settlement_period",
            "events_in_window": len(in_window), "periods": [period_text],
            "start_ms": start_ms, "end_ms": end_ms,
        }
    period_ms = int(match.group(1)) * _UNIT_MS[match.group(2)]
    if period_ms <= 0:
        return {"verified": False, "reason": "invalid_settlement_period", "events_in_window": len(in_window)}

    stamps = [item[0] for item in in_window]
    gaps = [right - left for left, right in zip(stamps[:-1], stamps[1:])]
    first_gap = stamps[0] - start_ms
    last_gap = end_ms - stamps[-1]
    regular = all(abs(gap - period_ms) <= boundary_tolerance_ms for gap in gaps)
    boundary_complete = (
        -boundary_tolerance_ms <= first_gap <= period_ms + boundary_tolerance_ms
        and -boundary_tolerance_ms <= last_gap <= period_ms + boundary_tolerance_ms
    )
    verified = regular and boundary_complete
    return {
        "verified": verified,
        "reason": "COMPLETE_REGULAR_SETTLEMENT_COVERAGE" if verified else (
            "MISSING_OR_IRREGULAR_SETTLEMENTS" if not regular else "SETTLEMENT_BOUNDARY_GAP"
        ),
        "events_in_window": len(in_window),
        "period": period_text,
        "period_ms": period_ms,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "first_settlement_gap_ms": first_gap,
        "last_settlement_gap_ms": last_gap,
        "maximum_inter_settlement_gap_ms": max(gaps) if gaps else None,
    }
