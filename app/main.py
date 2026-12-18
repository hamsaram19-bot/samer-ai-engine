from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import re

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent.parent
TOOBIT_BASE = "https://api.toobit.com"
TIMEOUT = httpx.Timeout(12.0, connect=5.0)

app = FastAPI(title="SAMER OODA PRO", version="0.2.0", description="Mobile-first market intelligence and paper trading platform")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


async def toobit_get(path: str) -> Any:
    try:
        async with httpx.AsyncClient(base_url=TOOBIT_BASE, timeout=TIMEOUT) as client:
            response = await client.get(path)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Toobit public market API unavailable: {type(exc).__name__}") from exc


@app.get("/health")
async def health():
    return {"status": "ok", "service": "samer-ooda-pro", "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/status")
async def status():
    return {
        "mode": "PAPER",
        "live_trading_enabled": False,
        "market_data": "CONNECTED_ON_REQUEST",
        "news": "NOT_CONNECTED",
        "whale_monitor": "NOT_CONNECTED",
        "risk": {"per_trade_pct": 0.5, "daily_loss_limit_pct": 2.0, "max_leverage": 3},
        "message": "داده عمومی بازار از Toobit دریافت می‌شود؛ سفارش واقعی غیرفعال است."
    }


@app.get("/api/market/universe")
async def universe():
    data = await toobit_get("/api/v1/exchangeInfo")
    contracts = data.get("contracts", []) if isinstance(data, dict) else []
    assets = [
        {
            "symbol": item.get("symbol"),
            "underlying": item.get("underlying"),
            "quote_asset": item.get("quoteAsset"),
            "status": item.get("status"),
            "categories": item.get("categories", []),
            "inverse": item.get("inverse", False),
        }
        for item in contracts
        if item.get("symbol") and item.get("status") in ("TRADING", "ONLINE")
    ]
    return {
        "status": "connected",
        "source": "Toobit GET /api/v1/exchangeInfo",
        "count": len(assets),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "assets": assets,
    }


@app.get("/api/market/tickers")
async def market_tickers():
    data = await toobit_get("/quote/v1/contract/ticker/24hr")
    rows = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    tickers = [
        {
            "symbol": item.get("s"),
            "last_price": item.get("c"),
            "open": item.get("o"),
            "high": item.get("h"),
            "low": item.get("l"),
            "base_volume": item.get("v"),
            "quote_volume": item.get("qv"),
            "price_change": item.get("pc"),
            "price_change_percent": item.get("pcp"),
            "bid": item.get("b"),
            "ask": item.get("a"),
            "time": item.get("t"),
        }
        for item in rows
        if isinstance(item, dict) and item.get("s")
    ]
    return {
        "status": "connected",
        "source": "Toobit GET /quote/v1/contract/ticker/24hr",
        "count": len(tickers),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "tickers": tickers,
    }


@app.get("/api/market/mark-prices")
async def mark_prices():
    data = await toobit_get("/quote/v1/markPrice")
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    return {
        "status": "connected",
        "source": "Toobit GET /quote/v1/markPrice",
        "count": len(rows),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "prices": rows,
    }


