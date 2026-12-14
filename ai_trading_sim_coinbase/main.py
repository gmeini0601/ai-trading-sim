from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.ai_trader import AITrader
from app.analytics import AnalyticsService
from app.database import Database
from app.ha_integration import HomeAssistantBridge
from app.market_data import MarketDataService
from app.news import NewsAggregator
from app.scheduler import TradingScheduler
from app.settings import configure_logging, load_settings
from app.trading_engine import TradingEngine, calc_unrealized_pnl
from app.universe import ASSET_MAP, ASSET_UNIVERSE

APP_VERSION = "1.4.0"
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

settings = load_settings()
configure_logging(settings.log_level)
logger = logging.getLogger("ai_trading_sim")

db = Database(settings.data_dir / "trading_sim.db")
market_data = MarketDataService(settings)
news_aggregator = NewsAggregator(db, settings)
trading_engine = TradingEngine(
    db,
    initial_capital_usd=settings.initial_capital_usd,
    trailing_stop_enabled=settings.trailing_stop_enabled,
    max_same_class_positions=settings.max_same_class_positions,
    earnings_blackout_hours=settings.earnings_blackout_hours,
    spot_long_only=settings.spot_long_only,
    max_position_equity_pct=settings.max_position_equity_pct,
    fee_rate=settings.fee_rate,
    slippage_rate=settings.slippage_rate,
    asset_map=market_data._asset_map,
)
ai_trader = AITrader(settings)
analytics = AnalyticsService(db, trading_engine, settings)
ha_bridge = HomeAssistantBridge(settings)
scheduler = TradingScheduler(
    settings=settings,
    db=db,
    market_data=market_data,
    news=news_aggregator,
    engine=trading_engine,
    ai_trader=ai_trader,
    analytics=analytics,
    ha_bridge=ha_bridge,
)


class UpdateSlTpRequest(BaseModel):
    stop_loss: float = Field(gt=0)
    take_profit: float = Field(gt=0)


class ResetSimulationRequest(BaseModel):
    confirm: bool = False


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info(
        "%s v%s startet (Profil=%s, Datenverzeichnis=%s, Optionen=%s)",
        settings.app_title,
        APP_VERSION,
        settings.trading_profile,
        settings.data_dir,
        settings.options_source,
    )
    await scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()
        db.close()
        logger.info("%s sauber beendet.", settings.app_title)


app = FastAPI(
    title=settings.app_title,
    version=APP_VERSION,
    description="KI-Paper-Trading-Simulation (Home Assistant Add-on)",
    lifespan=lifespan,
)


@app.middleware("http")
async def add_static_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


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
        "version": APP_VERSION,
        "trading_profile": settings.trading_profile,
        "sqlite_journal_mode": db.get_pragma("journal_mode"),
        "paused": trading_engine.is_paused(),
        "cycle_running": scheduler.is_cycle_running,
        "assets_loaded": len(market_data.latest_snapshots),
        "ha_bridge_connected": ha_bridge.is_available,
    }


@app.get("/api/dashboard")
async def get_dashboard() -> dict[str, Any]:
    spots = {
        sym: float(s["price_usd"])
        for sym, s in market_data.latest_snapshots.items()
        if s.get("price_usd")
    }
    payload = analytics.get_dashboard_payload(spots)
    payload["macro_regime"] = market_data.macro_regime
    if settings.x_bearer_token:
        x_mode = "api"
    elif settings.x_shared_cache_path.exists():
        x_mode = "shared_cache"
    else:
        x_mode = "off"
    payload["system"]["version"] = APP_VERSION
    payload["system"]["trading_profile"] = settings.trading_profile
    payload["system"]["app_title"] = settings.app_title
    payload["system"]["spot_long_only"] = settings.spot_long_only
    payload["system"]["max_position_equity_pct"] = settings.max_position_equity_pct
    payload["system"]["fee_rate"] = settings.fee_rate
    payload["system"]["slippage_rate"] = settings.slippage_rate
    payload["system"]["universe_count"] = len(market_data._universe)
    payload["system"]["risk_off_skip_empty"] = settings.risk_off_skip_empty
    payload["system"]["cycle_running"] = scheduler.is_cycle_running
    payload["system"]["last_market_update"] = market_data.last_snapshot_at
    payload["system"]["eurusd_rate"] = market_data.last_eurusd_rate
    payload["system"]["trailing_stop_enabled"] = settings.trailing_stop_enabled
    payload["system"]["max_same_class_positions"] = settings.max_same_class_positions
    payload["system"]["earnings_blackout_hours"] = settings.earnings_blackout_hours
    payload["system"]["x_social_enabled"] = x_mode != "off"
    payload["system"]["x_social_mode"] = x_mode
    payload["system"]["ha_bridge_connected"] = ha_bridge.is_available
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
        item["trailing_active"] = bool(pos.get("trailing_active"))
        enriched.append(item)
    return {"positions": enriched}


@app.post("/api/positions/{position_id}/close")
async def close_position_manually(position_id: int) -> dict[str, Any]:
    pos = db.get_position_by_id(position_id)
    if pos is None or pos["status"] != "OPEN":
        raise HTTPException(status_code=404, detail=f"Offene Position #{position_id} nicht gefunden.")

    sym = pos["asset"]
    spots = await market_data.fetch_spot_prices([sym])
    exit_px = spots.get(sym) or float(
        (market_data.latest_snapshots.get(sym) or {}).get("price_usd") or pos["current_price"]
    )
    try:
        res = await trading_engine.manual_close_position(position_id, exit_px)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await scheduler._notify_closed_events([res])
    await scheduler.sync_ha_sensors()
    return res


