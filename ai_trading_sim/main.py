from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.ai_trader import AITrader
from app.analytics import AnalyticsService
from app.database import Database
from app.market_data import MarketDataService
from app.news import NewsAggregator
from app.scheduler import TradingScheduler
from app.settings import configure_logging, load_settings
from app.trading_engine import TradingEngine, calc_unrealized_pnl
from app.universe import ASSET_UNIVERSE

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

settings = load_settings()
configure_logging(settings.log_level)
logger = logging.getLogger("ai_trading_sim")

db = Database(settings.data_dir / "trading_sim.db")
market_data = MarketDataService(settings)
news_aggregator = NewsAggregator(db, settings)
trading_engine = TradingEngine(db, initial_capital_usd=settings.initial_capital_usd)
ai_trader = AITrader(settings)
analytics = AnalyticsService(db, trading_engine, settings)
scheduler = TradingScheduler(
    settings=settings,
    db=db,
    market_data=market_data,
    news=news_aggregator,
    engine=trading_engine,
    ai_trader=ai_trader,
    analytics=analytics,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info(
        "AI Trading Sim startet (Datenverzeichnis=%s, Optionen=%s)",
        settings.data_dir,
        settings.options_source,
    )
    await scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        db.close()
        logger.info("AI Trading Sim sauber beendet.")


app = FastAPI(
    title="AI Trading Sim",
    version="1.0.0",
    description="KI-Paper-Trading-Simulation (Home Assistant Add-on)",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/health")
async def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "sqlite_journal_mode": db.get_pragma("journal_mode"),
        "paused": trading_engine.is_paused(),
        "cycle_running": scheduler.is_cycle_running,
        "assets_loaded": len(market_data.latest_snapshots),
    }


@app.get("/api/dashboard")
async def get_dashboard() -> dict[str, Any]:
    spots = {
        sym: float(s["price_usd"])
        for sym, s in market_data.latest_snapshots.items()
        if s.get("price_usd")
    }
    payload = analytics.get_dashboard_payload(spots)
    payload["system"]["cycle_running"] = scheduler.is_cycle_running
    payload["system"]["last_market_update"] = market_data.last_snapshot_at
    payload["system"]["eurusd_rate"] = market_data.last_eurusd_rate
    return payload


@app.get("/api/positions")
async def get_positions() -> dict[str, Any]:
    snaps = market_data.latest_snapshots
    rows = db.get_open_positions()
    enriched: list[dict[str, Any]] = []
    for pos in rows:
        sym = pos["asset"]
        live_px = float((snaps.get(sym) or {}).get("price_usd") or pos["current_price"])
        upnl = calc_unrealized_pnl(pos["side"], float(pos["entry_price"]), live_px, float(pos["quantity"]))
        margin = float(pos["margin_usd"])
        rom_pct = (upnl / margin * 100.0) if margin > 0 else 0.0
        item = dict(pos)
        item["current_price"] = live_px
        item["unrealized_pnl_usd"] = round(upnl, 2)
        item["return_on_margin_pct"] = round(rom_pct, 2)
        enriched.append(item)
    return {"positions": enriched}


@app.get("/api/trades")
async def get_trades(limit: int = 200) -> dict[str, Any]:
    safe_limit = max(1, min(1000, limit))
    trades = db.get_recent_trades(limit=safe_limit)
    return {"trades": trades, "count": len(trades)}


@app.get("/api/analytics")
async def get_analytics() -> dict[str, Any]:
    return analytics.get_analytics_payload()


@app.get("/api/cycles")
async def get_cycles(limit: int = 40) -> dict[str, Any]:
    safe_limit = max(1, min(200, limit))
    rows = db.query_all(
        "SELECT * FROM ai_cycles ORDER BY id DESC LIMIT ?", (safe_limit,)
    )
    cycles: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        for field in ("shortlist_json", "decisions_json", "executed_orders_json", "rejected_orders_json"):
            target = field.replace("_json", "")
            try:
                item[target] = json.loads(item.pop(field) or "[]")
            except Exception:
                item[target] = []
        cycles.append(item)
    return {"cycles": cycles}


@app.get("/api/universe")
async def get_universe() -> dict[str, Any]:
    snaps = market_data.latest_snapshots
    news_counts = news_aggregator.get_recent_news_counts(hours=24)
    assets: list[dict[str, Any]] = []
    for spec in ASSET_UNIVERSE:
        snap = snaps.get(spec.symbol, {})
        tf1h = (snap.get("timeframes") or {}).get("1h") or {}
        tf15m = (snap.get("timeframes") or {}).get("15m") or {}
        assets.append(
            {
                "asset": spec.symbol,
                "name": spec.name,
                "asset_class": spec.asset_class,
                "currency": spec.currency,
                "max_leverage": spec.max_leverage,
                "price_usd": snap.get("price_usd"),
                "market_open": snap.get("market_open"),
                "market_note": snap.get("market_note"),
                "change_1h_pct": snap.get("change_1h_pct"),
                "change_24h_pct": snap.get("change_24h_pct"),
                "rsi_14_1h": tf1h.get("rsi_14"),
                "rsi_14_15m": tf15m.get("rsi_14"),
                "atr_14_1h": tf1h.get("atr_14"),
                "volume_ratio_1h": tf1h.get("volume_ratio"),
                "ema_20_1h": tf1h.get("ema_20"),
                "ema_50_1h": tf1h.get("ema_50"),
                "ema_200_1h": tf1h.get("ema_200"),
                "news_24h": news_counts.get(spec.symbol, 0),
                "updated_at": snap.get("updated_at"),
            }
        )
    return {
        "assets": assets,
        "eurusd_rate": market_data.last_eurusd_rate,
        "last_update": market_data.last_snapshot_at,
    }


@app.get("/api/news")
async def get_news(limit: int = 40) -> dict[str, Any]:
    safe_limit = max(1, min(150, limit))
    rows = db.query_all(
        "SELECT news_hash, title, source, url, matched_assets_json, published_at, first_seen_at, evaluated_in_cycle_id "
        "FROM seen_news ORDER BY first_seen_at DESC LIMIT ?",
        (safe_limit,),
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        try:
            item["matched_assets"] = json.loads(item.pop("matched_assets_json") or "[]")
        except Exception:
            item["matched_assets"] = []
        items.append(item)
    return {"news": items}


@app.post("/api/control/pause")
async def pause_bot() -> dict[str, Any]:
    trading_engine.set_paused(True)
    logger.info("Simulation durch Benutzer pausiert.")
    return {"paused": True}


@app.post("/api/control/resume")
async def resume_bot() -> dict[str, Any]:
    trading_engine.set_paused(False)
    logger.info("Simulation durch Benutzer fortgesetzt.")
    return {"paused": False}


@app.post("/api/control/run-cycle")
async def trigger_cycle() -> dict[str, Any]:
    if scheduler.is_cycle_running:
        raise HTTPException(status_code=409, detail="Ein KI-Zyklus läuft bereits.")
    result = await scheduler.run_trading_cycle(trigger_source="MANUAL")
    return result


@app.post("/api/control/run-review")
async def trigger_review() -> dict[str, Any]:
    return await scheduler.run_daily_review()


@app.get("/api/export/trades.csv")
async def export_trades_csv() -> Response:
    csv_text = analytics.export_trades_csv()
    return Response(
        content=("\ufeff" + csv_text).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="ai_trading_sim_trades.csv"'},
    )


@app.get("/api/export/trades.json")
async def export_trades_json() -> PlainTextResponse:
    json_text = analytics.export_trades_json()
    return PlainTextResponse(
        content=json_text,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="ai_trading_sim_trades.json"'},
    )
