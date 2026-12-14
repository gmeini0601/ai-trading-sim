from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.ai_trader import AIOrderDecision, DailyReviewOutput, calculate_gemini_cost
from app.database import Database
from app.ha_integration import HomeAssistantBridge
from app.market_data import MarketDataService, compute_timeframe_indicators
from app.news import NewsAggregator, compute_news_hash, match_assets_for_headline
from app.scheduler import TradingScheduler
from app.screener import build_shortlist
from app.settings import Settings, load_settings
from app.trading_engine import TradingEngine
from app.analytics import AnalyticsService
from app.universe import ASSET_MAP, ASSET_UNIVERSE, is_market_open, round_price


def _make_settings(tmp_path: Path, api_key: str = "test-key", limit_eur: float = 1.50) -> Settings:
    return Settings(
        gemini_api_key=api_key,
        gemini_model="gemini-3.1-pro-preview",
        thinking_level="HIGH",
        daily_api_cost_limit_eur=limit_eur,
        initial_capital_usd=10000.0,
        cycle_interval_minutes=20,
        monitor_interval_seconds=60,
        shortlist_max_assets=8,
        crypto_exchange="auto",
        finnhub_api_key="",
        cryptopanic_api_key="",
        review_timezone="Europe/Berlin",
        simulation_days=30,
        ha_notifications_enabled=True,
        ha_notify_service="notify",
        trailing_stop_enabled=True,
        max_same_class_positions=2,
        earnings_blackout_hours=48,
        log_level="info",
        data_dir=tmp_path,
        options_source="test",
    )


def _make_ohlcv(bars: int = 240, start_price: float = 100.0, spike_last: bool = False) -> pd.DataFrame:
    idx = pd.date_range("2026-11-01", periods=bars, freq="1h", tz=timezone.utc)
    rng = np.random.default_rng(42)
    returns = rng.normal(0.0005, 0.008, size=bars)
    close = start_price * np.cumprod(1.0 + returns)
    high = close * 1.006
    low = close * 0.994
    open_ = np.roll(close, 1)
    open_[0] = start_price
    volume = rng.uniform(1000, 1500, size=bars)
    if spike_last:
        volume[-1] = 4500.0
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )


def test_universe_count_and_market_hours():
    assert len(ASSET_UNIVERSE) == 32
    assert "SPY" in ASSET_MAP
    assert "RHM.DE" in ASSET_MAP and ASSET_MAP["RHM.DE"].currency == "EUR"
    assert "SAP.DE" in ASSET_MAP and ASSET_MAP["SAP.DE"].currency == "EUR"
    assert ASSET_MAP["BTC/USDT"].max_leverage == 3.0
    assert ASSET_MAP["NVDA"].max_leverage == 5.0

    wed_open = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)
    assert is_market_open("BTC/USDT", wed_open)[0] is True
    assert is_market_open("NVDA", wed_open)[0] is True
    assert is_market_open("RHM.DE", wed_open)[0] is True

    sat = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    assert is_market_open("BTC/USDT", sat)[0] is True
    assert is_market_open("NVDA", sat)[0] is False
    assert is_market_open("RHM.DE", sat)[0] is False

    xmas = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)
    assert is_market_open("SPY", xmas)[0] is False
    assert is_market_open("SAP.DE", xmas)[0] is False


def test_indicators_macd_bb_and_eur_to_usd(tmp_path: Path):
    df = _make_ohlcv(250, start_price=100.0, spike_last=True)
    ind = compute_timeframe_indicators(df)
    assert ind["ema_20"] is not None
    assert ind["ema_50"] is not None
    assert ind["ema_200"] is not None
    assert 0.0 <= ind["rsi_14"] <= 100.0
    assert ind["atr_14"] > 0.0
    assert ind["volume_ratio"] > 2.0
    assert "macd_hist" in ind and ind["macd_hist"] is not None
    assert ind["bb_upper"] > ind["bb_lower"]
    assert isinstance(ind["bb_squeeze"], bool)

    svc = MarketDataService(_make_settings(tmp_path))
    df_1h = _make_ohlcv(240, start_price=500.0)
    df_15m = _make_ohlcv(240, start_price=500.0)
    snap = svc._build_asset_snapshot("RHM.DE", df_15m, df_1h, None, eurusd_rate=1.10, source_detail="test")
    assert snap is not None
    raw_last = float(df_15m["close"].iloc[-1])
    assert snap["price_usd"] == pytest.approx(round_price(raw_last * 1.10), rel=1e-4)
    assert snap["timeframes"]["4h"]["ema_20"] is not None
    assert len(svc._recent_ohlcv_1h["RHM.DE"]) == 96


def test_sqlite_wal_migration_and_news_dedup(tmp_path: Path):
    db_path = tmp_path / "legacy_v100.db"
    # Simulate existing v1.0.0 positions table missing v1.1.0 trailing columns
    legacy_conn = sqlite3.connect(str(db_path))
    legacy_conn.executescript(
        """
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            asset TEXT NOT NULL, asset_class TEXT NOT NULL, side TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN', entry_price REAL NOT NULL,
            current_price REAL NOT NULL, exit_price REAL, quantity REAL NOT NULL,
            margin_usd REAL NOT NULL, leverage REAL NOT NULL, notional_usd REAL NOT NULL,
            stop_loss REAL NOT NULL, take_profit REAL NOT NULL, liquidation_price REAL NOT NULL,
            entry_fee_usd REAL NOT NULL, entry_slippage_usd REAL NOT NULL,
            unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0, confidence INTEGER NOT NULL DEFAULT 0,
            ai_reasoning TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
            close_reason TEXT, cycle_id INTEGER
        );
        INSERT INTO positions (asset, asset_class, side, status, entry_price, current_price,
            quantity, margin_usd, leverage, notional_usd, stop_loss, take_profit, liquidation_price,
            entry_fee_usd, entry_slippage_usd, ai_reasoning, opened_at)
        VALUES ('BTC/USDT', 'CRYPTO', 'LONG', 'OPEN', 90000, 91000, 0.02, 900, 2.0, 1800,
                87000, 96000, 49500, 1.8, 0.36, 'Legacy position', '2026-12-09T10:00:00+00:00');
        """
    )
    legacy_conn.close()

    db = Database(db_path)
    assert db.get_pragma("journal_mode").lower() == "wal"
    migrated_pos = db.get_open_positions()[0]
    assert migrated_pos["initial_stop_loss"] == 87000
    assert migrated_pos["peak_favorable_price"] == 91000
    assert migrated_pos["trailing_active"] == 0

    h1 = compute_news_hash("NVIDIA jumps 5% after AI chip earnings!")
    h2 = compute_news_hash("nvidia jumps 5 after ai chip earnings")
    assert h1 == h2
    assert "RHM.DE" in match_assets_for_headline("Rheinmetall wins defense contract")

    with db.transaction() as conn:
        c1 = conn.execute(
            "INSERT OR IGNORE INTO seen_news (news_hash, title, source, url, matched_assets_json, published_at, first_seen_at) "
            "VALUES (?, 'NVIDIA jumps', 'RSS', 'https://example.com', '[\"NVDA\"]', '', '2026-12-09T12:00:00+00:00')",
            (h1,),
        )
        c2 = conn.execute(
            "INSERT OR IGNORE INTO seen_news (news_hash, title, source, url, matched_assets_json, published_at, first_seen_at) "
            "VALUES (?, 'NVIDIA jumps', 'RSS', 'https://example.com', '[\"NVDA\"]', '', '2026-12-09T12:00:00+00:00')",
            (h2,),
        )
        assert c1.rowcount == 1
        assert c2.rowcount == 0
    db.close()


def test_screener_bb_squeeze_macd_and_earnings_filter():
    snapshots = {
        "BTC/USDT": {
            "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
            "price_usd": 95000.0, "max_leverage": 3.0, "market_open": True,
            "earnings_blackout": False, "change_1h_pct": 0.4, "change_24h_pct": 1.0,
            "timeframes": {
                "1h": {"volume_ratio": 1.0, "rsi_14": 54.0, "bb_squeeze": True, "macd_cross": "BULLISH"},
                "15m": {},
            },
        },
        "NVDA": {
            "asset": "NVDA", "name": "NVIDIA", "asset_class": "STOCKS",
            "price_usd": 140.0, "max_leverage": 5.0, "market_open": True,
            "earnings_blackout": True, "change_1h_pct": 3.5, "change_24h_pct": 3.5,
            "timeframes": {"1h": {"volume_ratio": 2.5, "rsi_14": 75.0}, "15m": {}},
        },
    }
    shortlist = build_shortlist(snapshots=snapshots, open_positions=[], unseen_news_by_asset={}, max_assets=8)
    syms = [s["asset"] for s in shortlist]
    assert "BTC/USDT" in syms
    assert any("BB_SQUEEZE" in t for t in shortlist[0]["triggers"])
    assert any("MACD_BULLISH" in t for t in shortlist[0]["triggers"])
    assert "NVDA" not in syms  # Blocked by earnings_blackout


