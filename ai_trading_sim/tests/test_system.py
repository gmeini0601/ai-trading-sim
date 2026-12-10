from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.ai_trader import AIOrderDecision, AITrader, DailyReviewOutput, calculate_gemini_cost
from app.analytics import AnalyticsService
from app.database import Database
from app.market_data import MarketDataService, compute_timeframe_indicators
from app.news import NewsAggregator, compute_news_hash, match_assets_for_headline
from app.scheduler import TradingScheduler
from app.screener import build_shortlist
from app.settings import Settings, load_settings
from app.trading_engine import TradingEngine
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

    # 2026-12-09 is a Wednesday: 16:00 UTC == 11:00 AM ET (NYSE Open) == 17:00 CET (XETRA Open)
    wed_open = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)
    assert is_market_open("BTC/USDT", wed_open)[0] is True
    assert is_market_open("NVDA", wed_open)[0] is True
    assert is_market_open("RHM.DE", wed_open)[0] is True

    # Saturday: Crypto open, US & EU closed
    sat = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    assert is_market_open("BTC/USDT", sat)[0] is True
    assert is_market_open("NVDA", sat)[0] is False
    assert is_market_open("RHM.DE", sat)[0] is False

    # Christmas Day 2026-12-25 (Friday): US & EU closed
    xmas = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)
    assert is_market_open("SPY", xmas)[0] is False
    assert is_market_open("SAP.DE", xmas)[0] is False


def test_indicators_and_eur_to_usd_conversion(tmp_path: Path):
    df = _make_ohlcv(250, start_price=100.0, spike_last=True)
    ind = compute_timeframe_indicators(df)
    assert ind["ema_20"] is not None
    assert ind["ema_50"] is not None
    assert ind["ema_200"] is not None
    assert 0.0 <= ind["rsi_14"] <= 100.0
    assert ind["atr_14"] > 0.0
    assert ind["volume_ratio"] > 2.0

    svc = MarketDataService(_make_settings(tmp_path))
    df_1h = _make_ohlcv(240, start_price=500.0)
    df_15m = _make_ohlcv(240, start_price=500.0)
    snap = svc._build_asset_snapshot("RHM.DE", df_15m, df_1h, None, eurusd_rate=1.10, source_detail="test")
    assert snap is not None
    raw_last = float(df_15m["close"].iloc[-1])
    assert snap["price_usd"] == pytest.approx(round_price(raw_last * 1.10), rel=1e-4)
    assert snap["timeframes"]["4h"]["ema_20"] is not None


def test_sqlite_wal_and_news_deduplication(tmp_path: Path):
    db = Database(tmp_path / "sim.db")
    assert db.get_pragma("journal_mode").lower() == "wal"

    h1 = compute_news_hash("NVIDIA jumps 5% after AI chip earnings!")
    h2 = compute_news_hash("nvidia jumps 5 after ai chip earnings")
    assert h1 == h2

    matched = match_assets_for_headline("Rheinmetall wins defense contract while Bitcoin surges")
    assert "RHM.DE" in matched
    assert "BTC/USDT" in matched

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

    news = NewsAggregator(db, _make_settings(tmp_path))
    by_asset, hashes = news.get_unseen_news_by_asset(hours=24 * 365)
    assert "NVDA" in by_asset
    news.mark_news_evaluated(hashes, cycle_id=1)
    by_asset_after, hashes_after = news.get_unseen_news_by_asset(hours=24 * 365)
    assert hashes_after == []
    assert by_asset_after == {}
    db.close()


def test_screener_shortlist_and_cap():
    snapshots = {
        "BTC/USDT": {
            "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
            "price_usd": 95000.0, "max_leverage": 3.0, "market_open": True,
            "change_1h_pct": 2.8, "change_24h_pct": 4.0,
            "timeframes": {"1h": {"volume_ratio": 2.1, "rsi_14": 71.0}, "15m": {}},
        },
        "ETH/USDT": {
            "asset": "ETH/USDT", "name": "Ethereum", "asset_class": "CRYPTO",
            "price_usd": 3500.0, "max_leverage": 3.0, "market_open": True,
            "change_1h_pct": 0.2, "change_24h_pct": 1.0,
            "timeframes": {"1h": {"volume_ratio": 0.9, "rsi_14": 50.0}, "15m": {}},
        },
        "NVDA": {
            "asset": "NVDA", "name": "NVIDIA", "asset_class": "STOCKS",
            "price_usd": 140.0, "max_leverage": 5.0, "market_open": False,
            "change_1h_pct": 3.5, "change_24h_pct": 3.5,
            "timeframes": {"1h": {"volume_ratio": 2.5, "rsi_14": 75.0}, "15m": {}},
        },
    }
    shortlist = build_shortlist(
        snapshots=snapshots,
        open_positions=[{"asset": "ETH/USDT"}],
        unseen_news_by_asset={"BTC/USDT": [{"source": "CoinDesk", "title": "BTC breaks higher"}]},
        max_assets=8,
    )
    symbols = [x["asset"] for x in shortlist]
    assert "ETH/USDT" in symbols  # Open position always included
    assert "BTC/USDT" in symbols  # Triggered by news + vol + RSI + 1h move
    assert "NVDA" not in symbols  # Market closed & not an open position


