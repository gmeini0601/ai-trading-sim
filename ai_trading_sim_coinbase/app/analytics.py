from __future__ import annotations

import csv
import io
import json
import math
from datetime import datetime, timezone
from typing import Any

from app.database import Database
from app.settings import Settings
from app.trading_engine import TradingEngine


def compute_max_drawdown_pct(equity_series: list[float]) -> float:
    if len(equity_series) < 2:
        return 0.0
    peak = equity_series[0]
    max_dd = 0.0
    for eq in equity_series:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = ((eq - peak) / peak) * 100.0
            if dd < max_dd:
                max_dd = dd
    return round(abs(max_dd), 2)


SHARPE_MIN_DAYS = 14
SHARPE_INSUFFICIENT_DATA = "n/a (<14 Tage)"


def compute_sharpe_ratio(
    snapshots: list[dict[str, Any]] | list[float],
    trades: list[dict[str, Any]] | None = None,
    current_equity_usd: float | None = None,
    is_crypto_only: bool = False,
    min_days: int = SHARPE_MIN_DAYS,
) -> float | str:
    """
    Compute annualized Sharpe ratio from daily closing equity returns.
    Requires at least `min_days` (default 14) distinct UTC trading days;
    returns "n/a (<14 Tage)" when fewer days are available.
    """
    daily_close: dict[str, float] = {}
    for row in snapshots:
        if isinstance(row, dict):
            ts = str(row.get("timestamp") or "").strip()
            day = ts[:10]
            try:
                eq = float(row.get("total_equity_usd") or 0.0)
            except (TypeError, ValueError):
                continue
            if len(day) == 10 and eq > 0:
                daily_close[day] = eq

    if current_equity_usd is not None and current_equity_usd > 0 and daily_close:
        today_utc = datetime.now(timezone.utc).date().isoformat()
        daily_close[today_utc] = float(current_equity_usd)

    if len(daily_close) < min_days:
        return SHARPE_INSUFFICIENT_DATA

    ordered_days = sorted(daily_close.keys())
    daily_values = [daily_close[d] for d in ordered_days]
    returns: list[float] = []
    for i in range(1, len(daily_values)):
        prev = daily_values[i - 1]
        curr = daily_values[i]
        if prev > 0:
            returns.append((curr - prev) / prev)

    if len(returns) < 2:
        return SHARPE_INSUFFICIENT_DATA

    mean_r = sum(returns) / len(returns)
    variance = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
    std_r = math.sqrt(variance)
    if std_r <= 1e-9:
        return 0.0
    annual_factor = math.sqrt(365.0) if is_crypto_only else math.sqrt(252.0)
    sharpe = (mean_r / std_r) * annual_factor
    return round(max(-99.0, min(99.0, sharpe)), 2)


def _group_trade_stats(trades: list[dict[str, Any]], key: str, ordered_keys: list[str]) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {k: [] for k in ordered_keys}
    for t in trades:
        k = str(t.get(key, "OTHER"))
        buckets.setdefault(k, []).append(t)

    rows: list[dict[str, Any]] = []
    for k in ordered_keys:
        items = buckets.get(k, [])
        total = len(items)
        wins = sum(1 for t in items if float(t.get("net_pnl_usd", 0.0)) > 0)
        losses = sum(1 for t in items if float(t.get("net_pnl_usd", 0.0)) <= 0)
        net_pnl = sum(float(t.get("net_pnl_usd", 0.0)) for t in items)
        fees = sum(float(t.get("fees_usd", 0.0)) + float(t.get("slippage_usd", 0.0)) for t in items)
        avg_rom = (
            sum(float(t.get("return_on_margin_pct", 0.0)) for t in items) / total
            if total > 0
            else 0.0
        )
        rows.append(
            {
                "category": k,
                "trades_count": total,
                "wins": wins,
                "losses": losses,
                "win_rate_pct": round((wins / total) * 100.0, 1) if total > 0 else 0.0,
                "net_pnl_usd": round(net_pnl, 2),
                "avg_return_pct": round(avg_rom, 2),
                "total_costs_usd": round(fees, 2),
            }
        )
    return rows