@pytest.mark.asyncio
async def test_trading_engine_cluster_earnings_trailing_and_update_sl_tp(tmp_path: Path):
    db = Database(tmp_path / "v11_engine.db")
    engine = TradingEngine(
        db,
        initial_capital_usd=10000.0,
        trailing_stop_enabled=True,
        max_same_class_positions=2,
        earnings_blackout_hours=48,
    )
    wed_open = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)
    snaps = {
        "BTC/USDT": {"asset": "BTC/USDT", "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 2.0}}},
        "ETH/USDT": {"asset": "ETH/USDT", "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 2.0}}},
        "SOL/USDT": {"asset": "SOL/USDT", "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 2.0}}},
        "NVDA": {"asset": "NVDA", "price_usd": 140.0, "earnings_blackout": True, "timeframes": {"1h": {"atr_14": 3.0}}},
    }

    # 1. Cluster guard rejects 3rd CRYPTO LONG + Earnings blackout rejects NVDA
    orders = [
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 96.0, "take_profit": 120.0, "confidence": 85, "reasoning": "Long 1"},
        {"action": "BUY_LONG", "asset": "ETH/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 96.0, "take_profit": 120.0, "confidence": 85, "reasoning": "Long 2"},
        {"action": "BUY_LONG", "asset": "SOL/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 96.0, "take_profit": 120.0, "confidence": 85, "reasoning": "Long 3 Cluster"},
        {"action": "BUY_LONG", "asset": "NVDA", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 132.0, "take_profit": 155.0, "confidence": 85, "reasoning": "Earnings"},
    ]
    exe, rej = await engine.process_ai_decisions(orders, snaps, cycle_id=1, now_utc=wed_open)
    assert len(exe) == 2
    assert len(rej) == 2
    assert "Klumpenrisiko" in rej[0]["reason"]
    assert "Earnings-Schutz" in rej[1]["reason"]

    # 2. AI UPDATE_SL_TP anti-widening, cost-break-even guard & valid raise above cost-BE
    snaps["BTC/USDT"]["price_usd"] = 102.0
    up_orders = [
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 94.0, "take_profit": 125.0, "confidence": 80, "reasoning": "Illegal widen"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 98.0, "take_profit": 125.0, "confidence": 80, "reasoning": "Sub-cost BE"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 100.5, "take_profit": 125.0, "confidence": 80, "reasoning": "Above cost BE"},
    ]
    exe_up, rej_up = await engine.process_ai_decisions(up_orders, snaps, cycle_id=2, now_utc=wed_open)
    assert len(rej_up) == 2
    assert "Anti-Widening" in rej_up[0]["reason"]
    assert "Kosten-Break-Even-Schutz" in rej_up[1]["reason"]
    assert len(exe_up) == 1 and exe_up[0]["stop_loss"] == 100.5

    # 3. Auto Break-Even & ATR Trailing-Stop on ETH/USDT (Entry=100, ATR=2.0 -> +2.2*ATR=104.4 -> trail SL=105.0 - 3.0=102.0)
    await engine.monitor_positions({"BTC/USDT": 101.0, "ETH/USDT": 105.0}, now_utc=wed_open)
    eth_pos = next(p for p in db.get_open_positions() if p["asset"] == "ETH/USDT")
    assert eth_pos["trailing_active"] == 1
    assert eth_pos["stop_loss"] == pytest.approx(102.0, abs=0.01)

    # Pullback to 101.8 triggers TRAILING_STOP close
    closed = await engine.monitor_positions({"ETH/USDT": 101.8}, now_utc=wed_open)
    assert len(closed) == 1
    assert closed[0]["close_reason"] == "TRAILING_STOP"
    assert closed[0]["net_pnl_usd"] > 0

    # 4. Manual SL/TP update and manual close on BTC/USDT
    btc_pos = next(p for p in db.get_open_positions() if p["asset"] == "BTC/USDT")
    upd = await engine.manual_update_sl_tp(btc_pos["id"], 99.0, 118.0, current_price=101.0)
    assert upd["stop_loss"] == 99.0
    mclose = await engine.manual_close_position(btc_pos["id"], exit_price=101.5)
    assert mclose["close_reason"] == "MANUAL_CLOSE"
    db.close()


@pytest.mark.asyncio
async def test_ha_bridge_publish_and_notify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    posted: list[tuple[str, dict]] = []

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, json=None, headers=None):
            posted.append((url, json))
            return httpx.Response(200)

    monkeypatch.setenv("SUPERVISOR_TOKEN", "dummy-supervisor-tok")
    monkeypatch.setattr("app.ha_integration.httpx.AsyncClient", DummyClient)

    bridge = HomeAssistantBridge(_make_settings(tmp_path))
    assert bridge.is_available is True
    cnt = await bridge.publish_sensors(
        {
            "summary": {"total_equity_usd": 10250.0, "total_pnl_usd": 250.0, "total_pnl_pct": 2.5, "daily_pnl_pct": 1.2, "unrealized_pnl_usd": 45.0, "open_positions_count": 2, "circuit_breaker_active": False},
            "kpis": {"win_rate_pct": 66.7, "total_trades": 3, "sharpe_ratio": 1.4, "max_drawdown_pct": 1.1},
            "api_costs": {
                "today_eur": 0.12,
                "month_eur": 0.45,
                "gemini_today_eur": 0.07,
                "gemini_month_eur": 0.30,
                "x_today_eur": 0.05,
                "x_month_eur": 0.15,
                "x_today_usd": 0.055,
                "x_month_usd": 0.165,
                "x_today_posts": 20,
                "x_month_posts": 60,
                "x_today_calls": 1,
                "daily_limit_eur": 1.50,
                "cap_reached": False,
            },
            "system": {"simulation_day": 3, "simulation_days": 30},
        },
        {"regime": "RISK_ON", "vix": 14.5, "dxy": 103.2, "fear_greed_value": 64, "fear_greed_label": "Greed"},
    )
    assert cnt == 10
    assert any(u.endswith("/states/sensor.ai_trading_sim_kapital") for u, _ in posted)
    assert any(u.endswith("/states/sensor.ai_trading_sim_x_api_kosten_heute") for u, _ in posted)
    assert any(u.endswith("/states/binary_sensor.ai_trading_sim_notbremse") for u, _ in posted)

    nsent = await bridge.send_notification("Test", "Order eröffnet")
    assert nsent == 1
    assert any(u.endswith("/services/notify/notify") for u, _ in posted)


def test_fastapi_v110_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    import importlib
    import main as main_mod
    importlib.reload(main_mod)

    # Insert an open position & sample chart series
    main_mod.db.execute(
        """
        INSERT INTO positions (
            asset, asset_class, side, status, entry_price, current_price,
            quantity, margin_usd, leverage, notional_usd, stop_loss, take_profit,
            liquidation_price, entry_fee_usd, entry_slippage_usd, confidence,
            ai_reasoning, opened_at, initial_stop_loss, peak_favorable_price
        ) VALUES ('BTC/USDT', 'CRYPTO', 'LONG', 'OPEN', 90000, 91000, 0.04, 1800, 2.0, 3600,
                  87000, 96000, 49500, 3.6, 0.72, 85, 'Breakout', '2026-12-09T10:00:00+00:00', 87000, 91000)
        """
    )
    main_mod.market_data._recent_ohlcv_1h["BTC/USDT"] = [
        {"t": "2026-12-09T10:00:00+00:00", "o": 90000, "h": 91200, "l": 89800, "c": 91000, "ema_20": 90200, "ema_50": 89500}
    ]
    main_mod.market_data._latest_snapshots["BTC/USDT"] = {"asset": "BTC/USDT", "price_usd": 91000.0}

    with TestClient(main_mod.app) as client:
        h = client.get("/api/health").json()
        assert h["version"] == "1.4.0"

        static_resp = client.get("/static/app.js?v=1.4.0")
        assert static_resp.status_code == 200
        assert "no-cache" in static_resp.headers.get("cache-control", "")

        dash = client.get("/api/dashboard").json()
        assert "macro_regime" in dash
        assert "x_social_enabled" in dash["system"]
        assert "x_social_mode" in dash["system"]
        assert "x_today_eur" in dash["api_costs"]
        assert "gemini_today_eur" in dash["api_costs"]

        an = client.get("/api/analytics").json()
        assert "spot_long_benchmark" in an
        assert {"trades_count", "win_rate_pct", "net_pnl_usd", "net_pnl_pct", "avg_return_per_trade_pct"} <= set(an["spot_long_benchmark"].keys())

        ch = client.get("/api/chart/BTC/USDT").json()
        assert ch["asset"] == "BTC/USDT"
        assert len(ch["bars"]) == 1

        patch_r = client.patch("/api/positions/1/sl-tp", json={"stop_loss": 88500, "take_profit": 97000})
        assert patch_r.status_code == 200
        assert patch_r.json()["stop_loss"] == 88500.0

        close_r = client.post("/api/positions/1/close")
        assert close_r.status_code == 200
        assert close_r.json()["close_reason"] == "MANUAL_CLOSE"


def test_model_accurate_gemini_cost_and_migration(tmp_path: Path):
    # Flash 3.8: $0.75 / 1M in, $3.75 / 1M out
    usd_flash, eur_flash = calculate_gemini_cost(
        1_000_000, 1_000_000, 0, 2_000_000, 1.0, model_id="gemini-3.8-flash"
    )
    assert usd_flash == 4.50 and eur_flash == 4.50

    # Hydrogen: $1.50 / 1M in, $7.50 / 1M out
    usd_hydro, _ = calculate_gemini_cost(
        1_000_000, 1_000_000, 0, 2_000_000, 1.0, model_id="gemini-4-hydrogen"
    )
    assert usd_hydro == 9.00

    # Pro 3.1 (<=200k input): $2.00 / 1M in, $12.00 / 1M out
    usd_pro_std, _ = calculate_gemini_cost(
        100_000, 100_000, 0, 200_000, 1.0, model_id="gemini-3.1-pro-preview"
    )
    assert usd_pro_std == 1.40

    # Pro 3.1 (>200k input): $4.00 / 1M in, $18.00 / 1M out
    usd_pro_long, _ = calculate_gemini_cost(
        1_000_000, 1_000_000, 0, 2_000_000, 1.0, model_id="gemini-3.1-pro-preview"
    )
    assert usd_pro_long == 22.00

    # Cached input discount ($0.075 / 1M on Flash 3.8)
    usd_cached, _ = calculate_gemini_cost(
        1_000_000, 0, 0, 1_000_000, 1.0, model_id="gemini-3.8-flash", cached_tokens=800_000
    )
    assert usd_cached == pytest.approx(0.21, rel=1e-4)

    # DB migration should recalculate legacy Pro-priced gemini-3.8-flash rows once
    db_path = tmp_path / "recalc.db"
    db1 = Database(db_path)
    db1.execute("DELETE FROM bot_state WHERE key = 'cost_recalc_v112'")
    db1.execute(
        """
        INSERT INTO ai_cycles (
            timestamp, trigger_source, status, model_used, input_tokens, output_tokens, thinking_tokens,
            cost_usd, cost_eur
        ) VALUES ('2026-12-10T04:00:00+00:00', 'SCHEDULED', 'COMPLETED', 'gemini-3.8-flash',
                  10000, 500, 1500, 0.044, 0.04044)
        """
    )
    db1.close()

    db2 = Database(db_path)
    row = db2.query_one("SELECT cost_usd, cost_eur FROM ai_cycles WHERE id = 1")
    assert row is not None
    # Expected Flash cost: (10000*0.75 + 2000*3.75) / 1M = 0.015 USD -> ~0.013787 EUR
    assert row["cost_usd"] == pytest.approx(0.015, rel=1e-3)
    assert row["cost_eur"] < 0.02
    assert db2.get_state("cost_recalc_v112") == "done"
    db2.close()


@pytest.mark.asyncio
async def test_x_social_fetcher_tagging_mapping_and_since_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.news import build_x_search_query, parse_x_accounts

    search_requests: list[tuple[str, dict[str, str], str]] = []
    users_requests: list[dict[str, str]] = []
    call_round = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.startswith("https://api.x.com/2/users/by"):
            users_requests.append(dict(request.url.params.items()))
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "10", "username": "tier10k"},
                        {"id": "20", "username": "whale_alert"},
                        {"id": "30", "username": "lookonchain"},
                        {"id": "40", "username": "glassnodealerts"},
                        {"id": "1", "username": "elonmusk"},
                        {"id": "3", "username": "saylor"},
                        {"id": "4", "username": "VitalikButerin"},
                        {"id": "5", "username": "brian_armstrong"},
                    ]
                },
            )
        if url_str.startswith("https://api.x.com/2/tweets/search/recent"):
            call_round["n"] += 1
            search_requests.append(
                (
                    url_str,
                    dict(request.url.params.items()),
                    request.headers.get("authorization", ""),
                )
            )
            if call_round["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "1900000000000000101",
                                "author_id": "1",
                                "text": "To the moon!",
                                "created_at": "2026-12-10T06:00:00Z",
                            },
                            {
                                "id": "1900000000000000250",
                                "author_id": "10",
                                "text": "JUST IN: NVIDIA announces next-gen AI cluster $NVDA and $SUI integration",
                                "created_at": "2026-12-10T06:05:00Z",
                            },
                            {
                                "id": "1900000000000000180",
                                "author_id": "3",
                                "text": "21 million fixed cap remains unchanged.",
                                "created_at": "2026-12-10T06:02:00Z",
                            },
                            {
                                "id": "1900000000000000190",
                                "author_id": "4",
                                "text": "Rollup gas compression roadmap update.",
                                "created_at": "2026-12-10T06:03:00Z",
                            },
                            {
                                "id": "1900000000000000195",
                                "author_id": "5",
                                "text": "Building crypto infrastructure globally.",
                                "created_at": "2026-12-10T06:04:00Z",
                            },
                            {
                                "id": "1900000000000000210",
                                "author_id": "40",
                                "text": "Exchange net outflow spike reaches monthly high.",
                                "created_at": "2026-12-10T06:04:30Z",
                            },
                        ],
                        "meta": {"newest_id": "1900000000000000250", "result_count": 6},
                    },
                )
            # Round 2: returns duplicate text with higher tweet id to verify since_id + SHA-256 dedup
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "1900000000000000300",
                            "author_id": "1",
                            "text": "To the moon!",
                            "created_at": "2026-12-10T06:25:00Z",
                        }
                    ],
                    "meta": {"newest_id": "1900000000000000300", "result_count": 1},
                },
            )
        return httpx.Response(404)

    cache_file = tmp_path / "ai_trading_sim_x_cache.json"
    settings = _make_settings(tmp_path)
    settings.x_bearer_token = "test-x-bearer-secret"
    settings.x_shared_cache_path = cache_file
    assert settings.x_poll_interval_minutes == 30

    default_accounts = parse_x_accounts(settings.x_accounts)
    assert default_accounts == ["tier10k", "whale_alert", "lookonchain", "glassnodealerts"]

    settings.x_accounts = "tier10k,whale_alert,lookonchain,glassnodealerts,elonmusk,saylor,VitalikButerin,brian_armstrong"
    accounts = parse_x_accounts(settings.x_accounts)
    assert len(accounts) == 8
    assert accounts[0] == "tier10k"
    assert "glassnodealerts" in accounts
    q = build_x_search_query(accounts)
    assert q.startswith("(from:tier10k OR ")
    assert q.endswith("-is:retweet -is:reply")

    db = Database(tmp_path / "x_social.db")
    agg = NewsAggregator(db, settings)

    async def _empty_rss(*_args, **_kwargs):
        return []

    monkeypatch.setattr(agg, "_fetch_rss_feed", _empty_rss)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.news.httpx.AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **kw),
    )

    inserted_1 = await agg.refresh_news()
    assert inserted_1 == 6
    assert len(users_requests) == 1  # One-time author_id lookup
    assert len(search_requests) == 1

    _, params_1, auth_1 = search_requests[0]
    assert auth_1 == "Bearer test-x-bearer-secret"
    assert params_1["max_results"] == "10"
    assert params_1["tweet.fields"] == "created_at,author_id,text"
    assert "expansions" not in params_1
    assert "user.fields" not in params_1
    assert "since_id" not in params_1
    assert "(from:tier10k OR" in params_1["query"] and "-is:retweet -is:reply" in params_1["query"]
    assert db.get_x_since_id() == "1900000000000000250"

    # Poll 1: 6 posts ($0.030) + 8 one-time user ID bootstrap reads ($0.080) = $0.110 USD
    costs_1 = db.get_api_costs_breakdown()
    assert costs_1["x_today_usd"] == pytest.approx(0.110, rel=1e-4)
    assert costs_1["x_today_posts"] == 6

    # Immediate second refresh must respect x_poll_interval_minutes and issue zero X API requests
    inserted_throttled = await agg.refresh_news()
    assert inserted_throttled == 0
    assert len(search_requests) == 1

    # Forced next poll must pass highest since_id, reuse cached author_id map (0 /users/by calls!), and bill only $0.005
    inserted_2 = await agg.refresh_news(force_x=True)
    assert inserted_2 == 0
    assert len(users_requests) == 1
    assert len(search_requests) == 2
    assert search_requests[1][1]["since_id"] == "1900000000000000250"
    assert db.get_x_since_id() == "1900000000000000300"

    costs_2 = db.get_api_costs_breakdown()
    assert costs_2["x_today_usd"] == pytest.approx(0.115, rel=1e-4)
    assert costs_2["x_today_posts"] == 7
    assert db.get_today_api_cost_eur() == pytest.approx(costs_2["x_today_eur"], rel=1e-4)

    # Verify shared cache written atomically for sibling instances
    assert cache_file.exists()
    cache_payload = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cache_payload["poll_interval_minutes"] == 30
    assert len(cache_payload["items"]) == 6
    assert any(it["source"] == "[X-SOCIAL | @glassnodealerts]" for it in cache_payload["items"])

    # Verify asset mappings & [X-SOCIAL | @username] tagging in DB and Screener shortlist
    unseen_by_asset, _ = agg.get_unseen_news_by_asset(hours=24)
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("DOGE/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("BTC/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("TSLA", []))
    assert any(item["source"] == "[X-SOCIAL | @saylor]" for item in unseen_by_asset.get("MSTR", []))
    assert any(item["source"] == "[X-SOCIAL | @VitalikButerin]" for item in unseen_by_asset.get("ETH/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @brian_armstrong]" for item in unseen_by_asset.get("COIN", []))
    assert any(item["source"] == "[X-SOCIAL | @tier10k]" for item in unseen_by_asset.get("NVDA", []))
    assert any(item["source"] == "[X-SOCIAL | @glassnodealerts]" for item in unseen_by_asset.get("BTC/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @glassnodealerts]" for item in unseen_by_asset.get("ETH/USDT", []))

    snaps = {
        "BTC/USDT": {
            "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
            "price_usd": 95000.0, "max_leverage": 3.0, "market_open": True,
            "earnings_blackout": False, "change_1h_pct": 0.5, "change_24h_pct": 1.2,
            "timeframes": {"1h": {"volume_ratio": 1.2, "rsi_14": 55.0}, "15m": {}},
        }
    }
    sl = build_shortlist(snaps, open_positions=[], unseen_news_by_asset=unseen_by_asset, max_assets=8)
    assert len(sl) == 1
    assert any(line.startswith("[X-SOCIAL | @") and not line.startswith("[[") for line in sl[0]["news"])
    assert any(t.startswith("[X-SOCIAL |") for t in sl[0]["triggers"])

    # Sibling Coinbase Spot reader with empty x_bearer_token reads shared cache at 0.00 EUR cost
    cb_dir = tmp_path / "coinbase_reader"
    cb_dir.mkdir(parents=True, exist_ok=True)
    cb_settings = _make_settings(cb_dir, api_key="cb-key", limit_eur=1.0)
    cb_settings.trading_profile = "coinbase_spot"
    cb_settings.spot_long_only = True
    cb_settings.x_bearer_token = ""
    cb_settings.x_shared_cache_path = cache_file
    cb_db = Database(cb_dir / "cb.db")
    cb_agg = NewsAggregator(cb_db, cb_settings)
    monkeypatch.setattr(cb_agg, "_fetch_rss_feed", _empty_rss)

    cb_inserted_1 = await cb_agg.refresh_news()
    assert cb_inserted_1 == 6
    cb_inserted_2 = await cb_agg.refresh_news()
    assert cb_inserted_2 == 0  # Deduplicated by SHA-256
    assert cb_db.get_today_api_cost_eur() == 0.0
    cb_unseen, _ = cb_agg.get_unseen_news_by_asset(hours=24)
    assert any(it["source"] == "[X-SOCIAL | @tier10k]" for it in cb_unseen.get("SUI/USDT", []))
    assert "NVDA" not in cb_unseen  # Filtered to Coinbase universe
    cb_db.close()

    # Verify x_cost_backfill_v121 migration recalculates X costs from existing seen_news rows
    db.execute("DELETE FROM x_api_calls")
    db.execute("DELETE FROM bot_state WHERE key IN ('x_cost_backfill_v121', 'x_billed_resources_utc')")
    db.close()
    db_reopened = Database(tmp_path / "x_social.db")
    bf_costs = db_reopened.get_api_costs_breakdown()
    assert bf_costs["x_month_posts"] == 6
    assert bf_costs["x_month_usd"] == pytest.approx(6 * 0.005 + 6 * 0.010, rel=1e-4)
    assert db_reopened.get_state("x_cost_backfill_v121") == "done"
    db_reopened.close()


def test_spot_long_benchmark_normalization():
    from app.analytics import compute_spot_long_benchmark

    trades = [
        # CRYPTO LONG (3x leverage in sim: $100 -> $110 (+10%), margin $1000)
        # Normalized 1x Spot: gross=+$100, entry_fee=$4.00, exit_fee=1100*0.004=$4.40 -> net=+$91.60 (+9.16%)
        {
            "asset": "BTC/USDT",
            "asset_class": "CRYPTO",
            "side": "LONG",
            "entry_price": 100.0,
            "exit_price": 110.0,
            "margin_usd": 1000.0,
            "leverage": 3.0,
            "gross_pnl_usd": 300.0,
            "net_pnl_usd": 293.7,
        },
        # CRYPTO LONG loss ($100 -> $95 (-5%), margin $1000)
        # Normalized 1x Spot: gross=-$50, entry_fee=$4.00, exit_fee=950*0.004=$3.80 -> net=-$57.80 (-5.78%)
        {
            "asset": "ETH/USDT",
            "asset_class": "CRYPTO",
            "side": "LONG",
            "entry_price": 100.0,
            "exit_price": 95.0,
            "margin_usd": 1000.0,
            "leverage": 2.0,
            "gross_pnl_usd": -100.0,
            "net_pnl_usd": -104.68,
        },
        # CRYPTO SHORT — must be excluded from Spot-Long benchmark
        {
            "asset": "SOL/USDT",
            "asset_class": "CRYPTO",
            "side": "SHORT",
            "entry_price": 100.0,
            "exit_price": 80.0,
            "margin_usd": 1000.0,
            "leverage": 2.0,
            "gross_pnl_usd": 400.0,
            "net_pnl_usd": 395.0,
        },
        # STOCKS LONG — must be excluded from Spot-Long benchmark
        {
            "asset": "NVDA",
            "asset_class": "STOCKS",
            "side": "LONG",
            "entry_price": 100.0,
            "exit_price": 120.0,
            "margin_usd": 1000.0,
            "leverage": 4.0,
            "gross_pnl_usd": 800.0,
            "net_pnl_usd": 790.0,
        },
    ]

    res = compute_spot_long_benchmark(trades, initial_capital_usd=10000.0, spot_fee_rate=0.004)
    assert res["trades_count"] == 2
    assert res["win_rate_pct"] == 50.0
    expected_net = round(91.60 - 57.80, 2)
    assert res["net_pnl_usd"] == pytest.approx(expected_net, abs=0.01)
    assert res["net_pnl_pct"] == pytest.approx(round(expected_net / 10000.0 * 100.0, 2), abs=0.01)
    assert res["avg_return_per_trade_pct"] == pytest.approx(round((9.16 - 5.78) / 2.0, 2), abs=0.01)


@pytest.mark.asyncio
async def test_coinbase_spot_hard_short_block_1x_margin_and_fees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.universe import get_universe_for_profile

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_PROFILE", "coinbase_spot")
    settings = load_settings()
    assert settings.trading_profile == "coinbase_spot"
    assert settings.spot_long_only is True
    assert settings.initial_capital_usd == 1000.0
    assert settings.cycle_interval_minutes == 60
    assert settings.daily_api_cost_limit_eur == pytest.approx(0.80)
    assert settings.thinking_level == "MEDIUM"
    assert settings.max_position_equity_pct == pytest.approx(0.12)
    assert settings.fee_rate == pytest.approx(0.0040)
    assert settings.slippage_rate == pytest.approx(0.0005)
    assert settings.max_same_class_positions == 5
    assert settings.risk_off_skip_empty is True

    cb_universe, cb_map = get_universe_for_profile("coinbase_spot")
    assert len(cb_universe) == 10
    assert {"BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "ADA/USDT", "LINK/USDT", "AVAX/USDT", "NEAR/USDT", "SUI/USDT", "DOT/USDT"} == set(cb_map.keys())
    assert all(spec.max_leverage == 1.0 for spec in cb_universe)

    db = Database(tmp_path / "cb_engine.db")
    engine = TradingEngine(
        db,
        initial_capital_usd=settings.initial_capital_usd,
        trailing_stop_enabled=True,
        max_same_class_positions=settings.max_same_class_positions,
        earnings_blackout_hours=0,
        spot_long_only=settings.spot_long_only,
        max_position_equity_pct=settings.max_position_equity_pct,
        fee_rate=settings.fee_rate,
        slippage_rate=settings.slippage_rate,
        asset_map=cb_map,
    )

    snaps = {
        sym: {"asset": sym, "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 2.0}}}
        for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "SUI/USDT", "DOT/USDT", "NVDA")
    }
    now_t = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)

    # Hard blocks: SELL_SHORT, leverage != 1.0, >12% margin ($130 > $120), non-Coinbase asset (NVDA)
    blocked_orders = [
        {"action": "SELL_SHORT", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 105.0, "take_profit": 90.0, "confidence": 85, "reasoning": "Short test"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 2.0, "stop_loss": 92.0, "take_profit": 115.0, "confidence": 85, "reasoning": "Lev test"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 130.0, "leverage": 1.0, "stop_loss": 92.0, "take_profit": 115.0, "confidence": 85, "reasoning": "13% test"},
        {"action": "BUY_LONG", "asset": "NVDA", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 92.0, "take_profit": 115.0, "confidence": 85, "reasoning": "Stock test"},
    ]
    exe_b, rej_b = await engine.process_ai_decisions(blocked_orders, snaps, cycle_id=1, now_utc=now_t)
    assert len(exe_b) == 0
    assert len(rej_b) == 4
    assert "SHORT" in rej_b[0]["reason"]
    assert "1.0x" in rej_b[1]["reason"]
    assert "12%" in rej_b[2]["reason"]
    assert "10-Asset-Universum" in rej_b[3]["reason"]

    # Valid 1x Spot-Long trades up to 5 concurrent coins + exact 0.40% fee & 0.05% slippage check
    valid_orders = [
        {"action": "BUY_LONG", "asset": sym, "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 92.0, "take_profit": 118.0, "confidence": 82, "reasoning": f"Spot Long {sym}"}
        for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "SUI/USDT", "DOT/USDT")
    ]
    exe_v, rej_v = await engine.process_ai_decisions(valid_orders, snaps, cycle_id=2, now_utc=now_t)
    assert len(exe_v) == 5
    assert len(rej_v) == 0
    assert exe_v[0]["fees_usd"] == pytest.approx(0.40, abs=0.01)
    assert exe_v[0]["slippage_usd"] == pytest.approx(0.05, abs=0.01)
    db.close()


@pytest.mark.asyncio
async def test_coinbase_spot_risk_off_and_extreme_fear_ai_skip(tmp_path: Path):
    from app.universe import get_universe_for_profile

    settings = _make_settings(tmp_path, api_key="cb-key", limit_eur=1.0)
    settings.trading_profile = "coinbase_spot"
    settings.spot_long_only = True
    settings.max_position_equity_pct = 0.12
    settings.fee_rate = 0.0040
    settings.slippage_rate = 0.0005
    settings.max_same_class_positions = 5
    settings.risk_off_skip_empty = True
    settings.x_shared_cache_path = tmp_path / "missing_cache.json"

    _, cb_map = get_universe_for_profile("coinbase_spot")
    db = Database(tmp_path / "cb_skip.db")
    engine = TradingEngine(
        db,
        initial_capital_usd=1000.0,
        trailing_stop_enabled=True,
        max_same_class_positions=5,
        earnings_blackout_hours=0,
        spot_long_only=True,
        max_position_equity_pct=0.12,
        fee_rate=0.0040,
        slippage_rate=0.0005,
        asset_map=cb_map,
    )
    market_data = MarketDataService(settings)
    news_agg = NewsAggregator(db, settings)
    analytics = AnalyticsService(db, engine, settings)

    fake_snaps = {
        "BTC/USDT": {
            "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
            "price_usd": 90000.0, "max_leverage": 1.0, "market_open": True,
            "earnings_blackout": False, "change_1h_pct": -3.2, "change_24h_pct": -6.5,
            "timeframes": {"1h": {"volume_ratio": 2.4, "rsi_14": 26.0, "atr_14": 1500.0}, "15m": {}},
        }
    }

    async def _fake_refresh_snaps():
        market_data._latest_snapshots = fake_snaps
        market_data._last_snapshot_at = "2026-12-10T15:00:00+00:00"
        return fake_snaps

    async def _fake_refresh_news():
        return 0

    ai_calls = {"n": 0}

    class DummyAITrader:
        async def run_trading_cycle(self, **kwargs):
            ai_calls["n"] += 1
            return {
                "decisions": [{"action": "HOLD", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 0.0, "take_profit": 0.0, "confidence": 50, "reasoning": "Hold"}],
                "model_used": "gemini-3.1-pro-preview",
                "usage": {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 0, "cost_usd": 0.001, "cost_eur": 0.0009},
            }

    market_data.refresh_all_snapshots = _fake_refresh_snaps  # type: ignore[method-assign]
    news_agg.refresh_news = _fake_refresh_news  # type: ignore[method-assign]
    sched = TradingScheduler(
        settings=settings,
        db=db,
        market_data=market_data,
        news=news_agg,
        engine=engine,
        ai_trader=DummyAITrader(),  # type: ignore[arg-type]
        analytics=analytics,
    )

    # 1. Default risk_off_skip_empty=False: RISK_OFF + Extreme Fear still analyzes & trades actively
    settings.risk_off_skip_empty = False
    market_data._macro_regime = {"regime": "RISK_OFF", "fear_greed_value": 12}
    res0 = await sched.run_trading_cycle("SCHEDULED")
    assert res0["status"] == "COMPLETED"
    assert ai_calls["n"] == 1

    # 2. Opt-in risk_off_skip_empty=True: RISK_OFF + 0 open positions -> SCHEDULED skips Gemini completely (0.00 EUR)
    settings.risk_off_skip_empty = True
    market_data._macro_regime = {"regime": "RISK_OFF", "fear_greed_value": 20}
    res1 = await sched.run_trading_cycle("SCHEDULED")
    assert res1["status"] == "RISK_OFF_SKIP"
    assert res1["cost_eur"] == 0.0
    assert res1["message"] == "RISK_OFF – Spot-Long-Only wartet in Cash"
    assert ai_calls["n"] == 1

    # 3. Opt-in risk_off_skip_empty=True: Crypto Fear & Greed <= 15 + 0 open positions -> SCHEDULED skips Gemini
    market_data._macro_regime = {"regime": "NEUTRAL", "fear_greed_value": 14}
    res2 = await sched.run_trading_cycle("SCHEDULED")
    assert res2["status"] == "RISK_OFF_SKIP"
    assert ai_calls["n"] == 1

    # 4. MANUAL cycle must NEVER skip even if opt-in risk_off_skip_empty=True and F&G <= 15
    market_data._macro_regime = {"regime": "RISK_OFF", "fear_greed_value": 5}
    res_manual = await sched.run_trading_cycle("MANUAL")
    assert res_manual["status"] == "COMPLETED"
    assert ai_calls["n"] == 2

    # 5. With 1 open position even during RISK_OFF -> MUST still invoke Gemini to manage/protect open position
    await engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 85000.0, "take_profit": 102000.0, "confidence": 80, "reasoning": "Test"}],
        fake_snaps,
        cycle_id=10,
        now_utc=datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc),
    )
    market_data._macro_regime = {"regime": "RISK_OFF", "fear_greed_value": 12}
    res3 = await sched.run_trading_cycle("SCHEDULED")
    assert res3["status"] == "COMPLETED"
    assert ai_calls["n"] == 3
    db.close()