def market_category(symbol: str) -> str:
    s = symbol.upper()
    if any(k in s for k in ("XAU", "XAG", "XNI", "XPB")):
        return "فلزات"
    if any(k in s for k in ("OIL", "WTI", "BRENT", "XTI", "XBR", "NGUSDT")):
        return "انرژی"
    if any(k in s for k in ("NAS100", "SPX500", "US30", "HK50", "VIX", "EWJ", "HSCHKD")):
        return "شاخص‌ها"
    if any(k in s for k in ("NVDA", "SOXL", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL")):
        return "سهام"
    return "رمزارز"


@app.get("/api/market/catalog")
async def market_catalog():
    data = await toobit_get("/quote/v1/contract/ticker/24hr")
    rows = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    by_symbol = {}
    for item in rows:
        if not isinstance(item, dict) or not item.get("s"):
            continue
        symbol = str(item["s"])
        # Keep the canonical non-TBV ticker when an exchange alias duplicates it.
        canonical = symbol.replace("TBV_", "")
        normalized = {
            "symbol": symbol,
            "display_symbol": canonical,
            "category": market_category(symbol),
            "last_price": item.get("c"),
            "quote_volume": item.get("qv"),
            "price_change_percent": item.get("pcp"),
            "time": item.get("t"),
        }
        old = by_symbol.get(canonical)
        if old is None or (symbol.startswith("TBV_") is False and old["symbol"].startswith("TBV_")):
            by_symbol[canonical] = normalized
    assets = list(by_symbol.values())
    categories = {}
    for asset in assets:
        categories[asset["category"]] = categories.get(asset["category"], 0) + 1
    return {
        "status": "connected",
        "source": "Toobit public contract 24h ticker",
        "count": len(assets),
        "categories": categories,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "assets": sorted(assets, key=lambda x: float(x["quote_volume"] or 0), reverse=True),
    }


@app.get("/api/market/orderbook/{symbol}")
async def market_orderbook(symbol: str, limit: int = 20):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol")
    if limit not in (5, 10, 20, 50, 100):
        raise HTTPException(status_code=400, detail="limit must be 5, 10, 20, 50 or 100")
    data = await toobit_get(f"/quote/v1/depth?symbol={symbol}&limit={limit}")
    if not isinstance(data, dict) or not isinstance(data.get("b"), list) or not isinstance(data.get("a"), list):
        raise HTTPException(status_code=502, detail="Unexpected Toobit order book response")
    return {
        "status": "connected",
        "symbol": symbol,
        "timestamp": data.get("t"),
        "bids": data["b"],
        "asks": data["a"],
        "source": "Toobit GET /quote/v1/depth",
    }


def ema(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1 - alpha) * result
    return result


def rsi(values: list[float], period: int = 14) -> float:
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(x for x in recent if x > 0) / period
    losses = -sum(x for x in recent if x < 0) / period
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100 - (100 / (1 + rs))


@app.get("/api/analysis/signal/{symbol}")
async def analysis_signal(
    symbol: str,
    interval: str = Query("15m", pattern="^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d)$"),
):
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", symbol):
        raise HTTPException(status_code=400, detail="Invalid futures symbol")
    raw = await toobit_get(f"/quote/v1/klines?symbol={symbol}&interval={interval}&limit=100")
    if not isinstance(raw, list):
        raise HTTPException(status_code=502, detail="Unexpected Toobit kline response")
    candles = []
    for row in raw:
        if isinstance(row, list) and len(row) >= 6:
            try:
                candles.append({
                    "time": int(row[0]), "open": float(row[1]), "high": float(row[2]),
                    "low": float(row[3]), "close": float(row[4]), "volume": float(row[5])
                })
            except (TypeError, ValueError):
                continue
    # Ignore the newest candle because it may still be forming.
    candles.sort(key=lambda x: x["time"])
    if len(candles) >= 2:
        candles = candles[:-1]
    if len(candles) < 30:
        raise HTTPException(status_code=502, detail=f"Not enough closed candles for analysis: {len(candles)}")
    closes = [x["close"] for x in candles]
    volumes = [x["volume"] for x in candles]
    ema_fast = ema(closes[-60:], 9)
    ema_slow = ema(closes[-60:], 21)
    rsi_value = rsi(closes, 14)
    avg_volume = sum(volumes[-21:-1]) / 20
    volume_ratio = volumes[-1] / avg_volume if avg_volume > 0 else 0.0
    score = 0
    reasons = []
    if ema_fast > ema_slow:
        score += 1
        reasons.append("EMA 9 بالاتر از EMA 21")
    else:
        score -= 1
        reasons.append("EMA 9 پایین‌تر از EMA 21")
    if rsi_value >= 55:
        score += 1
        reasons.append("RSI بالاتر از 55")
    elif rsi_value <= 45:
        score -= 1
        reasons.append("RSI پایین‌تر از 45")
    else:
        reasons.append("RSI در محدوده خنثی")
    if volume_ratio >= 1.2:
        reasons.append("حجم کندل اخیر بالاتر از میانگین است")
    if score >= 2:
        signal = "LONG"
    elif score <= -2:
        signal = "SHORT"
    else:
        signal = "NEUTRAL"
    return {
        "status": "ok",
        "mode": "PAPER_ANALYSIS_ONLY",
        "symbol": symbol,
        "interval": interval,
        "signal": signal,
        "score": score,
        "indicators": {
            "last_closed_price": closes[-1],
            "ema9": round(ema_fast, 8),
            "ema21": round(ema_slow, 8),
            "rsi14": round(rsi_value, 2),
            "volume_ratio": round(volume_ratio, 3),
        },
        "reasons": reasons,
        "candles_used": len(candles),
        "last_closed_candle_time": candles[-1]["time"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "warning": "سیگنال آزمایشی مبتنی بر تحلیل تکنیکال است؛ پیش‌بینی قطعی نیست و سفارش واقعی ثبت نمی‌کند."
    }


@app.get("/api/intelligence/overview")
async def intelligence():
    return {
        "news": [], "whale_events": [], "large_trades": [],
        "status": "pending_integration",
        "note": "Only verified public feeds and supported exchange endpoints will be displayed."
    }


@app.get("/")
async def dashboard():
    return FileResponse(ROOT / "static" / "index.html")
