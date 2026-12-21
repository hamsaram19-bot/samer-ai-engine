"""Conservative sample-size labels for Paper performance metrics."""

MIN_PRELIMINARY_TRADES = 30
MIN_EXTENDED_TRADES = 100

def assess_paper_sample(closed_trades: int) -> dict:
    """Label evidence volume; this is not a statistical guarantee or profitability claim."""
    if isinstance(closed_trades, bool) or not isinstance(closed_trades, int) or closed_trades < 0:
        raise ValueError("closed_trades_must_be_nonnegative_integer")
    if closed_trades < MIN_PRELIMINARY_TRADES:
        status = "INSUFFICIENT_SAMPLE"
        label = "نمونه ناکافی"
        minimum_next = MIN_PRELIMINARY_TRADES
    elif closed_trades < MIN_EXTENDED_TRADES:
        status = "PRELIMINARY_SAMPLE"
        label = "ارزیابی مقدماتی؛ نیازمند داده بیشتر"
        minimum_next = MIN_EXTENDED_TRADES
    else:
        status = "EXTENDED_SAMPLE"
        label = "نمونه گسترده‌تر؛ همچنان بدون تضمین آماری"
        minimum_next = None
    return {
        "status": status,
        "label_fa": label,
        "closed_trades": closed_trades,
        "minimum_for_preliminary_review": MIN_PRELIMINARY_TRADES,
        "minimum_for_extended_review": MIN_EXTENDED_TRADES,
        "next_sample_milestone": minimum_next,
        "remaining_to_next_milestone": max(0, minimum_next - closed_trades) if minimum_next else 0,
        "profitability_claim_allowed": False,
        "note": "Thresholds are operational heuristics, not proof of edge, statistical significance, or future returns.",
    }
