from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.analytics import AnalyticsService, compute_spot_long_benchmark
from app.database import Database
from app.ha_integration import HomeAssistantBridge
from app.market_data import MarketDataService
from app.news import NewsAggregator
from app.profile import DEFAULT_TRADING_PROFILE
from app.scheduler import TradingScheduler
from app.settings import load_settings
from app.trading_engine import TradingEngine
from app.universe import ASSET_MAP, ASSET_UNIVERSE


def test_coinbase_profile_and_universe_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert DEFAULT_TRADING_PROFILE == "coinbase_spot"
    assert len(ASSET_UNIVERSE) == 10
    assert {
        "BTC/USDT",
        "ETH/USDT",
        "SOL/USDT",
        "XRP/USDT",
        "ADA/USDT",
        "LINK/USDT",
        "AVAX/USDT",
        "NEAR/USDT",
        "SUI/USDT",
        "DOT/USDT",
    } == set(ASSET_MAP.keys())
    assert all(spec.max_leverage == 1.0 and spec.asset_class == "CRYPTO" for spec in ASSET_UNIVERSE)

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = load_settings()
    assert s.gemini_model == "gemini-3.8-flash"
    assert s.trading_profile == "coinbase_spot"
    assert s.spot_long_only is True
    assert s.initial_capital_usd == 1000.0
    assert s.cycle_interval_minutes == 60
    assert s.daily_api_cost_limit_eur == pytest.approx(0.80)
    assert s.thinking_level == "MEDIUM"
    assert s.max_position_equity_pct == pytest.approx(0.12)
    assert s.fee_rate == pytest.approx(0.0040)
    assert s.slippage_rate == pytest.approx(0.0005)
    assert s.max_same_class_positions == 5
    assert s.risk_off_skip_empty is True
    assert s.x_accounts == "tier10k,whale_alert,lookonchain,glassnodealerts"
    assert s.ha_entity_prefix == "ai_trading_sim_coinbase"


@pytest.mark.asyncio
async def test_coinbase_spot_risk_rules_short_block_and_fees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    settings = load_settings()
    db = Database(tmp_path / "coinbase_sim.db")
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
        asset_map=ASSET_MAP,
    )

    snaps = {
        sym: {"asset": sym, "price_usd": 100.0, "earnings_blackout": False, "timeframes": {"1h": {"atr_14": 2.0}}}
        for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT", "SUI/USDT", "DOT/USDT", "NVDA")
    }
    now_t = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)

    bad_orders = [
        {"action": "SELL_SHORT", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 105.0, "take_profit": 90.0, "confidence": 85, "reasoning": "Short blocked"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 2.0, "stop_loss": 92.0, "take_profit": 118.0, "confidence": 85, "reasoning": "Leverage blocked"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 125.0, "leverage": 1.0, "stop_loss": 92.0, "take_profit": 118.0, "confidence": 85, "reasoning": ">12% blocked"},
        {"action": "BUY_LONG", "asset": "NVDA", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 92.0, "take_profit": 118.0, "confidence": 85, "reasoning": "Not Coinbase"},
        {"action": "BUY_LONG", "asset": "BTC/USDT", "margin_usd": 100.0, "leverage": 1.0, "stop_loss": 98.0, "take_profit": 102.5, "confidence": 85, "reasoning": "TP < 3.60%"},
    ]
    exe_b, rej_b = await engine.process_ai_decisions(bad_orders, snaps, cycle_id=1, now_utc=now_t)
    assert len(exe_b) == 0
    assert len(rej_b) == 5
    assert "SHORT" in rej_b[0]["reason"]
    assert "1.0x" in rej_b[1]["reason"]
    assert "12%" in rej_b[2]["reason"]
    assert "Gebühren-Mindest-TP" in rej_b[4]["reason"]

    ok_orders = [
        {"action": "BUY_LONG", "asset": sym, "margin_usd": (120.0 if i == 0 else 115.0), "leverage": 1.0, "stop_loss": 92.0, "take_profit": 118.0, "confidence": 80, "reasoning": "1x Spot"}
        for i, sym in enumerate(("SUI/USDT", "DOT/USDT", "BTC/USDT", "ETH/USDT", "SOL/USDT"))
    ]
    exe_ok, rej_ok = await engine.process_ai_decisions(ok_orders, snaps, cycle_id=2, now_utc=now_t)
    assert len(exe_ok) == 5
    assert len(rej_ok) == 0
    assert exe_ok[0]["fees_usd"] == pytest.approx(0.48, abs=0.01)
    assert exe_ok[0]["slippage_usd"] == pytest.approx(0.06, abs=0.01)

    closed = await engine.manual_close_position(1, exit_price=110.0)
    assert closed["fees_usd"] == pytest.approx(0.48 + 132.0 * 0.004, abs=0.02)

    bm = compute_spot_long_benchmark(db.get_all_trades(), initial_capital_usd=1000.0)
    assert bm["trades_count"] == 1
    assert bm["win_rate_pct"] == 100.0
    db.close()


