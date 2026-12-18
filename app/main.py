from datetime import datetime, timezone
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="SAMER OODA PRO", version="0.1.0", description="Mobile-first market intelligence and paper trading platform")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

@app.get("/health")
async def health():
    return {"status": "ok", "service": "samer-ooda-pro", "time": datetime.now(timezone.utc).isoformat()}

@app.get("/api/status")
async def status():
    return {
        "mode": "PAPER",
        "live_trading_enabled": False,
        "market_data": "NOT_CONNECTED",
        "news": "NOT_CONNECTED",
        "whale_monitor": "NOT_CONNECTED",
        "risk": {"per_trade_pct": 0.5, "daily_loss_limit_pct": 2.0, "max_leverage": 3},
        "message": "نسخه پایه آماده است؛ اتصال منابع داده و آزمون‌ها در مراحل بعدی انجام می‌شود. هیچ سفارش واقعی ارسال نمی‌شود."
    }

@app.get("/api/market/universe")
async def universe():
    return {"status": "pending_integration", "assets": [], "source": "Toobit contract metadata adapter not connected"}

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
