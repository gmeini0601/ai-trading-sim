from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.ai_trader import AITrader
from app.analytics import AnalyticsService
from app.database import Database, utc_now_iso
from app.ha_integration import HomeAssistantBridge
from app.market_data import MarketDataService
from app.news import NewsAggregator
from app.screener import build_shortlist
from app.settings import Settings
from app.trading_engine import TRADFI_ASSET_CLASSES, TradingEngine, calc_unrealized_pnl
from app.universe import is_market_open

logger = logging.getLogger(__name__)


class TradingScheduler:
    """Orchestrates 60s SL/TP/Trailing monitor, 20m AI cycle, hourly snapshots, 23:55 review, and HA sync."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        market_data: MarketDataService,
        news: NewsAggregator,
        engine: TradingEngine,
        ai_trader: AITrader,
        analytics: AnalyticsService,
        ha_bridge: HomeAssistantBridge | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.market_data = market_data
        self.news = news
        self.engine = engine
        self.ai_trader = ai_trader
        self.analytics = analytics
        self.ha_bridge = ha_bridge or HomeAssistantBridge(settings)

        self._scheduler = AsyncIOScheduler(timezone=ZoneInfo("UTC"))
        self._cycle_lock = asyncio.Lock()
        self._monitor_lock = asyncio.Lock()
        self._cycle_running = False
        self._startup_task: asyncio.Task[Any] | None = None

    @property
    def is_cycle_running(self) -> bool:
        return self._cycle_running

    async def sync_ha_sensors(self, spot_prices: dict[str, float] | None = None) -> None:
        if not self.ha_bridge.is_available:
            return
        spots = spot_prices
        if spots is None:
            spots = {
                sym: float(s["price_usd"])
                for sym, s in self.market_data.latest_snapshots.items()
                if s.get("price_usd")
            }
        payload = self.analytics.get_dashboard_payload(spots)
        await self.ha_bridge.publish_sensors(payload, self.market_data.macro_regime)

    async def start(self) -> None:
        try:
            review_tz = ZoneInfo(self.settings.review_timezone)
        except Exception:
            review_tz = ZoneInfo("Europe/Berlin")

        self._scheduler.add_job(
            self.run_monitor_step,
            trigger=IntervalTrigger(seconds=self.settings.monitor_interval_seconds),
            id="sl_tp_monitor",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self.run_trading_cycle,
            args=["SCHEDULED"],
            trigger=IntervalTrigger(minutes=self.settings.cycle_interval_minutes),
            id="ai_trading_cycle",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self.run_hourly_snapshot,
            trigger=IntervalTrigger(hours=1),
            id="hourly_snapshot",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self.run_daily_review,
            trigger=CronTrigger(hour=23, minute=55, timezone=review_tz),
            id="daily_ai_review",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()
        self._startup_task = asyncio.create_task(self._initial_warmup())
        logger.info(
            "Scheduler gestartet: Monitor=%ds, KI-Zyklus=%dm, Review=23:55 (%s)",
            self.settings.monitor_interval_seconds,
            self.settings.cycle_interval_minutes,
            review_tz.key,
        )

    async def stop(self) -> None:
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def _initial_warmup(self) -> None:
        try:
            await asyncio.gather(
                self.market_data.refresh_all_snapshots(),
                self.news.refresh_news(),
                return_exceptions=True,
            )
            self.db.set_state("last_eurusd_rate", f"{self.market_data.last_eurusd_rate:.6f}")
            snaps = self.market_data.latest_snapshots
            spots = {
                sym: float(s["price_usd"])
                for sym, s in snaps.items()
                if s.get("price_usd")
            }
            cnt_row = self.db.query_one("SELECT COUNT(*) AS c FROM portfolio_snapshots")
            if (cnt_row or {}).get("c", 0) == 0:
                await self.engine.record_portfolio_snapshot(spots)
            await self.sync_ha_sensors(spots)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Initiales Warmup unvollständig: %s", exc)

    async def _notify_closed_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            if ev.get("action") != "CLOSE":
                continue
            pnl = float(ev.get("net_pnl_usd", 0.0))
            sign = "+" if pnl >= 0 else ""
            await self.ha_bridge.send_notification(
                title=f"{self.settings.app_title}: {ev.get('close_reason')} ({ev.get('asset')})",
                message=(
                    f"{ev.get('side')} {ev.get('asset')} geschlossen @ ${ev.get('exit_price')} | "
                    f"Netto-PnL: {sign}${pnl:.2f} ({ev.get('return_on_margin_pct', 0.0):+.2f}%)"
                ),
            )

    async def run_monitor_step(self) -> list[dict[str, Any]]:
        async with self._monitor_lock:
            open_positions = self.db.get_open_positions()
            symbols = [p["asset"] for p in open_positions] + ["SPY", "BTC/USDT"]
            spots = await self.market_data.fetch_spot_prices(symbols)
            if not spots:
                return []
            closed = await self.engine.monitor_positions(spots)
            if closed:
                await self._notify_closed_events(closed)
            await self.sync_ha_sensors(spots)
            return closed

    async def run_hourly_snapshot(self) -> dict[str, Any]:
        open_positions = self.db.get_open_positions()
        symbols = [p["asset"] for p in open_positions] + ["SPY", "BTC/USDT"]
        spots = await self.market_data.fetch_spot_prices(symbols)
        res = await self.engine.record_portfolio_snapshot(spots)
        await self.sync_ha_sensors(spots)
        return res

    async def run_trading_cycle(self, trigger_source: str = "SCHEDULED") -> dict[str, Any]:
        if trigger_source == "SCHEDULED" and self.engine.is_paused():
            logger.debug("Geplanter KI-Zyklus übersprungen (Simulation pausiert).")
            return {"status": "PAUSED", "trigger_source": trigger_source}

        if self._cycle_lock.locked():
            return {"status": "ALREADY_RUNNING", "trigger_source": trigger_source}

        async with self._cycle_lock:
            self._cycle_running = True
            started_ms = time.monotonic()
            now_iso = utc_now_iso()
            try:
                snapshots, _ = await asyncio.gather(
                    self.market_data.refresh_all_snapshots(),
                    self.news.refresh_news(),
                )
                self.db.set_state("last_eurusd_rate", f"{self.market_data.last_eurusd_rate:.6f}")
                spots = {
                    sym: float(s["price_usd"])
                    for sym, s in snapshots.items()
                    if s.get("price_usd")
                }

                closed_on_tick = await self.engine.monitor_positions(spots)
                if closed_on_tick:
                    await self._notify_closed_events(closed_on_tick)

                open_positions = self.db.get_open_positions()
                for pos in open_positions:
                    sym = pos["asset"]
                    px = spots.get(sym) or float(pos["current_price"])
                    pos["current_price"] = px
                    pos["unrealized_pnl_usd"] = round(
                        calc_unrealized_pnl(pos["side"], float(pos["entry_price"]), float(px), float(pos["quantity"])),
                        2,
                    )
                    snap = snapshots.get(sym)
                    if snap is not None and snap.get("market_open") is not None:
                        m_open = bool(snap["market_open"])
                        m_reason = str(snap.get("market_note") or "")
                    else:
                        m_open, m_reason = is_market_open(sym)
                    pos["market_open"] = m_open
                    pos["market_status_reason"] = m_reason
                    if (not m_open) and str(pos.get("asset_class", "")).upper() in TRADFI_ASSET_CLASSES:
                        pos["market_status_note"] = "[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]"

                summary = self.engine.get_portfolio_summary(spots)
                unseen_by_asset, unseen_hashes = self.news.get_unseen_news_by_asset(hours=24)

                # KI-Sparmodus im Crash-/RISK_OFF-Regime (wenn 0 Positionen offen sind)
                macro = self.market_data.macro_regime or {}
                regime_name = str(macro.get("regime") or "NEUTRAL").upper()
                fng_val = macro.get("fear_greed_value")
                try:
                    is_crash_fng = fng_val is not None and int(fng_val) <= 15
                except (TypeError, ValueError):
                    is_crash_fng = False

                if (
                    trigger_source == "SCHEDULED"
                    and self.settings.risk_off_skip_empty
                    and len(open_positions) == 0
                    and (regime_name == "RISK_OFF" or is_crash_fng)
                ):
                    skip_msg = "RISK_OFF – Spot-Long-Only wartet in Cash"
                    logger.info(
                        "%s (Regime=%s, Crypto F&G=%s, 0 offene Positionen, 0.00 € Kosten)",
                        skip_msg,
                        regime_name,
                        fng_val,
                    )
                    duration_ms = int((time.monotonic() - started_ms) * 1000)
                    cycle_id = self._insert_cycle_record(
                        timestamp=now_iso,
                        trigger_source=trigger_source,
                        status="RISK_OFF_SKIP",
                        model_used=self.settings.gemini_model,
                        shortlist=[],
                        decisions=[],
                        executed=[],
                        rejected=[],
                        usage={},
                        duration_ms=duration_ms,
                        error_message=skip_msg,
                    )
                    await self.sync_ha_sensors(spots)
                    return {
                        "id": cycle_id,
                        "status": "RISK_OFF_SKIP",
                        "cost_eur": 0.0,
                        "message": skip_msg,
                    }

                shortlist = build_shortlist(
                    snapshots=snapshots,
                    open_positions=open_positions,
                    unseen_news_by_asset=unseen_by_asset,
                    max_assets=self.settings.shortlist_max_assets,
                    trigger_source=trigger_source,
                    asset_map=self.engine.asset_map,
                )

                if not shortlist:
                    duration_ms = int((time.monotonic() - started_ms) * 1000)
                    cycle_id = self._insert_cycle_record(
                        timestamp=now_iso,
                        trigger_source=trigger_source,
                        status="NO_SIGNALS",
                        model_used=self.settings.gemini_model,
                        shortlist=[],
                        decisions=[],
                        executed=[],
                        rejected=[],
                        usage={},
                        duration_ms=duration_ms,
                        error_message="Keine Shortlist-Signale bei aktuell geöffneten Märkten.",
                    )
                    self.news.mark_news_evaluated(unseen_hashes, cycle_id)
                    await self.sync_ha_sensors(spots)
                    return {"id": cycle_id, "status": "NO_SIGNALS"}

                if not self.settings.gemini_api_key:
                    duration_ms = int((time.monotonic() - started_ms) * 1000)
                    cycle_id = self._insert_cycle_record(
                        timestamp=now_iso,
                        trigger_source=trigger_source,
                        status="NO_API_KEY",
                        model_used=self.settings.gemini_model,
                        shortlist=shortlist,
                        decisions=[],
                        executed=[],
                        rejected=[],
                        usage={},
                        duration_ms=duration_ms,
                        error_message="Kein Gemini API-Key konfiguriert (HA-Optionen oder .env prüfen).",
                    )
                    await self.sync_ha_sensors(spots)
                    return {"id": cycle_id, "status": "NO_API_KEY"}

                today_cost = self.db.get_today_api_cost_eur()
                if today_cost >= self.settings.daily_api_cost_limit_eur:
                    duration_ms = int((time.monotonic() - started_ms) * 1000)
                    cycle_id = self._insert_cycle_record(
                        timestamp=now_iso,
                        trigger_source=trigger_source,
                        status="COST_CAP_PAUSED",
                        model_used=self.settings.gemini_model,
                        shortlist=shortlist,
                        decisions=[],
                        executed=[],
                        rejected=[],
                        usage={},
                        duration_ms=duration_ms,
                        error_message=(
                            f"Tages-API-Kostenlimit erreicht ({today_cost:.4f} € >= "
                            f"{self.settings.daily_api_cost_limit_eur:.2f} €)."
                        ),
                    )
                    await self.sync_ha_sensors(spots)
                    return {"id": cycle_id, "status": "COST_CAP_PAUSED"}

                lessons = self.db.get_latest_lessons(limit=2)
                ai_result = await self.ai_trader.run_trading_cycle(
                    portfolio_summary=summary,
                    open_positions=open_positions,
                    shortlist=shortlist,
                    recent_lessons=lessons,
                    eurusd_rate=self.market_data.last_eurusd_rate,
                    macro_regime=self.market_data.macro_regime,
                )

                decisions = ai_result["decisions"]
                usage = ai_result["usage"]
                model_used = ai_result["model_used"]

                open_by_asset = {p["asset"]: p for p in open_positions}
                filtered_decisions: list[dict[str, Any]] = []
                for dec in decisions:
                    act = str(dec.get("action", "")).upper().strip()
                    sym = str(dec.get("asset", "")).strip()
                    if act == "UPDATE_SL_TP":
                        pos_ref = open_by_asset.get(sym)
                        spec_ref = self.engine.asset_map.get(sym)
                        asset_cls = str(
                            (pos_ref or {}).get("asset_class")
                            or (spec_ref.asset_class if spec_ref else "")
                        ).upper()
                        if asset_cls in TRADFI_ASSET_CLASSES:
                            snap_ref = snapshots.get(sym)
                            if snap_ref is not None and snap_ref.get("market_open") is not None:
                                m_open = bool(snap_ref["market_open"])
                                m_reason = str(snap_ref.get("market_note") or "Markt geschlossen")
                            else:
                                m_open, m_reason = is_market_open(sym)
                            if not m_open:
                                logger.info(
                                    "UPDATE_SL_TP für %s vor Ausführung verworfen (%s)",
                                    sym,
                                    m_reason,
                                )
                                continue
                    filtered_decisions.append(dec)

                cycle_id = self._insert_cycle_record(
                    timestamp=now_iso,
                    trigger_source=trigger_source,
                    status="RUNNING",
                    model_used=model_used,
                    shortlist=shortlist,
                    decisions=decisions,
                    executed=[],
                    rejected=[],
                    usage=usage,
                    duration_ms=0,
                    error_message=None,
                )

                executed, rejected = await self.engine.process_ai_decisions(
                    decisions=filtered_decisions,
                    snapshots=snapshots,
                    cycle_id=cycle_id,
                )

                self.news.mark_news_evaluated(unseen_hashes, cycle_id)
                duration_ms = int((time.monotonic() - started_ms) * 1000)
                status = "COMPLETED" if not rejected else "COMPLETED_WITH_REJECTIONS"

                self.db.execute(
                    """
                    UPDATE ai_cycles
                    SET status = ?, executed_orders_json = ?, rejected_orders_json = ?, duration_ms = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        json.dumps(executed, ensure_ascii=False),
                        json.dumps(rejected, ensure_ascii=False),
                        duration_ms,
                        cycle_id,
                    ),
                )

                for ex in executed:
                    act = ex.get("action")
                    if act in ("BUY_LONG", "SELL_SHORT"):
                        await self.ha_bridge.send_notification(
                            title=f"AI Trade eröffnet: {ex.get('side')} {ex.get('asset')}",
                            message=(
                                f"Margin ${ex.get('margin_usd')} · {ex.get('leverage')}x @ ${ex.get('entry_price')} | "
                                f"SL ${ex.get('stop_loss')} · TP ${ex.get('take_profit')} — {ex.get('reasoning', '')}"
                            ),
                        )
                    elif act == "CLOSE":
                        await self._notify_closed_events([ex])

                await self.sync_ha_sensors(spots)
                logger.info(
                    "KI-Zyklus #%d (%s) beendet: %d Entscheidungen, %d ausgeführt, %d abgelehnt, Kosten=%.4f €",
                    cycle_id,
                    trigger_source,
                    len(decisions),
                    len(executed),
                    len(rejected),
                    usage.get("cost_eur", 0.0),
                )
                return {
                    "id": cycle_id,
                    "status": status,
                    "executed": executed,
                    "rejected": rejected,
                    "cost_eur": usage.get("cost_eur", 0.0),
                }

            except Exception as exc:
                duration_ms = int((time.monotonic() - started_ms) * 1000)
                logger.exception("Fehler im KI-Zyklus: %s", exc)
                cycle_id = self._insert_cycle_record(
                    timestamp=now_iso,
                    trigger_source=trigger_source,
                    status="ERROR",
                    model_used=self.settings.gemini_model,
                    shortlist=[],
                    decisions=[],
                    executed=[],
                    rejected=[],
                    usage={},
                    duration_ms=duration_ms,
                    error_message=str(exc)[:600],
                )
                return {"id": cycle_id, "status": "ERROR", "error": str(exc)}
            finally:
                self._cycle_running = False

    def _insert_cycle_record(
        self,
        timestamp: str,
        trigger_source: str,
        status: str,
        model_used: str,
        shortlist: list[dict[str, Any]],
        decisions: list[dict[str, Any]],
        executed: list[dict[str, Any]],
        rejected: list[dict[str, Any]],
        usage: dict[str, Any],
        duration_ms: int,
        error_message: str | None,
    ) -> int:
        short_meta = [
            {
                "asset": s["asset"],
                "price_usd": s.get("price_usd"),
                "triggers": s.get("triggers", []),
                "score": s.get("score"),
            }
            for s in shortlist
        ]
        return self.db.execute(
            """
            INSERT INTO ai_cycles (
                timestamp, trigger_source, status, model_used, shortlist_json,
                decisions_json, executed_orders_json, rejected_orders_json,
                input_tokens, output_tokens, thinking_tokens, cost_usd, cost_eur,
                duration_ms, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp,
                trigger_source,
                status,
                model_used,
                json.dumps(short_meta, ensure_ascii=False),
                json.dumps(decisions, ensure_ascii=False),
                json.dumps(executed, ensure_ascii=False),
                json.dumps(rejected, ensure_ascii=False),
                int(usage.get("input_tokens", 0)),
                int(usage.get("output_tokens", 0)),
                int(usage.get("thinking_tokens", 0)),
                float(usage.get("cost_usd", 0.0)),
                float(usage.get("cost_eur", 0.0)),
                duration_ms,
                error_message,
            ),
        )

    async def run_daily_review(self) -> dict[str, Any]:
        try:
            tz = ZoneInfo(self.settings.review_timezone)
        except Exception:
            tz = ZoneInfo("Europe/Berlin")

        review_date = datetime.now(tz).date().isoformat()
        now_iso = utc_now_iso()

        if not self.settings.gemini_api_key:
            return {"status": "SKIPPED", "reason": "Kein Gemini API-Key konfiguriert."}

        today_cost = self.db.get_today_api_cost_eur()
        if today_cost >= self.settings.daily_api_cost_limit_eur:
            return {"status": "SKIPPED", "reason": "Tages-API-Kostenlimit bereits erreicht."}

        today_utc = datetime.now(timezone.utc).date().isoformat()
        trades_today = self.db.query_all(
            "SELECT * FROM trades WHERE substr(closed_at, 1, 10) = ? ORDER BY closed_at ASC",
            (today_utc,),
        )
        cycles_today = self.db.query_all(
            "SELECT id, status, rejected_orders_json FROM ai_cycles WHERE substr(timestamp, 1, 10) = ?",
            (today_utc,),
        )
        x_rows_today = self.db.query_all(
            "SELECT source, title, matched_assets_json, first_seen_at "
            "FROM seen_news WHERE substr(first_seen_at, 1, 10) = ? AND source LIKE '[X-SOCIAL |%' "
            "ORDER BY first_seen_at DESC LIMIT 30",
            (today_utc,),
        )
        x_signals_today: list[dict[str, Any]] = []
        for xr in x_rows_today:
            try:
                assets = json.loads(xr.get("matched_assets_json") or "[]")
            except Exception:
                assets = []
            x_signals_today.append(
                {
                    "source": xr["source"],
                    "text": xr["title"],
                    "assets": assets,
                    "seen_at": xr["first_seen_at"],
                }
            )
        open_positions = self.db.get_open_positions()
        summary = self.engine.get_portfolio_summary()

        wins = sum(1 for t in trades_today if float(t.get("net_pnl_usd", 0.0)) > 0)
        total_cnt = len(trades_today)
        win_rate = round((wins / total_cnt) * 100.0, 1) if total_cnt > 0 else 0.0
        daily_net_pnl = round(sum(float(t.get("net_pnl_usd", 0.0)) for t in trades_today), 2)

        try:
            review_res = await self.ai_trader.run_daily_review(
                review_date=review_date,
                portfolio_summary=summary,
                trades_today=trades_today,
                open_positions=open_positions,
                cycles_today=cycles_today,
                eurusd_rate=self.market_data.last_eurusd_rate,
                x_signals_today=x_signals_today,
            )
            payload = review_res["review"]
            usage = review_res["usage"]

            self.db.execute(
                """
                INSERT INTO daily_reviews (
                    review_date, timestamp, trades_analyzed_count, daily_net_pnl_usd,
                    win_rate_pct, summary, mistakes_json, lessons_learned_json,
                    rating_score, input_tokens, output_tokens, thinking_tokens, cost_eur
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_date,
                    now_iso,
                    total_cnt,
                    daily_net_pnl,
                    win_rate,
                    payload["summary"],
                    json.dumps(payload["mistakes"], ensure_ascii=False),
                    json.dumps(payload["lessons_learned"], ensure_ascii=False),
                    int(payload["rating_score"]),
                    int(usage.get("input_tokens", 0)),
                    int(usage.get("output_tokens", 0)),
                    int(usage.get("thinking_tokens", 0)),
                    float(usage.get("cost_eur", 0.0)),
                ),
            )
            await self.ha_bridge.send_notification(
                title=f"AI Trading Tages-Review ({review_date}) — {payload['rating_score']}/10",
                message=f"Tages-PnL: ${daily_net_pnl:+.2f} | {payload['summary']}",
            )
            await self.sync_ha_sensors()
            logger.info("Tages-Review für %s gespeichert (Score %d/10)", review_date, payload["rating_score"])
            return {"status": "COMPLETED", "review_date": review_date, "review": payload}
        except Exception as exc:
            logger.exception("Tages-Review Fehler: %s", exc)
            return {"status": "ERROR", "error": str(exc)}