@pytest.mark.asyncio
async def test_trading_engine_risk_rules_fees_and_circuit_breaker(tmp_path: Path):
    db = Database(tmp_path / "engine.db")
    engine = TradingEngine(db, initial_capital_usd=10000.0)
    wed_open = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)

    snaps = {
        sym: {"asset": sym, "price_usd": 100.0}
        for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "LINK/USDT", "ADA/USDT", "NVDA")
    }

    # 1. Reject >20% position size, invalid leverage, missing/invalid SL/TP
    bad_decisions = [
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 2500.0, "leverage": 2.0, "stop_loss": 95.0, "take_profit": 110.0, "confidence": 80, "reasoning": "Zu groß"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 4.0, "stop_loss": 95.0, "take_profit": 110.0, "confidence": 80, "reasoning": "Hebel >3x"},
        {"action": "BUY_LONG", "asset": "NVDA", "margin_usd": 1000.0, "leverage": 6.0, "stop_loss": 95.0, "take_profit": 110.0, "confidence": 80, "reasoning": "Hebel >5x"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 0.0, "take_profit": 110.0, "confidence": 80, "reasoning": "Kein SL"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 102.0, "take_profit": 110.0, "confidence": 80, "reasoning": "SL über Entry"},
    ]
    exe, rej = await engine.process_ai_decisions(bad_decisions, snaps, cycle_id=1, now_utc=wed_open)
    assert len(exe) == 0
    assert len(rej) == 5

    # 2. Open 5 valid positions -> 6th rejected -> CLOSE + BUY_LONG in same cycle succeeds
    five_orders = [
        {"action": "BUY_LONG", "asset": sym, "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 90.0, "take_profit": 120.0, "confidence": 85, "reasoning": "Setup OK"}
        for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "LINK/USDT")
    ]
    sixth = {"action": "BUY_LONG", "asset": "ADA/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 90.0, "take_profit": 120.0, "confidence": 85, "reasoning": "6. Position"}
    exe2, rej2 = await engine.process_ai_decisions(five_orders + [sixth], snaps, cycle_id=2, now_utc=wed_open)
    assert len(exe2) == 5
    assert len(rej2) == 1
    assert "Maximale Anzahl" in rej2[0]["reason"]

    # Check exact fee & slippage deduction on 5 positions:
    # Each has notional=2000 -> entry fee=2.0 (0.10%), entry slippage=0.40 (0.02%) -> 2.40 * 5 = 12.00 USD
    summary = engine.get_portfolio_summary()
    assert summary["cash_usd"] == pytest.approx(10000.0 - 5000.0 - 12.0, abs=0.01)
    assert summary["total_equity_usd"] == pytest.approx(10000.0 - 12.0, abs=0.01)

    # Close LINK/USDT and open ADA/USDT in the same batch (CLOSE runs first!)
    swap_orders = [
        {"action": "BUY_LONG", "asset": "ADA/USDT", "margin_usd": 1000.0, "leverage": 2.0, "stop_loss": 90.0, "take_profit": 120.0, "confidence": 82, "reasoning": "Slot frei"},
        {"action": "CLOSE", "asset": "LINK/USDT", "margin_usd": 0.0, "leverage": 1.0, "stop_loss": 0.0, "take_profit": 0.0, "confidence": 80, "reasoning": "Gewinnmitnahme"},
    ]
    exe3, rej3 = await engine.process_ai_decisions(swap_orders, snaps, cycle_id=3, now_utc=wed_open)
    assert len(exe3) == 2
    assert len(rej3) == 0

    # 3. Auto-trigger TAKE_PROFIT and STOP_LOSS via 60s monitor
    closed = await engine.monitor_positions({"BTC/USDT": 120.0, "ETH/USDT": 90.0}, now_utc=wed_open)
    reasons = {c["asset"]: c["close_reason"] for c in closed}
    assert reasons["BTC/USDT"] == "TAKE_PROFIT"
    assert reasons["ETH/USDT"] == "STOP_LOSS"

    # 4. Trigger >5% daily loss Circuit Breaker
    # Force SOL/USDT drop below liquidation (leverage 2x -> liq=55.0) & crash day-start loss >5%
    await engine.monitor_positions({"SOL/USDT": 50.0, "XRP/USDT": 55.0, "ADA/USDT": 55.0}, now_utc=wed_open)
    summary_cb = engine.get_portfolio_summary()
    assert summary_cb["circuit_breaker_active"] is True

    # New trade must be blocked while Circuit Breaker is active
    blocked_order = [
        {"action": "BUY_LONG", "asset": "NVDA", "margin_usd": 500.0, "leverage": 2.0, "stop_loss": 90.0, "take_profit": 115.0, "confidence": 90, "reasoning": "Test CB"}
    ]
    exe4, rej4 = await engine.process_ai_decisions(blocked_order, snaps, cycle_id=4, now_utc=wed_open)
    assert len(exe4) == 0
    assert "Tages-Notbremse" in rej4[0]["reason"]
    db.close()


@pytest.mark.asyncio
async def test_short_trade_lifecycle_and_fees(tmp_path: Path):
    db = Database(tmp_path / "short.db")
    engine = TradingEngine(db, initial_capital_usd=10000.0)
    wed_open = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)
    snaps = {"NVDA": {"asset": "NVDA", "price_usd": 100.0}}

    # Invalid SHORT SL/TP (TP above Entry, SL below Entry, SL >= Liq)
    bad_shorts = [
        {"action": "SELL_SHORT", "asset": "NVDA", "margin_usd": 1000.0, "leverage": 3.0, "stop_loss": 95.0, "take_profit": 80.0, "confidence": 80, "reasoning": "SL < Entry"},
        {"action": "SELL_SHORT", "asset": "NVDA", "margin_usd": 1000.0, "leverage": 3.0, "stop_loss": 135.0, "take_profit": 80.0, "confidence": 80, "reasoning": "SL >= Liq (130)"},
    ]
    exe_bad, rej_bad = await engine.process_ai_decisions(bad_shorts, snaps, cycle_id=1, now_utc=wed_open)
    assert len(exe_bad) == 0
    assert len(rej_bad) == 2

    # Valid SHORT: Entry=100, Margin=1000, Lev=3x (Notional=3000, Qty=30), SL=110, TP=80
    good_short = [
        {"action": "SELL_SHORT", "asset": "NVDA", "margin_usd": 1000.0, "leverage": 3.0, "stop_loss": 110.0, "take_profit": 80.0, "confidence": 88, "reasoning": "Abwärtstrend unter EMA 50."}
    ]
    exe_ok, rej_ok = await engine.process_ai_decisions(good_short, snaps, cycle_id=2, now_utc=wed_open)
    assert len(exe_ok) == 1 and len(rej_ok) == 0

    # Price drops to 80 -> TAKE_PROFIT!
    # Gross PnL = (100 - 80) * 30 = +600.0 USD
    # Entry fee+slip = 3000 * 0.0012 = 3.60 USD
    # Exit notional = 80 * 30 = 2400 -> Exit fee+slip = 2400 * 0.0012 = 2.88 USD
    # Total costs = 6.48 USD -> Net PnL = 600.0 - 6.48 = 593.52 USD
    closed = await engine.monitor_positions({"NVDA": 80.0}, now_utc=wed_open)
    assert len(closed) == 1
    assert closed[0]["close_reason"] == "TAKE_PROFIT"
    assert closed[0]["net_pnl_usd"] == pytest.approx(593.52, abs=0.01)
    assert engine.get_cash_usd() == pytest.approx(10593.52, abs=0.01)
    db.close()