def compute_spot_long_benchmark(
    trades: list[dict[str, Any]],
    initial_capital_usd: float,
    spot_fee_rate: float = 0.004,
) -> dict[str, Any]:
    """
    Evaluate all closed CRYPTO LONG trades normalized to 1.0x Spot sizing (margin_usd)
    with realistic 0.40% fee per order (~0.80% roundtrip) as a Coinbase/BSDEX Spot benchmark.
    """
    crypto_longs = [
        t
        for t in trades
        if str(t.get("asset_class", "")).upper() == "CRYPTO"
        and str(t.get("side", "")).upper() == "LONG"
    ]

    count = 0
    wins = 0
    total_net_1x = 0.0
    total_ret_pct_1x = 0.0
    actual_leveraged_net = 0.0

    for t in crypto_longs:
        margin_usd = float(t.get("margin_usd") or 0.0)
        if margin_usd <= 0:
            continue
        entry_px = float(t.get("entry_price") or 0.0)
        exit_px = float(t.get("exit_price") or 0.0)
        lev = max(1.0, float(t.get("leverage") or 1.0))

        if entry_px > 0 and exit_px > 0:
            qty_1x = margin_usd / entry_px
            gross_1x = (exit_px - entry_px) * qty_1x
        else:
            gross_1x = float(t.get("gross_pnl_usd") or 0.0) / lev

        entry_fee_1x = margin_usd * spot_fee_rate
        exit_notional_1x = max(0.0, margin_usd + gross_1x)
        exit_fee_1x = exit_notional_1x * spot_fee_rate
        returned_1x = max(0.0, margin_usd + gross_1x - exit_fee_1x)
        net_1x = returned_1x - margin_usd - entry_fee_1x
        ret_pct_1x = (net_1x / margin_usd) * 100.0

        count += 1
        if net_1x > 0:
            wins += 1
        total_net_1x += net_1x
        total_ret_pct_1x += ret_pct_1x
        actual_leveraged_net += float(t.get("net_pnl_usd") or 0.0)

    win_rate_pct = round((wins / count) * 100.0, 1) if count > 0 else 0.0
    net_pnl_usd = round(total_net_1x, 2)
    net_pnl_pct = (
        round((total_net_1x / initial_capital_usd) * 100.0, 2)
        if initial_capital_usd > 0
        else 0.0
    )
    avg_return_per_trade_pct = round(total_ret_pct_1x / count, 2) if count > 0 else 0.0

    return {
        "trades_count": count,
        "wins": wins,
        "losses": count - wins,
        "win_rate_pct": win_rate_pct,
        "net_pnl_usd": net_pnl_usd,
        "net_pnl_pct": net_pnl_pct,
        "avg_return_per_trade_pct": avg_return_per_trade_pct,
        "spot_fee_pct_per_order": round(spot_fee_rate * 100.0, 2),
        "actual_crypto_long_pnl_usd": round(actual_leveraged_net, 2),
    }