def test_config_exposes_gemini_api_key_in_options(tmp_path: Path):
    import yaml
    from app.ai_trader import AITrader

    cfg_path = Path(__file__).resolve().parent.parent / "config.yaml"
    if not cfg_path.exists():
        return
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    opt_keys = list(cfg["options"].keys())
    assert opt_keys[0] == "gemini_api_key"
    assert cfg["options"]["gemini_model"] == "gemini-3.8-flash"
    assert cfg["options"]["x_accounts"] == "tier10k,whale_alert,lookonchain,glassnodealerts"
    assert set(opt_keys) == set(cfg["schema"].keys())

    candidates = AITrader(_make_settings(tmp_path))._model_candidates()
    assert "gemini-3.8-flash" in candidates
    assert "gemini-2.5-flash" in candidates
    assert "gemini-2.5-pro" not in candidates


@pytest.mark.asyncio
async def test_v140_min_tp_4x_roundtrip_cost_rejection(tmp_path: Path):
    from app.universe import get_universe_for_profile

    now_t = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)

    # 1. Multi-Asset profile (0.10% fee + 0.02% slip -> 0.24% roundtrip -> min 4x TP = 0.96%)
    ma_db = Database(tmp_path / "ma_min_tp.db")
    ma_engine = TradingEngine(
        ma_db,
        initial_capital_usd=10000.0,
        fee_rate=0.001,
        slippage_rate=0.0002,
    )
    snaps = {
        sym: {"asset": sym, "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 1.0}}}
        for sym in ("BTC/USDT", "ETH/USDT")
    }
    bad_ma = [
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 1.0, "stop_loss": 98.0, "take_profit": 100.90, "confidence": 80, "reasoning": "Too small TP long"},
        {"action": "SELL_SHORT", "asset": "ETH/USDT", "margin_usd": 1000.0, "leverage": 1.0, "stop_loss": 102.0, "take_profit": 99.10, "confidence": 80, "reasoning": "Too small TP short"},
    ]
    exe_bad_ma, rej_bad_ma = await ma_engine.process_ai_decisions(bad_ma, snaps, cycle_id=1, now_utc=now_t)
    assert len(exe_bad_ma) == 0
    assert len(rej_bad_ma) == 2
    assert all("4x Roundtrip-Kosten" in r["reason"] for r in rej_bad_ma)

    ok_ma = [
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 1.0, "stop_loss": 98.0, "take_profit": 101.5, "confidence": 82, "reasoning": "Valid TP long"},
        {"action": "SELL_SHORT", "asset": "ETH/USDT", "margin_usd": 1000.0, "leverage": 1.0, "stop_loss": 102.0, "take_profit": 98.5, "confidence": 82, "reasoning": "Valid TP short"},
    ]
    exe_ok_ma, rej_ok_ma = await ma_engine.process_ai_decisions(ok_ma, snaps, cycle_id=2, now_utc=now_t)
    assert len(exe_ok_ma) == 2 and len(rej_ok_ma) == 0
    ma_db.close()

    # 2. Coinbase Spot profile (0.40% fee + 0.05% slip -> 0.90% roundtrip -> min 4x TP = 3.60%)
    _, cb_map = get_universe_for_profile("coinbase_spot")
    cb_db = Database(tmp_path / "cb_min_tp.db")
    cb_engine = TradingEngine(
        cb_db,
        initial_capital_usd=1000.0,
        spot_long_only=True,
        max_position_equity_pct=0.12,
        fee_rate=0.0040,
        slippage_rate=0.0005,
        max_same_class_positions=5,
        asset_map=cb_map,
    )
    exe_bad_cb, rej_bad_cb = await cb_engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 97.0, "take_profit": 103.0, "confidence": 80, "reasoning": "TP +3% < 3.60%"}],
        snaps,
        cycle_id=1,
        now_utc=now_t,
    )
    assert len(exe_bad_cb) == 0 and len(rej_bad_cb) == 1
    assert "4x Roundtrip-Kosten" in rej_bad_cb[0]["reason"]

    exe_ok_cb, rej_ok_cb = await cb_engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 97.5, "take_profit": 104.5, "confidence": 84, "reasoning": "TP +4.5% valid"}],
        snaps,
        cycle_id=2,
        now_utc=now_t,
    )
    assert len(exe_ok_cb) == 1 and len(rej_ok_cb) == 0
    cb_db.close()