@pytest.mark.asyncio
async def test_coinbase_shared_x_cache_and_risk_off_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cache_file = tmp_path / "ai_trading_sim_x_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "updated_at": "2026-12-10T15:00:00+00:00",
                "items": [
                    {
                        "news_hash": "hash-glassnode-1",
                        "title": "Bitcoin and Sui spot ETF demand accelerates $SUI",
                        "source": "[X-SOCIAL | @glassnodealerts]",
                        "url": "https://x.com/glassnodealerts/status/123",
                        "matched_assets": ["BTC/USDT", "ETH/USDT", "SUI/USDT", "NVDA"],
                        "published_at": "2026-12-10T14:55:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("X_SHARED_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    settings = load_settings()
    db = Database(tmp_path / "cb_cache_skip.db")
    agg = NewsAggregator(db, settings)

    async def _empty_rss(*_args, **_kwargs):
        return []

    monkeypatch.setattr(agg, "_fetch_rss_feed", _empty_rss)
    ins = await agg.refresh_news()
    assert ins == 1
    assert db.get_today_api_cost_eur() == 0.0
    unseen, _ = agg.get_unseen_news_by_asset(hours=24)
    assert "BTC/USDT" in unseen and "SUI/USDT" in unseen
    assert "NVDA" not in unseen

    engine = TradingEngine(
        db,
        initial_capital_usd=settings.initial_capital_usd,
        trailing_stop_enabled=True,
        max_same_class_positions=5,
        earnings_blackout_hours=0,
        spot_long_only=True,
        max_position_equity_pct=0.12,
        fee_rate=0.0040,
        slippage_rate=0.0005,
        asset_map=ASSET_MAP,
    )
    market_data = MarketDataService(settings)
    analytics = AnalyticsService(db, engine, settings)

    async def _fake_snaps():
        return {
            "BTC/USDT": {
                "asset": "BTC/USDT", "name": "Bitcoin", "asset_class": "CRYPTO",
                "price_usd": 92000.0, "max_leverage": 1.0, "market_open": True,
                "earnings_blackout": False, "change_1h_pct": -2.5, "change_24h_pct": -5.0,
                "timeframes": {"1h": {"volume_ratio": 2.0, "rsi_14": 28.0}, "15m": {}},
            }
        }

    async def _fake_news():
        return 0

    ai_calls = {"n": 0}

    class DummyAI:
        async def run_trading_cycle(self, **_kwargs):
            ai_calls["n"] += 1
            return {"decisions": [], "model_used": "gemini-3.8-flash", "usage": {}}

    market_data.refresh_all_snapshots = _fake_snaps  # type: ignore[method-assign]
    agg.refresh_news = _fake_news  # type: ignore[method-assign]
    market_data._macro_regime = {"regime": "RISK_OFF", "fear_greed_value": 12}

    sched = TradingScheduler(
        settings=settings,
        db=db,
        market_data=market_data,
        news=agg,
        engine=engine,
        ai_trader=DummyAI(),  # type: ignore[arg-type]
        analytics=analytics,
    )
    # 1. Default risk_off_skip_empty=True -> SCHEDULED skips in RISK_OFF, MANUAL still runs
    res_skip = await sched.run_trading_cycle("SCHEDULED")
    assert res_skip["status"] == "RISK_OFF_SKIP"
    assert res_skip["cost_eur"] == 0.0
    assert ai_calls["n"] == 0

    res_manual = await sched.run_trading_cycle("MANUAL")
    assert res_manual["status"] == "COMPLETED"
    assert ai_calls["n"] == 1

    # 2. Opt-out risk_off_skip_empty=False -> SCHEDULED runs actively
    settings.risk_off_skip_empty = False
    res_active = await sched.run_trading_cycle("SCHEDULED")
    assert res_active["status"] == "COMPLETED"
    assert ai_calls["n"] == 2
    db.close()


@pytest.mark.asyncio
async def test_coinbase_ha_entities_do_not_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    posted: list[str] = []

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, json=None, headers=None):
            posted.append(url)
            return httpx.Response(200)

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUPERVISOR_TOKEN", "dummy-tok")
    monkeypatch.setattr("app.ha_integration.httpx.AsyncClient", DummyClient)

    bridge = HomeAssistantBridge(load_settings())
    cnt = await bridge.publish_sensors(
        {"summary": {}, "kpis": {}, "api_costs": {}, "system": {}},
        {"regime": "NEUTRAL"},
    )
    assert cnt == 10
    assert any(u.endswith("/states/sensor.ai_trading_sim_coinbase_kapital") for u in posted)
    assert any(u.endswith("/states/binary_sensor.ai_trading_sim_coinbase_notbremse") for u in posted)


def test_coinbase_config_exposes_gemini_api_key_in_options():
    import yaml

    cfg_path = Path(__file__).resolve().parent.parent / "config.yaml"
    if not cfg_path.exists():
        return
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    opt_keys = list(cfg["options"].keys())
    assert opt_keys[0] == "gemini_api_key"
    assert "risk_off_skip_empty" in opt_keys
    assert cfg["options"]["risk_off_skip_empty"] is True
    assert cfg["options"]["cycle_interval_minutes"] == 60
    assert cfg["options"]["daily_api_cost_limit_eur"] == pytest.approx(0.80)
    assert cfg["options"]["x_accounts"] == "tier10k,whale_alert,lookonchain,glassnodealerts"
    assert set(opt_keys) == set(cfg["schema"].keys())


def test_coinbase_fastapi_endpoints_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    import importlib
    import main as main_mod
    importlib.reload(main_mod)

    # Seed artificial trade + state to verify clean reset
    main_mod.db.set_state("cash_usd", "956.22")
    main_mod.db.set_state("stop_loss_cooldown:ETH/USDT", "2026-12-14T20:00:00+00:00")
    main_mod.db.execute(
        "INSERT INTO trades (position_id, asset, asset_class, side, entry_price, exit_price, quantity, margin_usd, leverage, notional_usd, stop_loss, take_profit, gross_pnl_usd, fees_usd, slippage_usd, net_pnl_usd, return_on_margin_pct, close_reason, confidence, entry_reasoning, opened_at, closed_at) "
        "VALUES (1, 'ETH/USDT', 'CRYPTO', 'LONG', 1500, 1450, 0.06, 95, 1, 95, 1460, 1580, -3.0, 0.8, 0.1, -3.9, -4.1, 'STOP_LOSS', 75, 'test', '2026-12-14T10:00:00+00:00', '2026-12-14T12:00:00+00:00')"
    )

    with TestClient(main_mod.app) as client:
        h = client.get("/api/health").json()
        assert h["version"] == "1.4.0"
        assert h["trading_profile"] == "coinbase_spot"

        static_resp = client.get("/static/app.js?v=1.4.0")
        assert static_resp.status_code == 200
        assert "no-cache" in static_resp.headers.get("cache-control", "")

        dash = client.get("/api/dashboard").json()
        assert dash["system"]["spot_long_only"] is True
        assert dash["system"]["universe_count"] == 10
        assert dash["summary"]["initial_capital_usd"] == 1000.0
        assert dash["kpis"]["sharpe_ratio"] == "n/a (<14 Tage)"

        bad_reset = client.post("/api/control/reset", json={"confirm": False})
        assert bad_reset.status_code == 400

        ok_reset = client.post("/api/control/reset", json={"confirm": True})
        assert ok_reset.status_code == 200
        res_data = ok_reset.json()
        assert res_data["status"] == "RESET"
        assert res_data["summary"]["cash_usd"] == 1000.0
        assert res_data["summary"]["total_equity_usd"] == 1000.0
        assert main_mod.db.get_all_trades() == []
        assert main_mod.db.get_state("stop_loss_cooldown:ETH/USDT") is None

        uni = client.get("/api/universe").json()
        assert len(uni["assets"]) == 10
        assert any(a["asset"] == "SUI/USDT" for a in uni["assets"])
        assert any(a["asset"] == "DOT/USDT" for a in uni["assets"])
