from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from app.database import Database, utc_now_iso
from app.universe import ASSET_MAP, is_market_open, round_price

logger = logging.getLogger(__name__)

FEE_RATE = 0.0010       # 0.10% Gebühr pro Ausführung (Eröffnung & Schließung)
SLIPPAGE_RATE = 0.0002  # 0.02% Slippage pro Ausführung
MAX_OPEN_POSITIONS = 5
MAX_POSITION_EQUITY_PCT = 0.20
DAILY_LOSS_LIMIT_PCT = -5.0


def calc_unrealized_pnl(side: str, entry_price: float, current_price: float, quantity: float) -> float:
    if side == "LONG":
        return (current_price - entry_price) * quantity
    return (entry_price - current_price) * quantity


def calc_liquidation_price(side: str, entry_price: float, leverage: float) -> float:
    # Isolated margin liquidation at ~90% margin loss
    buffer = 0.90 / max(leverage, 1.0)
    if side == "LONG":
        px = entry_price * max(0.01, 1.0 - buffer)
    else:
        px = entry_price * (1.0 + buffer)
    return round_price(px) or px


class TradingEngine:
    """Enforces all hard risk limits, fees, slippage, SL/TP/liquidation, and daily Circuit Breaker."""

    def __init__(self, db: Database, initial_capital_usd: float = 10000.0) -> None:
        self.db = db
        self.initial_capital_usd = initial_capital_usd
        self._lock = asyncio.Lock()
        self.db.ensure_initial_state(initial_capital_usd)

    def get_cash_usd(self) -> float:
        return float(self.db.get_state("cash_usd", str(self.initial_capital_usd)) or self.initial_capital_usd)

    def is_paused(self) -> bool:
        return (self.db.get_state("is_paused", "false") or "false").lower() == "true"

    def set_paused(self, paused: bool) -> None:
        self.db.set_state("is_paused", "true" if paused else "false")

    def get_portfolio_summary(self, spot_prices: dict[str, float] | None = None) -> dict[str, Any]:
        cash_usd = self.get_cash_usd()
        open_positions = self.db.get_open_positions()
        locked_margin = 0.0
        unrealized_pnl = 0.0

        for pos in open_positions:
            price = (spot_prices or {}).get(pos["asset"]) or float(pos["current_price"])
            upnl = calc_unrealized_pnl(pos["side"], float(pos["entry_price"]), float(price), float(pos["quantity"]))
            locked_margin += float(pos["margin_usd"])
            unrealized_pnl += upnl

        total_equity = cash_usd + locked_margin + unrealized_pnl
        initial_cap = float(self.db.get_state("initial_capital_usd", str(self.initial_capital_usd)) or self.initial_capital_usd)

        today_utc = datetime.now(timezone.utc).date().isoformat()
        day_start_date = self.db.get_state("day_start_date", today_utc)
        day_start_equity = float(self.db.get_state("day_start_equity_usd", str(total_equity)) or total_equity)

        if day_start_date != today_utc:
            self.db.set_state("day_start_date", today_utc)
            self.db.set_state("day_start_equity_usd", f"{total_equity:.6f}")
            day_start_equity = total_equity

        daily_pnl_pct = ((total_equity - day_start_equity) / day_start_equity * 100.0) if day_start_equity > 0 else 0.0
        cb_date = self.db.get_state("circuit_breaker_date", "") or ""
        circuit_breaker_active = (cb_date == today_utc) or (daily_pnl_pct <= DAILY_LOSS_LIMIT_PCT)
        if daily_pnl_pct <= DAILY_LOSS_LIMIT_PCT and cb_date != today_utc:
            self.db.set_state("circuit_breaker_date", today_utc)
            circuit_breaker_active = True
            logger.warning("Tages-Notbremse (Circuit Breaker) aktiviert! Tagesverlust: %.2f%%", daily_pnl_pct)

        total_pnl_usd = total_equity - initial_cap
        total_pnl_pct = (total_pnl_usd / initial_cap * 100.0) if initial_cap > 0 else 0.0

        realized_row = self.db.query_one("SELECT COALESCE(SUM(net_pnl_usd), 0.0) AS s FROM trades")
        realized_cum = float((realized_row or {}).get("s", 0.0))

        return {
            "initial_capital_usd": round(initial_cap, 2),
            "cash_usd": round(cash_usd, 2),
            "locked_margin_usd": round(locked_margin, 2),
            "unrealized_pnl_usd": round(unrealized_pnl, 2),
            "total_equity_usd": round(total_equity, 2),
            "total_pnl_usd": round(total_pnl_usd, 2),
            "total_pnl_pct": round(total_pnl_pct, 2),
            "realized_pnl_cum_usd": round(realized_cum, 2),
            "open_positions_count": len(open_positions),
            "daily_pnl_pct": round(daily_pnl_pct, 2),
            "day_start_equity_usd": round(day_start_equity, 2),
            "circuit_breaker_active": circuit_breaker_active,
            "is_paused": self.is_paused(),
        }

    def _close_position_in_tx(
        self,
        conn: Any,
        pos: dict[str, Any],
        exit_price: float,
        close_reason: str,
        exit_reasoning: str,
        now_iso: str,
    ) -> dict[str, Any]:
        entry_price = float(pos["entry_price"])
        quantity = float(pos["quantity"])
        margin_usd = float(pos["margin_usd"])
        entry_fee = float(pos["entry_fee_usd"])
        entry_slippage = float(pos["entry_slippage_usd"])

        gross_pnl = calc_unrealized_pnl(pos["side"], entry_price, exit_price, quantity)
        exit_notional = exit_price * quantity
        exit_fee = exit_notional * FEE_RATE
        exit_slippage = exit_notional * SLIPPAGE_RATE

        returned_cash = max(0.0, margin_usd + gross_pnl - exit_fee - exit_slippage)
        total_fees = entry_fee + exit_fee
        total_slippage = entry_slippage + exit_slippage
        net_pnl = returned_cash - margin_usd - entry_fee - entry_slippage
        rom_pct = (net_pnl / margin_usd * 100.0) if margin_usd > 0 else 0.0

        cash_row = conn.execute("SELECT value FROM bot_state WHERE key = 'cash_usd'").fetchone()
        current_cash = float(cash_row["value"]) if cash_row else self.initial_capital_usd
        new_cash = current_cash + returned_cash

        conn.execute(
            """
            UPDATE bot_state SET value = ?, updated_at = ? WHERE key = 'cash_usd'
            """,
            (f"{new_cash:.6f}", now_iso),
        )
        conn.execute(
            """
            UPDATE positions
            SET status = 'CLOSED', current_price = ?, exit_price = ?,
                unrealized_pnl_usd = 0.0, closed_at = ?, close_reason = ?
            WHERE id = ?
            """,
            (round_price(exit_price) or exit_price, round_price(exit_price) or exit_price, now_iso, close_reason, pos["id"]),
        )
        conn.execute(
            """
            INSERT INTO trades (
                position_id, asset, asset_class, side, entry_price, exit_price, quantity,
                margin_usd, leverage, notional_usd, stop_loss, take_profit,
                gross_pnl_usd, fees_usd, slippage_usd, net_pnl_usd, return_on_margin_pct,
                close_reason, confidence, entry_reasoning, exit_reasoning, opened_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pos["id"],
                pos["asset"],
                pos["asset_class"],
                pos["side"],
                entry_price,
                round_price(exit_price) or exit_price,
                quantity,
                margin_usd,
                float(pos["leverage"]),
                float(pos["notional_usd"]),
                float(pos["stop_loss"]),
                float(pos["take_profit"]),
                round(gross_pnl, 4),
                round(total_fees, 4),
                round(total_slippage, 4),
                round(net_pnl, 4),
                round(rom_pct, 2),
                close_reason,
                int(pos["confidence"]),
                pos["ai_reasoning"],
                exit_reasoning,
                pos["opened_at"],
                now_iso,
            ),
        )
        return {
            "action": "CLOSE",
            "asset": pos["asset"],
            "side": pos["side"],
            "close_reason": close_reason,
            "entry_price": entry_price,
            "exit_price": round_price(exit_price) or exit_price,
            "net_pnl_usd": round(net_pnl, 2),
            "fees_usd": round(total_fees, 2),
            "slippage_usd": round(total_slippage, 2),
        }

    def _validate_open_order(
        self,
        decision: dict[str, Any],
        snapshots: dict[str, dict[str, Any]],
        summary: dict[str, Any],
        open_positions: list[dict[str, Any]],
        now_utc: datetime,
    ) -> tuple[bool, str, dict[str, Any]]:
        asset = str(decision.get("asset", "")).strip()
        action = str(decision.get("action", "")).strip()
        spec = ASSET_MAP.get(asset)
        if spec is None:
            return False, f"Unbekanntes Asset '{asset}' (nicht im 32-Asset-Universum).", {}

        if summary["circuit_breaker_active"]:
            return False, f"Tages-Notbremse aktiv (Tagesverlust {summary['daily_pnl_pct']:.2f}% <= -5,0%). Keine neuen Positionen bis 00:00 UTC.", {}

        market_open, market_reason = is_market_open(asset, now_utc)
        if not market_open:
            return False, f"Markt geschlossen für {asset}: {market_reason}", {}

        if len(open_positions) >= MAX_OPEN_POSITIONS:
            return False, f"Maximale Anzahl offener Positionen ({MAX_OPEN_POSITIONS}) bereits erreicht.", {}

        if any(p["asset"] == asset for p in open_positions):
            return False, f"Position in {asset} ist bereits geöffnet (keine Doppelpositionen erlaubt).", {}

        snap = snapshots.get(asset)
        if not snap or not snap.get("price_usd") or float(snap["price_usd"]) <= 0:
            return False, f"Kein aktueller USD-Marktkurs für {asset} verfügbar.", {}

        entry_price = float(snap["price_usd"])
        try:
            margin_usd = float(decision.get("margin_usd", 0.0))
            leverage = float(decision.get("leverage", 0.0))
            stop_loss = float(decision.get("stop_loss", 0.0))
            take_profit = float(decision.get("take_profit", 0.0))
            confidence = int(decision.get("confidence", 0))
        except (TypeError, ValueError):
            return False, "Ungültige numerische Order-Parameter.", {}

        reasoning = str(decision.get("reasoning", "")).strip() or "Keine Begründung angegeben."

        total_equity = float(summary["total_equity_usd"])
        max_margin = total_equity * MAX_POSITION_EQUITY_PCT
        if margin_usd <= 0:
            return False, f"Ungültige Margin ({margin_usd:.2f} USD <= 0).", {}
        if margin_usd > max_margin + 0.01:
            return False, (
                f"Positionsgröße {margin_usd:.2f} USD überschreitet 20%-Limit "
                f"(max. {max_margin:.2f} USD bei {total_equity:.2f} USD Kapital)."
            ), {}

        if leverage < 1.0 or leverage > spec.max_leverage + 1e-6:
            return False, (
                f"Hebel {leverage:.2f}x verletzt Limit für {spec.asset_class} "
                f"(erlaubt: 1.0x bis {spec.max_leverage:.1f}x)."
            ), {}

        notional_usd = margin_usd * leverage
        entry_fee = notional_usd * FEE_RATE
        entry_slippage = notional_usd * SLIPPAGE_RATE
        total_cash_needed = margin_usd + entry_fee + entry_slippage
        cash_available = float(summary["cash_usd"])
        if total_cash_needed > cash_available + 1e-4:
            return False, (
                f"Nicht genügend freies Kapital: benötigt {total_cash_needed:.2f} USD "
                f"(inkl. Gebühren/Slippage), verfügbar {cash_available:.2f} USD."
            ), {}

        if stop_loss <= 0 or take_profit <= 0:
            return False, "Pflicht-Stop-Loss und Take-Profit müssen größer als 0 sein.", {}

        side = "LONG" if action == "BUY_LONG" else "SHORT"
        liq_price = calc_liquidation_price(side, entry_price, leverage)

        if side == "LONG":
            if not (stop_loss < entry_price < take_profit):
                return False, (
                    f"Ungültige LONG SL/TP-Preise: SL ({stop_loss}) < Entry ({entry_price}) < TP ({take_profit}) verletzt."
                ), {}
            if stop_loss <= liq_price:
                return False, (
                    f"LONG Stop-Loss ({stop_loss}) liegt auf/unter Liquidationspreis ({liq_price})."
                ), {}
        else:
            if not (take_profit < entry_price < stop_loss):
                return False, (
                    f"Ungültige SHORT SL/TP-Preise: TP ({take_profit}) < Entry ({entry_price}) < SL ({stop_loss}) verletzt."
                ), {}
            if stop_loss >= liq_price:
                return False, (
                    f"SHORT Stop-Loss ({stop_loss}) liegt auf/über Liquidationspreis ({liq_price})."
                ), {}

        return True, "", {
            "asset": asset,
            "asset_class": spec.asset_class,
            "side": side,
            "entry_price": entry_price,
            "quantity": notional_usd / entry_price,
            "margin_usd": round(margin_usd, 4),
            "leverage": round(leverage, 2),
            "notional_usd": round(notional_usd, 4),
            "stop_loss": round_price(stop_loss) or stop_loss,
            "take_profit": round_price(take_profit) or take_profit,
            "liquidation_price": liq_price,
            "entry_fee_usd": round(entry_fee, 4),
            "entry_slippage_usd": round(entry_slippage, 4),
            "confidence": max(0, min(100, confidence)),
            "reasoning": reasoning,
        }

    async def process_ai_decisions(
        self,
        decisions: list[dict[str, Any]],
        snapshots: dict[str, dict[str, Any]],
        cycle_id: int,
        now_utc: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Validate and execute AI decisions atomically under lock: CLOSE first, HOLD, then OPENs."""
        async with self._lock:
            ref_now = now_utc or datetime.now(timezone.utc)
            now_iso = ref_now.replace(microsecond=0).isoformat()
            executed: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []

            # Prioritize CLOSE -> HOLD -> BUY_LONG/SELL_SHORT
            priority = {"CLOSE": 0, "HOLD": 1, "BUY_LONG": 2, "SELL_SHORT": 2}
            ordered = sorted(
                decisions,
                key=lambda d: priority.get(str(d.get("action", "")).upper(), 3),
            )

            spot_map = {
                sym: float(s["price_usd"])
                for sym, s in snapshots.items()
                if s.get("price_usd")
            }

            for dec in ordered:
                action = str(dec.get("action", "")).upper().strip()
                asset = str(dec.get("asset", "")).strip()

                if action == "HOLD":
                    executed.append(
                        {
                            "action": "HOLD",
                            "asset": asset,
                            "reasoning": str(dec.get("reasoning", "")).strip(),
                        }
                    )
                    continue

                if action == "CLOSE":
                    open_positions = self.db.get_open_positions()
                    target = next((p for p in open_positions if p["asset"] == asset), None)
                    if target is None:
                        rejected.append(
                            {
                                "action": "CLOSE",
                                "asset": asset,
                                "reason": f"Keine offene Position für {asset} gefunden.",
                            }
                        )
                        continue
                    market_open, market_reason = is_market_open(asset, ref_now)
                    if not market_open:
                        rejected.append(
                            {
                                "action": "CLOSE",
                                "asset": asset,
                                "reason": f"Schließung blockiert: {market_reason}",
                            }
                        )
                        continue
                    exit_px = spot_map.get(asset) or float(target["current_price"])
                    with self.db.transaction() as conn:
                        res = self._close_position_in_tx(
                            conn,
                            target,
                            exit_px,
                            "AI_CLOSE",
                            str(dec.get("reasoning", "KI hat Position geschlossen.")),
                            now_iso,
                        )
                    executed.append(res)
                    logger.info(
                        "AI CLOSE %s @ %.4f -> Net PnL: %+.2f USD",
                        asset,
                        exit_px,
                        res["net_pnl_usd"],
                    )
                    continue

                if action in ("BUY_LONG", "SELL_SHORT"):
                    summary = self.get_portfolio_summary(spot_map)
                    open_positions = self.db.get_open_positions()
                    ok, reason, order = self._validate_open_order(
                        dec, snapshots, summary, open_positions, ref_now
                    )
                    if not ok:
                        rejected.append(
                            {
                                "action": action,
                                "asset": asset,
                                "reason": reason,
                            }
                        )
                        logger.warning("Order abgelehnt [%s %s]: %s", action, asset, reason)
                        continue

                    with self.db.transaction() as conn:
                        cash_row = conn.execute(
                            "SELECT value FROM bot_state WHERE key = 'cash_usd'"
                        ).fetchone()
                        cur_cash = float(cash_row["value"]) if cash_row else self.initial_capital_usd
                        new_cash = cur_cash - (
                            order["margin_usd"] + order["entry_fee_usd"] + order["entry_slippage_usd"]
                        )
                        conn.execute(
                            "UPDATE bot_state SET value = ?, updated_at = ? WHERE key = 'cash_usd'",
                            (f"{new_cash:.6f}", now_iso),
                        )
                        conn.execute(
                            """
                            INSERT INTO positions (
                                asset, asset_class, side, status, entry_price, current_price,
                                quantity, margin_usd, leverage, notional_usd, stop_loss, take_profit,
                                liquidation_price, entry_fee_usd, entry_slippage_usd, unrealized_pnl_usd,
                                confidence, ai_reasoning, opened_at, cycle_id
                            ) VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?)
                            """,
                            (
                                order["asset"],
                                order["asset_class"],
                                order["side"],
                                order["entry_price"],
                                order["entry_price"],
                                order["quantity"],
                                order["margin_usd"],
                                order["leverage"],
                                order["notional_usd"],
                                order["stop_loss"],
                                order["take_profit"],
                                order["liquidation_price"],
                                order["entry_fee_usd"],
                                order["entry_slippage_usd"],
                                order["confidence"],
                                order["reasoning"],
                                now_iso,
                                cycle_id,
                            ),
                        )
                    executed.append(
                        {
                            "action": action,
                            "asset": order["asset"],
                            "side": order["side"],
                            "entry_price": order["entry_price"],
                            "margin_usd": round(order["margin_usd"], 2),
                            "leverage": order["leverage"],
                            "stop_loss": order["stop_loss"],
                            "take_profit": order["take_profit"],
                            "fees_usd": round(order["entry_fee_usd"], 2),
                            "slippage_usd": round(order["entry_slippage_usd"], 2),
                        }
                    )
                    logger.info(
                        "Order ausgeführt [%s %s] Margin=%.2f USD | %sx | Entry=%.4f | SL=%.4f | TP=%.4f",
                        order["side"],
                        order["asset"],
                        order["margin_usd"],
                        order["leverage"],
                        order["entry_price"],
                        order["stop_loss"],
                        order["take_profit"],
                    )
                    continue

                rejected.append(
                    {
                        "action": action or "UNKNOWN",
                        "asset": asset,
                        "reason": f"Unbekannte Order-Aktion '{action}'.",
                    }
                )

            return executed, rejected

    async def monitor_positions(
        self,
        spot_prices: dict[str, float],
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Check open positions every 60-120s for SL, TP, or Liquidation triggers."""
        async with self._lock:
            ref_now = now_utc or datetime.now(timezone.utc)
            now_iso = ref_now.replace(microsecond=0).isoformat()
            open_positions = self.db.get_open_positions()
            if not open_positions:
                return []

            closed_events: list[dict[str, Any]] = []
            with self.db.transaction() as conn:
                for pos in open_positions:
                    sym = pos["asset"]
                    spot = spot_prices.get(sym)
                    if spot is None or spot <= 0:
                        continue

                    upnl = calc_unrealized_pnl(
                        pos["side"], float(pos["entry_price"]), float(spot), float(pos["quantity"])
                    )
                    conn.execute(
                        "UPDATE positions SET current_price = ?, unrealized_pnl_usd = ? WHERE id = ?",
                        (round_price(spot) or spot, round(upnl, 4), pos["id"]),
                    )

                    market_open, _ = is_market_open(sym, ref_now)
                    if not market_open:
                        continue

                    sl = float(pos["stop_loss"])
                    tp = float(pos["take_profit"])
                    liq = float(pos["liquidation_price"])
                    trigger_reason: str | None = None

                    if pos["side"] == "LONG":
                        if spot <= liq:
                            trigger_reason = "LIQUIDATION"
                        elif spot <= sl:
                            trigger_reason = "STOP_LOSS"
                        elif spot >= tp:
                            trigger_reason = "TAKE_PROFIT"
                    else:
                        if spot >= liq:
                            trigger_reason = "LIQUIDATION"
                        elif spot >= sl:
                            trigger_reason = "STOP_LOSS"
                        elif spot <= tp:
                            trigger_reason = "TAKE_PROFIT"

                    if trigger_reason:
                        event = self._close_position_in_tx(
                            conn,
                            pos,
                            spot,
                            trigger_reason,
                            f"Automatische Auslösung durch Preis-Monitor ({trigger_reason} @ {spot})",
                            now_iso,
                        )
                        closed_events.append(event)
                        logger.info(
                            "Auto-Close [%s] %s (%s) @ %.4f -> Net PnL: %+.2f USD",
                            trigger_reason,
                            sym,
                            pos["side"],
                            spot,
                            event["net_pnl_usd"],
                        )

            # Update circuit breaker state if unrealized/realized loss breached -5%
            self.get_portfolio_summary(spot_prices)
            return closed_events

    async def record_portfolio_snapshot(self, spot_prices: dict[str, float]) -> dict[str, Any]:
        """Record hourly equity curve snapshot alongside normalized SPY & BTC buy-and-hold benchmarks."""
        async with self._lock:
            summary = self.get_portfolio_summary(spot_prices)
            now_iso = utc_now_iso()
            initial_cap = float(summary["initial_capital_usd"])

            spy_price = spot_prices.get("SPY")
            btc_price = spot_prices.get("BTC/USDT")

            spy_start = self.db.get_state("spy_start_price", "") or ""
            btc_start = self.db.get_state("btc_start_price", "") or ""

            if not spy_start and spy_price and spy_price > 0:
                self.db.set_state("spy_start_price", f"{spy_price:.6f}")
                spy_start = str(spy_price)
            if not btc_start and btc_price and btc_price > 0:
                self.db.set_state("btc_start_price", f"{btc_price:.6f}")
                btc_start = str(btc_price)

            spy_benchmark = (
                round(initial_cap * (spy_price / float(spy_start)), 2)
                if spy_price and spy_start and float(spy_start) > 0
                else None
            )
            btc_benchmark = (
                round(initial_cap * (btc_price / float(btc_start)), 2)
                if btc_price and btc_start and float(btc_start) > 0
                else None
            )

            self.db.execute(
                """
                INSERT INTO portfolio_snapshots (
                    timestamp, total_equity_usd, cash_usd, locked_margin_usd,
                    unrealized_pnl_usd, realized_pnl_cum_usd, open_positions_count,
                    spy_price, btc_price, spy_benchmark_usd, btc_benchmark_usd, daily_pnl_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    summary["total_equity_usd"],
                    summary["cash_usd"],
                    summary["locked_margin_usd"],
                    summary["unrealized_pnl_usd"],
                    summary["realized_pnl_cum_usd"],
                    summary["open_positions_count"],
                    spy_price,
                    btc_price,
                    spy_benchmark,
                    btc_benchmark,
                    summary["daily_pnl_pct"],
                ),
            )
            return summary