@pytest.mark.asyncio
async def test_api_cost_cap_and_options_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opts_file = tmp_path / "options.json"
    opts_file.write_text(
        json.dumps(
            {
                "gemini_api_key": "opt-secret-xyz",
                "daily_api_cost_limit_eur": 0.50,
                "initial_capital_usd": 10000.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPTIONS_JSON_PATH", str(opts_file))
    loaded = load_settings()
    assert loaded.gemini_api_key == "opt-secret-xyz"
    assert loaded.daily_api_cost_limit_eur == 0.50

    cost_usd, cost_eur = calculate_gemini_cost(10_000, 1_000, 4_000, 15_000, eurusd_rate=1.10)
    # 10k * 2/1M = 0.02 + 5k * 12/1M = 0.06 -> 0.08 USD -> 0.072727 EUR
    assert cost_usd == pytest.approx(0.08, rel=1e-5)
    assert cost_eur == pytest.approx(0.08 / 1.10, rel=1e-4)

    # Validate Pydantic schemas match Gemini response structure
    dec = AIOrderDecision(
        action="BUY_LONG",
        asset="BTC/USDT",
        margin_usd=1500.0,
        leverage=2.0,
        stop_loss=92000.0,
        take_profit=102000.0,
        confidence=78,
        reasoning="Ausbruch über EMA 20 bei hohem Volumen.",
    )
    assert dec.action.value == "BUY_LONG"

    rev = DailyReviewOutput(
        summary="Solider Tag mit strengem Risikomanagement.",
        mistakes=["Einstieg in XRP etwas zu spät."],
        lessons_learned=[
            "Nur bei Volumen-Ratio > 1.5 einsteigen.",
            "Stop-Loss mindestens 1.5x ATR setzen.",
            "Keine Positionen kurz vor US-Börsenschluss eröffnen.",
        ],
        rating_score=8,
    )
    assert len(rev.lessons_learned) == 3

    # Test COST_CAP_PAUSED enforcement in TradingScheduler
    db = Database(tmp_path / "cap.db")
    engine = TradingEngine(db, 10000.0)
    db.execute(
        "INSERT INTO ai_cycles (timestamp, trigger_source, status, model_used, cost_eur) VALUES (?, 'SCHEDULED', 'COMPLETED', 'gemini-3.1-pro-preview', 0.60)",
        (datetime.now(timezone.utc).replace(microsecond=0).isoformat(),),
    )

    class StubMarket:
        last_eurusd_rate = 1.08
        latest_snapshots = {
            "BTC/USDT": {
                "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
                "price_usd": 95000.0, "max_leverage": 3.0, "market_open": True,
                "change_1h_pct": 3.0, "change_24h_pct": 4.0,
                "timeframes": {"1h": {"volume_ratio": 2.2, "rsi_14": 70.0}, "15m": {}},
            }
        }
        async def refresh_all_snapshots(self):
            return self.latest_snapshots

    class StubNews:
        async def refresh_news(self):
            return 0
        def get_unseen_news_by_asset(self, hours=24):
            return {}, []
        def mark_news_evaluated(self, hashes, cycle_id):
            pass

    called = False
    class FailIfCalledAI:
        async def run_trading_cycle(self, **_kwargs):
            nonlocal called
            called = True
            return {}

    sched = TradingScheduler(
        settings=loaded,
        db=db,
        market_data=StubMarket(),  # type: ignore[arg-type]
        news=StubNews(),           # type: ignore[arg-type]
        engine=engine,
        ai_trader=FailIfCalledAI(),  # type: ignore[arg-type]
        analytics=AnalyticsService(db, engine, loaded),
    )
    res = await sched.run_trading_cycle(trigger_source="MANUAL")
    assert res["status"] == "COST_CAP_PAUSED"
    assert called is False
    db.close()


def test_fastapi_endpoints_and_exports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    import importlib
    import main as main_mod
    importlib.reload(main_mod)

    # Seed one trade to test analytics & CSV/JSON export
    main_mod.db.execute(
        """
        INSERT INTO trades (
            position_id, asset, asset_class, side, entry_price, exit_price, quantity,
            margin_usd, leverage, notional_usd, stop_loss, take_profit,
            gross_pnl_usd, fees_usd, slippage_usd, net_pnl_usd, return_on_margin_pct,
            close_reason, confidence, entry_reasoning, exit_reasoning, opened_at, closed_at
        ) VALUES (1, 'BTC/USDT', 'CRYPTO', 'LONG', 90000, 95000, 0.04, 1800, 2.0, 3600,
                  87000, 96000, 200.0, 7.4, 1.48, 191.12, 10.62, 'TAKE_PROFIT', 84,
                  'Starker Ausbruch über EMA 20.', 'Ziel erreicht.',
                  '2026-12-09T10:00:00+00:00', '2026-12-09T14:00:00+00:00')
        """
    )

    with TestClient(main_mod.app) as client:
        assert client.get("/api/health").status_code == 200
        dash = client.get("/api/dashboard").json()
        assert dash["kpis"]["total_trades"] == 1
        assert dash["kpis"]["win_rate_pct"] == 100.0

        an = client.get("/api/analytics").json()
        assert len(an["by_asset_class"]) == 4
        assert len(an["by_side"]) == 2

        assert client.post("/api/control/pause").json()["paused"] is True
        assert client.post("/api/control/resume").json()["paused"] is False

        csv_resp = client.get("/api/export/trades.csv")
        assert csv_resp.status_code == 200
        assert "BTC/USDT" in csv_resp.text

        json_resp = client.get("/api/export/trades.json")
        assert json_resp.status_code == 200
        assert len(json_resp.json()) == 1