@pytest.mark.asyncio
async def test_v140_cost_break_even_guard_on_update_sl_tp(tmp_path: Path):
    from app.universe import get_universe_for_profile

    now_t = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
    _, cb_map = get_universe_for_profile("coinbase_spot")

    # 1. LONG Cost-Break-Even guard (Coinbase Spot: entry ~ 100.05, BE offset = 0.010 -> ~101.0505)
    cb_db = Database(tmp_path / "be_long.db")
    cb_engine = TradingEngine(
        cb_db,
        initial_capital_usd=1000.0,
        spot_long_only=True,
        max_position_equity_pct=0.12,
        fee_rate=0.0040,
        slippage_rate=0.0005,
        max_same_class_positions=5,
        asset_map=cb_map,
    )
    snaps = {"BTC/USDT": {"asset": "BTC/USDT", "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 1.5}}}}
    exe, rej = await cb_engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 106.0, "confidence": 85, "reasoning": "Open"}],
        snaps,
        cycle_id=1,
        now_utc=now_t,
    )
    assert len(exe) == 1 and len(rej) == 0

    pos = cb_db.get_open_positions()[0]
    entry_px = float(pos["entry_price"])
    cost_be = cb_engine.calc_cost_break_even_price("LONG", entry_px)
    assert cost_be > entry_px

    snaps["BTC/USDT"]["price_usd"] = 103.0
    # Moving SL to 99.5 or gross 0% (entry_px) must be blocked; TP-only update with unchanged SL=96.0 must pass; SL >= cost_be must pass
    up_orders = [
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 99.5, "take_profit": 106.0, "confidence": 80, "reasoning": "Bad sub-BE tighten"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": entry_px, "take_profit": 106.0, "confidence": 80, "reasoning": "Gross BE trap"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 108.0, "confidence": 80, "reasoning": "TP only update"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": round_price(cost_be + 0.5), "take_profit": 108.0, "confidence": 85, "reasoning": "Valid above cost BE"},
    ]
    exe_up, rej_up = await cb_engine.process_ai_decisions(up_orders, snaps, cycle_id=2, now_utc=now_t)
    assert len(rej_up) == 2
    assert all("Kosten-Break-Even-Schutz" in r["reason"] for r in rej_up)
    assert len(exe_up) == 2
    assert exe_up[0]["take_profit"] == 108.0 and exe_up[0]["stop_loss"] == 96.0
    assert exe_up[1]["stop_loss"] == round_price(cost_be + 0.5)
    cb_db.close()

    # 2. SHORT Cost-Break-Even guard (Multi-Asset)
    ma_db = Database(tmp_path / "be_short.db")
    ma_engine = TradingEngine(ma_db, initial_capital_usd=10000.0, fee_rate=0.001, slippage_rate=0.0002)
    ma_snaps = {"ETH/USDT": {"asset": "ETH/USDT", "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 1.5}}}}
    exe_s, rej_s = await ma_engine.process_ai_decisions(
        [{"action": "SELL_SHORT", "asset": "ETH/USDT", "margin_usd": 1000.0, "leverage": 1.0, "stop_loss": 103.0, "take_profit": 95.0, "confidence": 85, "reasoning": "Open short"}],
        ma_snaps,
        cycle_id=1,
        now_utc=now_t,
    )
    assert len(exe_s) == 1 and len(rej_s) == 0

    s_pos = ma_db.get_open_positions()[0]
    s_entry = float(s_pos["entry_price"])
    s_cost_be = ma_engine.calc_cost_break_even_price("SHORT", s_entry)
    assert s_cost_be < s_entry

    ma_snaps["ETH/USDT"]["price_usd"] = 97.5
    s_updates = [
        {"action": "UPDATE_SL_TP", "asset": "ETH/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 100.0, "take_profit": 95.0, "confidence": 80, "reasoning": "Sub-cost BE short"},
        {"action": "UPDATE_SL_TP", "asset": "ETH/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": round_price(s_cost_be - 0.5), "take_profit": 95.0, "confidence": 85, "reasoning": "Valid below cost BE"},
    ]
    exe_su, rej_su = await ma_engine.process_ai_decisions(s_updates, ma_snaps, cycle_id=2, now_utc=now_t)
    assert len(rej_su) == 1 and "Kosten-Break-Even-Schutz" in rej_su[0]["reason"]
    assert len(exe_su) == 1 and exe_su[0]["stop_loss"] == round_price(s_cost_be - 0.5)
    ma_db.close()


@pytest.mark.asyncio
async def test_v140_stop_loss_cooldown_240_minutes(tmp_path: Path):
    from app.universe import get_universe_for_profile

    _, cb_map = get_universe_for_profile("coinbase_spot")
    db = Database(tmp_path / "sl_cooldown.db")
    engine = TradingEngine(
        db,
        initial_capital_usd=1000.0,
        spot_long_only=True,
        max_position_equity_pct=0.12,
        fee_rate=0.0040,
        slippage_rate=0.0005,
        max_same_class_positions=5,
        asset_map=cb_map,
        stop_loss_cooldown_minutes=240,
    )
    snaps = {
        sym: {"asset": sym, "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 1.5}}}
        for sym in ("ETH/USDT", "BTC/USDT")
    }
    t_open = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    exe_o, _ = await engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "ETH/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 106.0, "confidence": 80, "reasoning": "Entry"}],
        snaps,
        cycle_id=1,
        now_utc=t_open,
    )
    assert len(exe_o) == 1

    # Trigger STOP_LOSS via monitor_positions and verify persisted cooldown timestamp
    closed = await engine.monitor_positions({"ETH/USDT": 95.0}, now_utc=t_open + timedelta(minutes=30))
    assert len(closed) == 1 and closed[0]["close_reason"] == "STOP_LOSS"

    sl_raw = db.get_state("stop_loss_cooldown:ETH/USDT")
    assert sl_raw
    sl_time = datetime.fromisoformat(sl_raw)
    if sl_time.tzinfo is None:
        sl_time = sl_time.replace(tzinfo=timezone.utc)

    # 1. Re-entry on ETH/USDT at +120 min must be rejected by 240-min cooldown
    exe_120, rej_120 = await engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "ETH/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 106.0, "confidence": 85, "reasoning": "Re-entry chase"}],
        snaps,
        cycle_id=2,
        now_utc=sl_time + timedelta(minutes=120),
    )
    assert len(exe_120) == 0 and len(rej_120) == 1
    assert "Stop-Loss-Cooldown" in rej_120[0]["reason"]

    # 2. Different asset BTC/USDT at +10 min must be allowed
    exe_btc, rej_btc = await engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 106.0, "confidence": 85, "reasoning": "Other asset OK"}],
        snaps,
        cycle_id=3,
        now_utc=sl_time + timedelta(minutes=10),
    )
    assert len(exe_btc) == 1 and len(rej_btc) == 0

    # 3. Re-entry on ETH/USDT at +241 min must succeed
    exe_241, rej_241 = await engine.process_ai_decisions(
        [{"action": "BUY_LONG", "asset": "ETH/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 96.0, "take_profit": 106.0, "confidence": 85, "reasoning": "After 4h cooldown"}],
        snaps,
        cycle_id=4,
        now_utc=sl_time + timedelta(minutes=241),
    )
    assert len(exe_241) == 1 and len(rej_241) == 0
    db.close()


@pytest.mark.asyncio
async def test_v140_daily_review_passes_spot_long_only_context_and_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.ai_trader import AITrader

    captured: list[tuple[str, dict]] = []

    def _fake_generate(self, system_instruction: str, user_payload_json: str, response_schema):
        captured.append((system_instruction, json.loads(user_payload_json)))
        return (
            {
                "summary": "Review summary",
                "main_mistakes": [],
                "best_decision": "Cash erhalten",
                "x_social_feedback": "Neutral",
                "lessons_learned": ["Kein Overtrading", "4h-Trend abwarten", "Keine Time-Stops"],
            },
            "gemini-3.8-flash",
            None,
        )

    monkeypatch.setattr(AITrader, "_generate_structured_sync", _fake_generate)

    # 1. Coinbase Spot (spot_long_only=True)
    cb_settings = _make_settings(tmp_path)
    cb_settings.trading_profile = "coinbase_spot"
    cb_settings.spot_long_only = True
    cb_settings.fee_rate = 0.0040
    cb_settings.slippage_rate = 0.0005
    cb_trader = AITrader(cb_settings)
    await cb_trader.run_daily_review(
        review_date="2026-12-14",
        portfolio_summary={"total_equity_usd": 1000.0, "cash_usd": 1000.0},
        trades_today=[],
        open_positions=[],
        cycles_today=[],
        eurusd_rate=1.09,
    )
    sys_cb, payload_cb = captured[0]
    assert payload_cb["trading_profile"] == "coinbase_spot"
    assert payload_cb["spot_long_only"] is True
    assert payload_cb["roundtrip_cost_pct"] == 0.9
    assert payload_cb["allowed_sides"] == ["LONG"]
    assert "NIEMALS Short-Trades" in sys_cb
    assert "Time-Stops" in sys_cb

    # 2. Multi-Asset (spot_long_only=False)
    ma_settings = _make_settings(tmp_path)
    ma_settings.trading_profile = "multi_asset"
    ma_settings.spot_long_only = False
    ma_settings.fee_rate = 0.0010
    ma_settings.slippage_rate = 0.0002
    ma_trader = AITrader(ma_settings)
    await ma_trader.run_daily_review(
        review_date="2026-12-14",
        portfolio_summary={"total_equity_usd": 10000.0, "cash_usd": 10000.0},
        trades_today=[],
        open_positions=[],
        cycles_today=[],
        eurusd_rate=1.09,
    )
    _, payload_ma = captured[1]
    assert payload_ma["trading_profile"] == "multi_asset"
    assert payload_ma["spot_long_only"] is False
    assert payload_ma["roundtrip_cost_pct"] == 0.24
    assert payload_ma["allowed_sides"] == ["LONG", "SHORT"]


@pytest.mark.asyncio
async def test_v140_tradfi_closed_market_prompt_marker_and_update_sl_tp_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.ai_trader import AITrader

    # 1. Verify AITrader marks closed TradFi positions cleanly and leaves open crypto unmarked
    captured_payloads: list[dict] = []

    def _fake_generate(self, system_instruction: str, user_payload_json: str, response_schema):
        captured_payloads.append(json.loads(user_payload_json))
        return ([], "gemini-3.8-flash", None)

    monkeypatch.setattr(AITrader, "_generate_structured_sync", _fake_generate)
    trader = AITrader(_make_settings(tmp_path))
    await trader.run_trading_cycle(
        portfolio_summary={"total_equity_usd": 10000.0, "cash_usd": 8000.0, "open_positions_count": 2, "daily_pnl_pct": 0.0, "circuit_breaker_active": False},
        open_positions=[
            {
                "asset": "SPY", "asset_class": "INDICES", "side": "LONG",
                "entry_price": 590.0, "current_price": 592.0, "margin_usd": 1000.0,
                "leverage": 1.0, "stop_loss": 580.0, "initial_stop_loss": 580.0,
                "take_profit": 620.0, "trailing_active": 0, "unrealized_pnl_usd": 3.39,
                "opened_at": "2026-12-11T15:00:00+00:00", "market_open": False,
            },
            {
                "asset": "BTC/USDT", "asset_class": "CRYPTO", "side": "LONG",
                "entry_price": 90000.0, "current_price": 91000.0, "margin_usd": 1000.0,
                "leverage": 1.0, "stop_loss": 87000.0, "initial_stop_loss": 87000.0,
                "take_profit": 98000.0, "trailing_active": 0, "unrealized_pnl_usd": 11.11,
                "opened_at": "2026-12-12T10:00:00+00:00", "market_open": True,
            },
        ],
        shortlist=[],
        recent_lessons=[],
        eurusd_rate=1.09,
    )
    pos_spy, pos_btc = captured_payloads[0]["offene_positionen"]
    assert pos_spy["market_open"] is False
    assert pos_spy["status_hinweis"] == "[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]"
    assert pos_btc["market_open"] is True
    assert "status_hinweis" not in pos_btc

    # 2. Verify TradingScheduler drops UPDATE_SL_TP for closed TradFi BEFORE process_ai_decisions
    settings = _make_settings(tmp_path)
    settings.x_shared_cache_path = tmp_path / "missing_cache.json"
    db = Database(tmp_path / "tradfi_filter.db")
    engine = TradingEngine(db, initial_capital_usd=10000.0)
    market_data = MarketDataService(settings)
    news_agg = NewsAggregator(db, settings)
    analytics = AnalyticsService(db, engine, settings)

    db.execute(
        """
        INSERT INTO positions (
            asset, asset_class, side, status, entry_price, current_price,
            quantity, margin_usd, leverage, notional_usd, stop_loss, take_profit,
            liquidation_price, entry_fee_usd, entry_slippage_usd, confidence,
            ai_reasoning, opened_at, initial_stop_loss, peak_favorable_price
        ) VALUES ('SPY', 'INDICES', 'LONG', 'OPEN', 590.0, 592.0, 1.69, 1000.0, 1.0, 1000.0,
                  580.0, 620.0, 100.0, 1.0, 0.2, 80, 'Weekend TradFi', '2026-12-11T15:00:00+00:00', 580.0, 592.0)
        """
    )

    closed_snaps = {
        "SPY": {
            "asset": "SPY", "name": "S&P 500 ETF", "asset_class": "INDICES",
            "price_usd": 592.0, "max_leverage": 5.0, "market_open": False,
            "market_note": "Wochenende (geschlossen)", "earnings_blackout": False,
            "change_1h_pct": 0.0, "change_24h_pct": 0.1,
            "timeframes": {"1h": {"volume_ratio": 1.0, "rsi_14": 52.0, "atr_14": 4.0}, "15m": {}},
        }
    }

    async def _fake_snaps():
        market_data._latest_snapshots = closed_snaps
        market_data._last_snapshot_at = "2026-12-12T14:00:00+00:00"
        return closed_snaps

    async def _fake_news():
        return 0

    class WeekendDummyAI:
        async def run_trading_cycle(self, **kwargs):
            # Also confirm scheduler passed status_hinweis down into run_trading_cycle
            spy_pos = next(p for p in kwargs["open_positions"] if p["asset"] == "SPY")
            assert spy_pos["market_open"] is False
            assert spy_pos["market_status_note"] == "[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]"
            return {
                "decisions": [
                    {
                        "action": "UPDATE_SL_TP",
                        "asset": "SPY",
                        "margin_usd": 0.0,
                        "leverage": 1.0,
                        "stop_loss": 589.0,
                        "take_profit": 625.0,
                        "confidence": 80,
                        "reasoning": "Should be dropped before execution",
                    }
                ],
                "model_used": "gemini-3.8-flash",
                "usage": {"input_tokens": 50, "output_tokens": 10, "thinking_tokens": 0, "cost_usd": 0.001, "cost_eur": 0.0009},
            }

    market_data.refresh_all_snapshots = _fake_snaps  # type: ignore[method-assign]
    news_agg.refresh_news = _fake_news  # type: ignore[method-assign]
    sched = TradingScheduler(
        settings=settings,
        db=db,
        market_data=market_data,
        news=news_agg,
        engine=engine,
        ai_trader=WeekendDummyAI(),  # type: ignore[arg-type]
        analytics=analytics,
    )

    res = await sched.run_trading_cycle("MANUAL")
    assert res["status"] == "COMPLETED"
    assert res["rejected"] == []
    assert res["executed"] == []
    spy_after = db.get_open_positions()[0]
    assert spy_after["stop_loss"] == 580.0
    db.close()


def test_v140_sharpe_ratio_14_day_threshold_and_annualization():
    import math
    from app.analytics import compute_sharpe_ratio

    start = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    # 13 distinct days (even with multiple snapshots per day) -> must return "n/a (<14 Tage)"
    snaps_13: list[dict] = []
    eq = 1000.0
    for d in range(13):
        day_dt = start + timedelta(days=d)
        eq *= 1.012 if d % 2 == 0 else 0.996
        snaps_13.append({"timestamp": day_dt.isoformat(), "total_equity_usd": round(eq - 2.0, 2)})
        snaps_13.append({"timestamp": (day_dt + timedelta(hours=6)).isoformat(), "total_equity_usd": round(eq, 2)})
    assert compute_sharpe_ratio(snaps_13, [], is_crypto_only=True) == "n/a (<14 Tage)"
    assert compute_sharpe_ratio(snaps_13, [], is_crypto_only=False) == "n/a (<14 Tage)"

    # 14 distinct days -> must return annualized float using sqrt(365) vs sqrt(252)
    snaps_14 = list(snaps_13) + [
        {"timestamp": (start + timedelta(days=13)).isoformat(), "total_equity_usd": round(eq * 1.015, 2)}
    ]
    sharpe_crypto = compute_sharpe_ratio(snaps_14, [], is_crypto_only=True)
    sharpe_multi = compute_sharpe_ratio(snaps_14, [], is_crypto_only=False)
    assert isinstance(sharpe_crypto, float) and sharpe_crypto > 0
    assert isinstance(sharpe_multi, float) and sharpe_multi > 0
    assert sharpe_crypto / sharpe_multi == pytest.approx(math.sqrt(365.0 / 252.0), abs=0.02)


def test_v140_whale_alert_bearish_exchange_inflow_annotation(tmp_path: Path):
    from app.news import BEARISH_INFLOW_TAG, annotate_x_social_title

    btc_inflow = annotate_x_social_title("1,500 #BTC transferred from unknown wallet to #Coinbase", "whale_alert")
    eth_inflow = annotate_x_social_title("8,000 #ETH deposited to #Binance", "whale_alert")
    sol_inflow = annotate_x_social_title("200,000 #SOL transferred from unknown wallet to #Kraken", "whale_alert")
    assert btc_inflow.startswith(f"{BEARISH_INFLOW_TAG} ")
    assert eth_inflow.startswith(f"{BEARISH_INFLOW_TAG} ")
    assert sol_inflow.startswith(f"{BEARISH_INFLOW_TAG} ")

    # Non-inflows (outflow, stablecoin, other username) must not be annotated
    assert BEARISH_INFLOW_TAG not in annotate_x_social_title("1,500 #BTC transferred from #Coinbase to unknown wallet", "whale_alert")
    assert BEARISH_INFLOW_TAG not in annotate_x_social_title("50,000,000 #USDT transferred from unknown wallet to #Binance", "whale_alert")
    assert BEARISH_INFLOW_TAG not in annotate_x_social_title("1,500 #BTC transferred from unknown wallet to #Coinbase", "lookonchain")

    # Shared cache reader also annotates unannotated whale_alert inflow entries
    cache_file = tmp_path / "shared_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-14T12:00:00+00:00",
                "items": [
                    {
                        "news_hash": "wa-btc-1",
                        "title": "2,200 #BTC (200M USD) transferred from unknown wallet to #Coinbase",
                        "source": "[X-SOCIAL | @whale_alert]",
                        "url": "https://x.com/whale_alert/status/1",
                        "matched_assets": ["BTC/USDT"],
                        "published_at": "2026-12-14T11:55:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    settings = _make_settings(tmp_path)
    settings.x_shared_cache_path = cache_file
    db = Database(tmp_path / "wa_cache.db")
    agg = NewsAggregator(db, settings)
    items = agg._read_shared_x_cache()
    assert len(items) == 1
    assert items[0]["title"].startswith(f"{BEARISH_INFLOW_TAG} ")
    assert "BTC/USDT" in items[0]["matched_assets"]
    db.close()


