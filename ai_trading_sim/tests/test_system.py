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

    # 2. AI UPDATE_SL_TP anti-widening guard & valid raise
    up_orders = [
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 94.0, "take_profit": 125.0, "confidence": 80, "reasoning": "Illegal widen"},
        {"action": "UPDATE_SL_TP", "asset": "BTC/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 98.0, "take_profit": 125.0, "confidence": 80, "reasoning": "Tighten SL"},
    ]
    exe_up, rej_up = await engine.process_ai_decisions(up_orders, snaps, cycle_id=2, now_utc=wed_open)
    assert len(rej_up) == 1 and "Anti-Widening" in rej_up[0]["reason"]
    assert len(exe_up) == 1 and exe_up[0]["stop_loss"] == 98.0

    # 3. Auto Break-Even & ATR Trailing-Stop on ETH/USDT (Entry=100, ATR=2.0 -> +2.2*ATR=104.4 -> trail SL=105.0 - 3.0=102.0)
    await engine.monitor_positions({"BTC/USDT": 100.5, "ETH/USDT": 105.0}, now_utc=wed_open)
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
    upd = await engine.manual_update_sl_tp(btc_pos["id"], 99.0, 118.0, current_price=100.5)
    assert upd["stop_loss"] == 99.0
    mclose = await engine.manual_close_position(btc_pos["id"], exit_price=101.0)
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
        assert h["version"] == "1.2.1"

        static_resp = client.get("/static/app.js?v=1.2.1")
        assert static_resp.status_code == 200
        assert "no-cache" in static_resp.headers.get("cache-control", "")

        dash = client.get("/api/dashboard").json()
        assert "macro_regime" in dash
        assert "x_social_enabled" in dash["system"]
        assert "x_today_eur" in dash["api_costs"]
        assert "gemini_today_eur" in dash["api_costs"]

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

    captured_requests: list[tuple[str, dict[str, str], str]] = []
    call_round = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.startswith("https://api.x.com/2/tweets/search/recent"):
            call_round["n"] += 1
            captured_requests.append(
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
                                "author_id": "2",
                                "text": "JUST IN: NVIDIA announces next-gen AI cluster $NVDA",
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
                        ],
                        "includes": {
                            "users": [
                                {"id": "1", "username": "elonmusk"},
                                {"id": "2", "username": "WatcherGuru"},
                                {"id": "3", "username": "saylor"},
                                {"id": "4", "username": "VitalikButerin"},
                                {"id": "5", "username": "brian_armstrong"},
                            ]
                        },
                        "meta": {"newest_id": "1900000000000000250", "result_count": 5},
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
                    "includes": {"users": [{"id": "1", "username": "elonmusk"}]},
                    "meta": {"newest_id": "1900000000000000300", "result_count": 1},
                },
            )
        return httpx.Response(404)

    settings = _make_settings(tmp_path)
    settings.x_bearer_token = "test-x-bearer-secret"
    settings.x_poll_interval_minutes = 20

    accounts = parse_x_accounts(settings.x_accounts)
    assert len(accounts) == 10
    q = build_x_search_query(accounts)
    assert q.startswith("(from:WatcherGuru OR ")
    assert q.endswith("-is:retweet -is:reply")

    db = Database(tmp_path / "x_social.db")
    agg = NewsAggregator(db, settings)

    # Bypass external RSS calls in this isolated unit test; route AsyncClient through MockTransport
    async def _empty_rss(*_args, **_kwargs):
        return []

    monkeypatch.setattr(agg, "_fetch_rss_feed", _empty_rss)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.news.httpx.AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **kw),
    )

    inserted_1 = await agg.refresh_news()
    assert inserted_1 == 5
    assert len(captured_requests) == 1

    _, params_1, auth_1 = captured_requests[0]
    assert auth_1 == "Bearer test-x-bearer-secret"
    assert params_1["max_results"] == "20"
    assert params_1["tweet.fields"] == "created_at,author_id,text"
    assert params_1["expansions"] == "author_id"
    assert params_1["user.fields"] == "username"
    assert "since_id" not in params_1
    assert "(from:WatcherGuru OR" in params_1["query"] and "-is:retweet -is:reply" in params_1["query"]
    assert db.get_x_since_id() == "1900000000000000250"

    # Poll 1: 5 unique posts ($0.025) + 5 unique users ($0.050) = $0.075 USD
    costs_1 = db.get_api_costs_breakdown()
    assert costs_1["x_today_usd"] == pytest.approx(0.075, rel=1e-4)
    assert costs_1["x_today_posts"] == 5
    assert costs_1["x_today_calls"] == 1

    # Immediate second refresh must respect x_poll_interval_minutes and issue zero X API requests
    inserted_throttled = await agg.refresh_news()
    assert inserted_throttled == 0
    assert len(captured_requests) == 1

    # Forced next poll must pass highest since_id and deduplicate identical text via seen_news SHA-256
    # Poll 2 returns 1 new post ID from already-seen @elonmusk -> bills only $0.005 (0 user reads)
    inserted_2 = await agg.refresh_news(force_x=True)
    assert inserted_2 == 0
    assert len(captured_requests) == 2
    assert captured_requests[1][1]["since_id"] == "1900000000000000250"
    assert db.get_x_since_id() == "1900000000000000300"

    costs_2 = db.get_api_costs_breakdown()
    assert costs_2["x_today_usd"] == pytest.approx(0.080, rel=1e-4)
    assert costs_2["x_today_posts"] == 6
    assert costs_2["x_today_calls"] == 2
    assert db.get_today_api_cost_eur() == pytest.approx(costs_2["x_today_eur"], rel=1e-4)

    # Verify asset mappings & [X-SOCIAL | @username] tagging in DB and Screener shortlist
    unseen_by_asset, _ = agg.get_unseen_news_by_asset(hours=24)
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("DOGE/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("BTC/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @elonmusk]" for item in unseen_by_asset.get("TSLA", []))
    assert any(item["source"] == "[X-SOCIAL | @saylor]" for item in unseen_by_asset.get("MSTR", []))
    assert any(item["source"] == "[X-SOCIAL | @VitalikButerin]" for item in unseen_by_asset.get("ETH/USDT", []))
    assert any(item["source"] == "[X-SOCIAL | @brian_armstrong]" for item in unseen_by_asset.get("COIN", []))
    assert any(item["source"] == "[X-SOCIAL | @WatcherGuru]" for item in unseen_by_asset.get("NVDA", []))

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
    assert any(line.startswith("[X-SOCIAL | @elonmusk]") and not line.startswith("[[") for line in sl[0]["news"])
    assert any(t.startswith("[X-SOCIAL |") for t in sl[0]["triggers"])

    # Verify x_cost_backfill_v121 migration recalculates X costs from existing seen_news rows
    db.execute("DELETE FROM x_api_calls")
    db.execute("DELETE FROM bot_state WHERE key IN ('x_cost_backfill_v121', 'x_billed_resources_utc')")
    db.close()
    db_reopened = Database(tmp_path / "x_social.db")
    bf_costs = db_reopened.get_api_costs_breakdown()
    assert bf_costs["x_month_posts"] == 5
    # 5 posts ($0.025) + 5 distinct users ($0.050) = $0.075
    assert bf_costs["x_month_usd"] == pytest.approx(0.075, rel=1e-4)
    assert db_reopened.get_state("x_cost_backfill_v121") == "done"
    db_reopened.close()