@app.patch("/api/positions/{position_id}/sl-tp")
async def update_position_sl_tp(position_id: int, body: UpdateSlTpRequest) -> dict[str, Any]:
    pos = db.get_position_by_id(position_id)
    if pos is None or pos["status"] != "OPEN":
        raise HTTPException(status_code=404, detail=f"Offene Position #{position_id} nicht gefunden.")

    sym = pos["asset"]
    live_px = float(
        (market_data.latest_snapshots.get(sym) or {}).get("price_usd") or pos["current_price"]
    )
    try:
        res = await trading_engine.manual_update_sl_tp(
            position_id, body.stop_loss, body.take_profit, live_px
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await scheduler.sync_ha_sensors()
    return res


@app.get("/api/chart/{symbol:path}")
async def get_asset_chart(symbol: str) -> dict[str, Any]:
    clean_symbol = symbol.strip()
    spec = market_data._asset_map.get(clean_symbol)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Asset '{clean_symbol}' nicht gefunden.")

    bars = await market_data.get_chart_series(clean_symbol)
    open_pos = next(
        (p for p in db.get_open_positions() if p["asset"] == clean_symbol),
        None,
    )
    recent_trades = db.query_all(
        "SELECT id, side, entry_price, exit_price, stop_loss, take_profit, net_pnl_usd, close_reason, opened_at, closed_at "
        "FROM trades WHERE asset = ? ORDER BY closed_at DESC LIMIT 5",
        (clean_symbol,),
    )
    snap = market_data.latest_snapshots.get(clean_symbol) or {}
    return {
        "asset": clean_symbol,
        "name": spec.name,
        "asset_class": spec.asset_class,
        "price_usd": snap.get("price_usd"),
        "bars": bars,
        "open_position": open_pos,
        "recent_trades": recent_trades,
    }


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
    for spec in market_data._universe:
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
                "macd_hist_1h": tf1h.get("macd_hist"),
                "macd_cross_1h": tf1h.get("macd_cross"),
                "bb_squeeze_1h": bool(tf1h.get("bb_squeeze", False)),
                "bb_width_pct_1h": tf1h.get("bb_width_pct"),
                "ema_20_1h": tf1h.get("ema_20"),
                "ema_50_1h": tf1h.get("ema_50"),
                "ema_200_1h": tf1h.get("ema_200"),
                "earnings_blackout": bool(snap.get("earnings_blackout", False)),
                "next_earnings_at": snap.get("next_earnings_at"),
                "news_24h": news_counts.get(spec.symbol, 0),
                "updated_at": snap.get("updated_at"),
            }
        )
    return {
        "assets": assets,
        "macro_regime": market_data.macro_regime,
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
    await scheduler.sync_ha_sensors()
    return {"paused": True}


@app.post("/api/control/resume")
async def resume_bot() -> dict[str, Any]:
    trading_engine.set_paused(False)
    logger.info("Simulation durch Benutzer fortgesetzt.")
    await scheduler.sync_ha_sensors()
    return {"paused": False}


@app.post("/api/control/run-cycle")
async def trigger_cycle() -> dict[str, Any]:
    if scheduler.is_cycle_running:
        raise HTTPException(status_code=409, detail="Ein KI-Zyklus läuft bereits.")
    return await scheduler.run_trading_cycle(trigger_source="MANUAL")


@app.post("/api/control/run-review")
async def trigger_review() -> dict[str, Any]:
    return await scheduler.run_daily_review()


@app.post("/api/control/reset")
async def reset_simulation(body: ResetSimulationRequest) -> dict[str, Any]:
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Reset erfordert confirm=true.")
    if scheduler.is_cycle_running:
        raise HTTPException(status_code=409, detail="Ein KI-Zyklus läuft bereits.")

    summary = await trading_engine.reset_simulation(settings.initial_capital_usd)
    spots = {
        sym: float(s["price_usd"])
        for sym, s in market_data.latest_snapshots.items()
        if s.get("price_usd")
    }
    await trading_engine.record_portfolio_snapshot(spots)
    await scheduler.sync_ha_sensors(spots)
    logger.warning(
        "Simulation (%s) sauber auf %.2f USD zurückgesetzt.",
        settings.trading_profile,
        settings.initial_capital_usd,
    )
    return {
        "status": "RESET",
        "trading_profile": settings.trading_profile,
        "summary": summary,
    }


@app.get("/api/export/trades.csv")
async def export_trades_csv() -> Response:
    csv_text = analytics.export_trades_csv()
    prefix = settings.ha_entity_prefix or "ai_trading_sim"
    return Response(
        content=("\ufeff" + csv_text).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{prefix}_trades.csv"'},
    )


@app.get("/api/export/trades.json")
async def export_trades_json() -> PlainTextResponse:
    json_text = analytics.export_trades_json()
    prefix = settings.ha_entity_prefix or "ai_trading_sim"
    return PlainTextResponse(
        content=json_text,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{prefix}_trades.json"'},
    )