class AnalyticsService:
    """Computes portfolio KPIs, benchmarks, risk metrics, breakdowns, and exports."""

    def __init__(self, db: Database, engine: TradingEngine, settings: Settings) -> None:
        self.db = db
        self.engine = engine
        self.settings = settings

    def get_dashboard_payload(self, spot_prices: dict[str, float] | None = None) -> dict[str, Any]:
        summary = self.engine.get_portfolio_summary(spot_prices)
        trades = self.db.get_all_trades()
        snapshots = self.db.query_all(
            "SELECT * FROM portfolio_snapshots ORDER BY timestamp ASC LIMIT 2000"
        )

        total_trades = len(trades)
        wins = sum(1 for t in trades if float(t.get("net_pnl_usd", 0.0)) > 0)
        win_rate_pct = round((wins / total_trades) * 100.0, 1) if total_trades > 0 else 0.0

        equity_series = [float(s["total_equity_usd"]) for s in snapshots]
        equity_series.append(float(summary["total_equity_usd"]))
        max_drawdown_pct = compute_max_drawdown_pct(equity_series)
        is_crypto_only = (
            self.settings.trading_profile == "coinbase_spot"
            or self.settings.spot_long_only
        )
        sharpe_ratio = compute_sharpe_ratio(
            snapshots,
            trades,
            current_equity_usd=float(summary["total_equity_usd"]),
            is_crypto_only=is_crypto_only,
        )

        cost_breakdown = self.db.get_api_costs_breakdown()
        api_cost_today = round(float(cost_breakdown["total_today_eur"]), 4)
        api_cost_month = round(float(cost_breakdown["total_month_eur"]), 4)

        started_str = self.db.get_state("simulation_started_at")
        sim_day = 1
        if started_str:
            try:
                started_dt = datetime.fromisoformat(started_str)
                delta = datetime.now(timezone.utc) - started_dt
                sim_day = max(1, min(self.settings.simulation_days, delta.days + 1))
            except Exception:
                sim_day = 1

        # Build Equity Curve points (Bot vs SPY vs BTC)
        initial_cap = float(summary["initial_capital_usd"])
        curve: list[dict[str, Any]] = []
        for s in snapshots:
            curve.append(
                {
                    "timestamp": s["timestamp"],
                    "bot_equity_usd": round(float(s["total_equity_usd"]), 2),
                    "spy_benchmark_usd": (
                        round(float(s["spy_benchmark_usd"]), 2)
                        if s["spy_benchmark_usd"] is not None
                        else initial_cap
                    ),
                    "btc_benchmark_usd": (
                        round(float(s["btc_benchmark_usd"]), 2)
                        if s["btc_benchmark_usd"] is not None
                        else initial_cap
                    ),
                }
            )

        # Append live current point
        spy_start = self.db.get_state("spy_start_price", "") or ""
        btc_start = self.db.get_state("btc_start_price", "") or ""
        spy_px = (spot_prices or {}).get("SPY")
        btc_px = (spot_prices or {}).get("BTC/USDT")
        live_spy_bm = (
            round(initial_cap * (spy_px / float(spy_start)), 2)
            if spy_px and spy_start and float(spy_start) > 0
            else (curve[-1]["spy_benchmark_usd"] if curve else initial_cap)
        )
        live_btc_bm = (
            round(initial_cap * (btc_px / float(btc_start)), 2)
            if btc_px and btc_start and float(btc_start) > 0
            else (curve[-1]["btc_benchmark_usd"] if curve else initial_cap)
        )
        curve.append(
            {
                "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "bot_equity_usd": summary["total_equity_usd"],
                "spy_benchmark_usd": live_spy_bm,
                "btc_benchmark_usd": live_btc_bm,
            }
        )

        last_cycle = self.db.query_one(
            "SELECT id, timestamp, status, trigger_source, cost_eur, error_message "
            "FROM ai_cycles ORDER BY id DESC LIMIT 1"
        )

        return {
            "summary": summary,
            "kpis": {
                "win_rate_pct": win_rate_pct,
                "total_trades": total_trades,
                "winning_trades": wins,
                "losing_trades": total_trades - wins,
                "sharpe_ratio": sharpe_ratio,
                "max_drawdown_pct": max_drawdown_pct,
            },
            "api_costs": {
                "today_eur": api_cost_today,
                "month_eur": api_cost_month,
                "gemini_today_eur": round(float(cost_breakdown["gemini_today_eur"]), 4),
                "gemini_month_eur": round(float(cost_breakdown["gemini_month_eur"]), 4),
                "x_today_eur": round(float(cost_breakdown["x_today_eur"]), 4),
                "x_month_eur": round(float(cost_breakdown["x_month_eur"]), 4),
                "x_today_usd": round(float(cost_breakdown["x_today_usd"]), 4),
                "x_month_usd": round(float(cost_breakdown["x_month_usd"]), 4),
                "x_today_posts": int(cost_breakdown["x_today_posts"]),
                "x_month_posts": int(cost_breakdown["x_month_posts"]),
                "x_today_calls": int(cost_breakdown["x_today_calls"]),
                "daily_limit_eur": round(self.settings.daily_api_cost_limit_eur, 2),
                "cap_reached": api_cost_today >= self.settings.daily_api_cost_limit_eur,
            },
            "system": {
                "gemini_configured": bool(self.settings.gemini_api_key),
                "gemini_model": self.settings.gemini_model,
                "thinking_level": self.settings.thinking_level,
                "simulation_day": sim_day,
                "simulation_days": self.settings.simulation_days,
                "cycle_interval_minutes": self.settings.cycle_interval_minutes,
                "monitor_interval_seconds": self.settings.monitor_interval_seconds,
                "last_cycle": last_cycle,
            },
            "equity_curve": curve,
        }

    def get_analytics_payload(self) -> dict[str, Any]:
        trades = self.db.get_all_trades()
        by_asset_class = _group_trade_stats(
            trades, "asset_class", ["CRYPTO", "STOCKS", "COMMODITIES", "INDICES"]
        )
        by_side = _group_trade_stats(trades, "side", ["LONG", "SHORT"])
        reviews = self.db.get_latest_lessons(limit=14)

        total_fees = sum(float(t.get("fees_usd", 0.0)) for t in trades)
        total_slippage = sum(float(t.get("slippage_usd", 0.0)) for t in trades)
        initial_cap = float(
            self.db.get_state("initial_capital_usd", str(self.settings.initial_capital_usd))
            or self.settings.initial_capital_usd
        )
        spot_long_benchmark = compute_spot_long_benchmark(trades, initial_cap)

        return {
            "by_asset_class": by_asset_class,
            "by_side": by_side,
            "spot_long_benchmark": spot_long_benchmark,
            "cost_drag": {
                "total_fees_usd": round(total_fees, 2),
                "total_slippage_usd": round(total_slippage, 2),
                "total_usd": round(total_fees + total_slippage, 2),
            },
            "daily_reviews": reviews,
        }

    def export_trades_csv(self) -> str:
        trades = self.db.get_all_trades()
        buf = io.StringIO()
        fieldnames = [
            "id",
            "position_id",
            "asset",
            "asset_class",
            "side",
            "entry_price",
            "exit_price",
            "quantity",
            "margin_usd",
            "leverage",
            "notional_usd",
            "stop_loss",
            "take_profit",
            "gross_pnl_usd",
            "fees_usd",
            "slippage_usd",
            "net_pnl_usd",
            "return_on_margin_pct",
            "close_reason",
            "confidence",
            "entry_reasoning",
            "exit_reasoning",
            "opened_at",
            "closed_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for row in trades:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
        return buf.getvalue()

    def export_trades_json(self) -> str:
        trades = self.db.get_all_trades()
        return json.dumps(trades, ensure_ascii=False, indent=2)
