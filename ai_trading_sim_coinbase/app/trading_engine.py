from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Any

from app.database import Database, utc_now_iso
from app.universe import ALL_KNOWN_ASSET_MAP, ASSET_MAP, AssetSpec, is_market_open, round_price

logger = logging.getLogger(__name__)

FEE_RATE = 0.0010       # 0.10% Gebühr pro Ausführung
SLIPPAGE_RATE = 0.0002  # 0.02% Slippage pro Ausführung
MAX_OPEN_POSITIONS = 5
MAX_POSITION_EQUITY_PCT = 0.20
DAILY_LOSS_LIMIT_PCT = -5.0
CRYPTO_PROXY_STOCKS = {"MSTR", "COIN"}
MIN_TP_ROUNDTRIP_MULTIPLIER = 4.0
STOP_LOSS_COOLDOWN_MINUTES = 240
TRADFI_ASSET_CLASSES = {"STOCKS", "INDICES", "COMMODITIES"}


def _parse_utc_iso(raw: str | None) -> datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def calc_unrealized_pnl(side: str, entry_price: float, current_price: float, quantity: float) -> float:
    if side == "LONG":
        return (current_price - entry_price) * quantity
    return (entry_price - current_price) * quantity


def calc_liquidation_price(side: str, entry_price: float, leverage: float) -> float:
    buffer = 0.90 / max(leverage, 1.0)
    if side == "LONG":
        px = entry_price * max(0.01, 1.0 - buffer)
    else:
        px = entry_price * (1.0 + buffer)
    return round_price(px) or px


class TradingEngine:
    """Enforces hard risk limits, Break-Even & ATR Trailing-Stop, cluster & earnings guards, and manual controls."""

    def __init__(
        self,
        db: Database,
        initial_capital_usd: float = 10000.0,
        trailing_stop_enabled: bool = True,
        max_same_class_positions: int = 2,
        earnings_blackout_hours: int = 48,
        spot_long_only: bool = False,
        max_position_equity_pct: float = MAX_POSITION_EQUITY_PCT,
        fee_rate: float = FEE_RATE,
        slippage_rate: float = SLIPPAGE_RATE,
        asset_map: dict[str, AssetSpec] | None = None,
        stop_loss_cooldown_minutes: int = STOP_LOSS_COOLDOWN_MINUTES,
    ) -> None:
        self.db = db
        self.initial_capital_usd = initial_capital_usd
        self.trailing_stop_enabled = trailing_stop_enabled
        self.max_same_class_positions = max(1, max_same_class_positions)
        self.earnings_blackout_hours = max(0, earnings_blackout_hours)
        self.spot_long_only = bool(spot_long_only)
        self.max_position_equity_pct = max(0.01, float(max_position_equity_pct))
        self.fee_rate = max(0.0, float(fee_rate))
        self.slippage_rate = max(0.0, float(slippage_rate))
        self.asset_map: dict[str, AssetSpec] = (
            asset_map if asset_map is not None else ASSET_MAP
        )
        self.stop_loss_cooldown_minutes = max(0, int(stop_loss_cooldown_minutes))
        self._lock = asyncio.Lock()
        self.db.ensure_initial_state(initial_capital_usd)

    def roundtrip_cost_rate(self) -> float:
        return 2.0 * (self.fee_rate + self.slippage_rate)

    def calc_cost_break_even_price(self, side: str, entry_price: float) -> float:
        be_offset = self.roundtrip_cost_rate() + 0.001
        if str(side).upper() == "LONG":
            raw = entry_price * (1.0 + be_offset)
        else:
            raw = entry_price * (1.0 - be_offset)
        return round_price(raw) or raw

    def _get_last_stop_loss_time(self, asset: str) -> datetime | None:
        candidates: list[datetime] = []
        state_dt = _parse_utc_iso(self.db.get_state(f"stop_loss_cooldown:{asset}", ""))
        if state_dt is not None:
            candidates.append(state_dt)
        trade_row = self.db.query_one(
            "SELECT MAX(closed_at) AS last_sl FROM trades WHERE asset = ? AND close_reason = 'STOP_LOSS'",
            (asset,),
        )
        trade_dt = _parse_utc_iso((trade_row or {}).get("last_sl"))
        if trade_dt is not None:
            candidates.append(trade_dt)
        return max(candidates) if candidates else None

    def get_cash_usd(self) -> float:
        return float(
            self.db.get_state("cash_usd", str(self.initial_capital_usd))
            or self.initial_capital_usd
        )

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
            upnl = calc_unrealized_pnl(
                pos["side"], float(pos["entry_price"]), float(price), float(pos["quantity"])
            )
            locked_margin += float(pos["margin_usd"])
            unrealized_pnl += upnl

        total_equity = cash_usd + locked_margin + unrealized_pnl
        initial_cap = float(
            self.db.get_state("initial_capital_usd", str(self.initial_capital_usd))
            or self.initial_capital_usd
        )

        today_utc = datetime.now(timezone.utc).date().isoformat()
        day_start_date = self.db.get_state("day_start_date", today_utc)
        day_start_equity = float(
            self.db.get_state("day_start_equity_usd", str(total_equity)) or total_equity
        )

        if day_start_date != today_utc:
            self.db.set_state("day_start_date", today_utc)
            self.db.set_state("day_start_equity_usd", f"{total_equity:.6f}")
            day_start_equity = total_equity

        daily_pnl_pct = (
            ((total_equity - day_start_equity) / day_start_equity * 100.0)
            if day_start_equity > 0
            else 0.0
        )
        cb_date = self.db.get_state("circuit_breaker_date", "") or ""
        circuit_breaker_active = (cb_date == today_utc) or (daily_pnl_pct <= DAILY_LOSS_LIMIT_PCT)
        if daily_pnl_pct <= DAILY_LOSS_LIMIT_PCT and cb_date != today_utc:
            self.db.set_state("circuit_breaker_date", today_utc)
            circuit_breaker_active = True
            logger.warning(
                "Tages-Notbremse (Circuit Breaker) aktiviert! Tagesverlust: %.2f%%",
                daily_pnl_pct,
            )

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
        exit_fee = exit_notional * self.fee_rate
        exit_slippage = exit_notional * self.slippage_rate

        returned_cash = max(0.0, margin_usd + gross_pnl - exit_fee - exit_slippage)
        total_fees = entry_fee + exit_fee
        total_slippage = entry_slippage + exit_slippage
        net_pnl = returned_cash - margin_usd - entry_fee - entry_slippage
        rom_pct = (net_pnl / margin_usd * 100.0) if margin_usd > 0 else 0.0

        cash_row = conn.execute("SELECT value FROM bot_state WHERE key = 'cash_usd'").fetchone()
        current_cash = float(cash_row["value"]) if cash_row else self.initial_capital_usd
        new_cash = current_cash + returned_cash

        conn.execute(
            "UPDATE bot_state SET value = ?, updated_at = ? WHERE key = 'cash_usd'",
            (f"{new_cash:.6f}", now_iso),
        )
        if close_reason == "STOP_LOSS":
            conn.execute(
                """
                INSERT INTO bot_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (f"stop_loss_cooldown:{pos['asset']}", now_iso, now_iso),
            )
        conn.execute(
            """
            UPDATE positions
            SET status = 'CLOSED', current_price = ?, exit_price = ?,
                unrealized_pnl_usd = 0.0, closed_at = ?, close_reason = ?
            WHERE id = ?
            """,
            (
                round_price(exit_price) or exit_price,
                round_price(exit_price) or exit_price,
                now_iso,
                close_reason,
                pos["id"],
            ),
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
            "position_id": pos["id"],
            "asset": pos["asset"],
            "side": pos["side"],
            "close_reason": close_reason,
            "entry_price": entry_price,
            "exit_price": round_price(exit_price) or exit_price,
            "net_pnl_usd": round(net_pnl, 2),
            "return_on_margin_pct": round(rom_pct, 2),
            "fees_usd": round(total_fees, 2),
            "slippage_usd": round(total_slippage, 2),
        }

    def _validate_sl_tp_values(
        self,
        side: str,
        ref_price: float,
        liq_price: float,
        stop_loss: float,
        take_profit: float,
    ) -> tuple[bool, str]:
        if stop_loss <= 0 or take_profit <= 0:
            return False, "Pflicht-Stop-Loss und Take-Profit müssen größer als 0 sein."

        if side == "LONG":
            if not (stop_loss < ref_price < take_profit):
                return False, (
                    f"Ungültige LONG SL/TP-Preise: SL ({stop_loss}) < Kurs ({ref_price}) < TP ({take_profit}) verletzt."
                )
            if stop_loss <= liq_price:
                return False, (
                    f"LONG Stop-Loss ({stop_loss}) liegt auf/unter Liquidationspreis ({liq_price})."
                )
        else:
            if not (take_profit < ref_price < stop_loss):
                return False, (
                    f"Ungültige SHORT SL/TP-Preise: TP ({take_profit}) < Kurs ({ref_price}) < SL ({stop_loss}) verletzt."
                )
            if stop_loss >= liq_price:
                return False, (
                    f"SHORT Stop-Loss ({stop_loss}) liegt auf/über Liquidationspreis ({liq_price})."
                )
        return True, ""

    def _validate_open_order(
        self,
        decision: dict[str, Any],
        snapshots: dict[str, dict[str, Any]],
        summary: dict[str, Any],
        open_positions: list[dict[str, Any]],
        now_utc: datetime,
    ) -> tuple[bool, str, dict[str, Any]]:
        asset = str(decision.get("asset", "")).strip()
        action = str(decision.get("action", "")).upper().strip()
        spec = self.asset_map.get(asset)
        if spec is None:
            return (
                False,
                f"Unbekanntes Asset '{asset}' (nicht im {len(self.asset_map)}-Asset-Universum).",
                {},
            )

        if self.spot_long_only and action == "SELL_SHORT":
            return (
                False,
                f"Spot-Long-Only-Regelwerk: SHORT-Trades auf {asset} sind strikt blockiert.",
                {},
            )

        if summary["circuit_breaker_active"]:
            return False, (
                f"Tages-Notbremse aktiv (Tagesverlust {summary['daily_pnl_pct']:.2f}% <= -5,0%). "
                "Keine neuen Positionen bis 00:00 UTC."
            ), {}

        market_open, market_reason = is_market_open(asset, now_utc)
        if not market_open:
            return False, f"Markt geschlossen für {asset}: {market_reason}", {}

        if len(open_positions) >= MAX_OPEN_POSITIONS:
            return False, f"Maximale Anzahl offener Positionen ({MAX_OPEN_POSITIONS}) bereits erreicht.", {}

        if any(p["asset"] == asset for p in open_positions):
            return False, f"Position in {asset} ist bereits geöffnet (keine Doppelpositionen erlaubt).", {}

        if self.stop_loss_cooldown_minutes > 0:
            last_sl_dt = self._get_last_stop_loss_time(asset)
            if last_sl_dt is not None:
                elapsed_min = (now_utc - last_sl_dt).total_seconds() / 60.0
                if 0.0 <= elapsed_min < float(self.stop_loss_cooldown_minutes):
                    rem_min = int(math.ceil(float(self.stop_loss_cooldown_minutes) - elapsed_min))
                    return False, (
                        f"Stop-Loss-Cooldown aktiv für {asset}: Neue Position nach STOP_LOSS "
                        f"für {self.stop_loss_cooldown_minutes} Min. gesperrt (noch {rem_min} Min. verbleibend)."
                    ), {}

        snap = snapshots.get(asset)
        if not snap or not snap.get("price_usd") or float(snap["price_usd"]) <= 0:
            return False, f"Kein aktueller USD-Marktkurs für {asset} verfügbar.", {}

        # Earnings blackout guard
        if self.earnings_blackout_hours > 0 and snap.get("earnings_blackout"):
            return False, (
                f"Earnings-Schutz: Quartalszahlen für {asset} stehen innerhalb von "
                f"{self.earnings_blackout_hours}h bevor."
            ), {}

        side = "LONG" if action == "BUY_LONG" else "SHORT"
        if self.spot_long_only and side != "LONG":
            return (
                False,
                f"Spot-Long-Only-Regelwerk: Richtung {side} ist blockiert (nur LONG erlaubt).",
                {},
            )

        # Cluster / correlation risk guard (not applied when Spot limit == MAX_OPEN_POSITIONS across a 100%-crypto spot universe)
        same_class_same_side = sum(
            1 for p in open_positions if p["asset_class"] == spec.asset_class and p["side"] == side
        )
        if same_class_same_side >= self.max_same_class_positions:
            return False, (
                f"Klumpenrisiko-Schutz: Bereits {same_class_same_side} {side}-Positionen in "
                f"{spec.asset_class} offen (Limit: {self.max_same_class_positions})."
            ), {}

        if (not self.spot_long_only) and (
            spec.asset_class == "CRYPTO" or asset in CRYPTO_PROXY_STOCKS
        ):
            crypto_cluster_same_side = sum(
                1
                for p in open_positions
                if (p["asset_class"] == "CRYPTO" or p["asset"] in CRYPTO_PROXY_STOCKS)
                and p["side"] == side
            )
            if crypto_cluster_same_side >= self.max_same_class_positions + 1:
                return False, (
                    f"Krypto-Korrelations-Schutz: Bereits {crypto_cluster_same_side} "
                    f"korrelierte {side}-Positionen im Krypto-Cluster offen."
                ), {}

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
        max_margin = total_equity * self.max_position_equity_pct
        max_margin_pct_label = int(round(self.max_position_equity_pct * 100.0))
        if margin_usd <= 0:
            return False, f"Ungültige Margin ({margin_usd:.2f} USD <= 0).", {}
        if margin_usd > max_margin + 0.01:
            return False, (
                f"Positionsgröße {margin_usd:.2f} USD überschreitet {max_margin_pct_label}%-Limit "
                f"(max. {max_margin:.2f} USD bei {total_equity:.2f} USD Kapital)."
            ), {}

        if self.spot_long_only:
            if abs(leverage - 1.0) > 1e-6:
                return False, (
                    f"Spot-Long-Only-Regelwerk: Hebel {leverage:.2f}x nicht erlaubt (strikt 1.0x Spot)."
                ), {}
            leverage = 1.0
        elif leverage < 1.0 or leverage > spec.max_leverage + 1e-6:
            return False, (
                f"Hebel {leverage:.2f}x verletzt Limit für {spec.asset_class} "
                f"(erlaubt: 1.0x bis {spec.max_leverage:.1f}x)."
            ), {}

        notional_usd = margin_usd * leverage
        entry_fee = notional_usd * self.fee_rate
        entry_slippage = notional_usd * self.slippage_rate
        total_cash_needed = margin_usd + entry_fee + entry_slippage
        cash_available = float(summary["cash_usd"])
        if total_cash_needed > cash_available + 1e-4:
            return False, (
                f"Nicht genügend freies Kapital: benötigt {total_cash_needed:.2f} USD "
                f"(inkl. Gebühren/Slippage), verfügbar {cash_available:.2f} USD."
            ), {}

        liq_price = 0.0 if self.spot_long_only else calc_liquidation_price(side, entry_price, leverage)
        ok_sl, sl_err = self._validate_sl_tp_values(side, entry_price, liq_price, stop_loss, take_profit)
        if not ok_sl:
            return False, sl_err, {}

        rt_rate = self.roundtrip_cost_rate()
        min_tp_rate = MIN_TP_ROUNDTRIP_MULTIPLIER * rt_rate
        tp_dist_rate = abs(take_profit - entry_price) / entry_price if entry_price > 0 else 0.0
        if rt_rate > 0 and tp_dist_rate < min_tp_rate - 1e-9:
            return False, (
                f"Gebühren-Mindest-TP verletzt für {asset}: Geplante Brutto-TP-Distanz "
                f"({tp_dist_rate * 100:.2f}%) liegt unter 4x Roundtrip-Kosten ({min_tp_rate * 100:.2f}%)."
            ), {}

        atr_1h = ((snap.get("timeframes") or {}).get("1h") or {}).get("atr_14")
        atr_val = float(atr_1h) if atr_1h else None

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
            "atr_at_entry": atr_val,
        }

    async def process_ai_decisions(
        self,
        decisions: list[dict[str, Any]],
        snapshots: dict[str, dict[str, Any]],
        cycle_id: int,
        now_utc: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Execute CLOSE -> UPDATE_SL_TP -> HOLD -> BUY_LONG/SELL_SHORT atomically under lock."""
        async with self._lock:
            ref_now = now_utc or datetime.now(timezone.utc)
            now_iso = ref_now.replace(microsecond=0).isoformat()
            executed: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []

            priority = {"CLOSE": 0, "UPDATE_SL_TP": 1, "HOLD": 2, "BUY_LONG": 3, "SELL_SHORT": 3}
            ordered = sorted(
                decisions,
                key=lambda d: priority.get(str(d.get("action", "")).upper(), 4),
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
                    logger.info("AI CLOSE %s @ %.4f -> Net PnL: %+.2f USD", asset, exit_px, res["net_pnl_usd"])
                    continue

                if action == "UPDATE_SL_TP":
                    open_positions = self.db.get_open_positions()
                    target = next((p for p in open_positions if p["asset"] == asset), None)
                    if target is None:
                        rejected.append(
                            {
                                "action": "UPDATE_SL_TP",
                                "asset": asset,
                                "reason": f"Keine offene Position für {asset} zum Anpassen gefunden.",
                            }
                        )
                        continue
                    market_open, market_reason = is_market_open(asset, ref_now)
                    if not market_open:
                        rejected.append(
                            {
                                "action": "UPDATE_SL_TP",
                                "asset": asset,
                                "reason": f"SL/TP-Update blockiert: {market_reason}",
                            }
                        )
                        continue
                    try:
                        new_sl = float(dec.get("stop_loss", 0.0))
                        new_tp = float(dec.get("take_profit", 0.0))
                    except (TypeError, ValueError):
                        rejected.append(
                            {"action": "UPDATE_SL_TP", "asset": asset, "reason": "Ungültige SL/TP-Werte."}
                        )
                        continue

                    cur_px = spot_map.get(asset) or float(target["current_price"])
                    liq_px = float(target["liquidation_price"])
                    ok_sl, sl_err = self._validate_sl_tp_values(
                        target["side"], cur_px, liq_px, new_sl, new_tp
                    )
                    if not ok_sl:
                        rejected.append({"action": "UPDATE_SL_TP", "asset": asset, "reason": sl_err})
                        continue

                    init_sl = float(target.get("initial_stop_loss") or target["stop_loss"])
                    if target["side"] == "LONG" and new_sl < init_sl - 1e-6:
                        rejected.append(
                            {
                                "action": "UPDATE_SL_TP",
                                "asset": asset,
                                "reason": f"Anti-Widening: Neuer LONG SL ({new_sl}) darf nicht unter Initial-SL ({init_sl}) liegen.",
                            }
                        )
                        continue
                    if target["side"] == "SHORT" and new_sl > init_sl + 1e-6:
                        rejected.append(
                            {
                                "action": "UPDATE_SL_TP",
                                "asset": asset,
                                "reason": f"Anti-Widening: Neuer SHORT SL ({new_sl}) darf nicht über Initial-SL ({init_sl}) liegen.",
                            }
                        )
                        continue

                    entry_px = float(target["entry_price"])
                    cur_sl = float(target["stop_loss"])
                    cost_be = self.calc_cost_break_even_price(target["side"], entry_px)
                    if abs(new_sl - cur_sl) > 1e-6:
                        if target["side"] == "LONG" and (init_sl + 1e-6) < new_sl < (cost_be - 1e-6):
                            rejected.append(
                                {
                                    "action": "UPDATE_SL_TP",
                                    "asset": asset,
                                    "reason": (
                                        f"Kosten-Break-Even-Schutz: Neuer LONG SL ({new_sl}) darf nicht zwischen "
                                        f"Initial-SL ({init_sl}) und Netto-Break-Even ({cost_be}) liegen."
                                    ),
                                }
                            )
                            continue
                        if target["side"] == "SHORT" and (cost_be + 1e-6) < new_sl < (init_sl - 1e-6):
                            rejected.append(
                                {
                                    "action": "UPDATE_SL_TP",
                                    "asset": asset,
                                    "reason": (
                                        f"Kosten-Break-Even-Schutz: Neuer SHORT SL ({new_sl}) darf nicht zwischen "
                                        f"Initial-SL ({init_sl}) und Netto-Break-Even ({cost_be}) liegen."
                                    ),
                                }
                            )
                            continue

                    new_sl_r = round_price(new_sl) or new_sl
                    new_tp_r = round_price(new_tp) or new_tp
                    reason_txt = str(dec.get("reasoning", "AI SL/TP Update"))[:250]
                    self.db.execute(
                        """
                        UPDATE positions
                        SET stop_loss = ?, take_profit = ?,
                            sl_tp_updates_count = sl_tp_updates_count + 1,
                            last_sl_update_reason = ?
                        WHERE id = ?
                        """,
                        (new_sl_r, new_tp_r, reason_txt, target["id"]),
                    )
                    executed.append(
                        {
                            "action": "UPDATE_SL_TP",
                            "asset": asset,
                            "side": target["side"],
                            "stop_loss": new_sl_r,
                            "take_profit": new_tp_r,
                            "reasoning": reason_txt,
                        }
                    )
                    logger.info("AI UPDATE_SL_TP %s -> SL=%s | TP=%s", asset, new_sl_r, new_tp_r)
                    continue

                if action in ("BUY_LONG", "SELL_SHORT"):
                    summary = self.get_portfolio_summary(spot_map)
                    open_positions = self.db.get_open_positions()
                    ok, reason, order = self._validate_open_order(
                        dec, snapshots, summary, open_positions, ref_now
                    )
                    if not ok:
                        rejected.append({"action": action, "asset": asset, "reason": reason})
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
                                confidence, ai_reasoning, opened_at, cycle_id,
                                initial_stop_loss, trailing_active, peak_favorable_price, atr_at_entry
                            ) VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, 0, ?, ?)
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
                                order["stop_loss"],
                                order["entry_price"],
                                order["atr_at_entry"],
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
                            "reasoning": order["reasoning"],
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
        """Check open positions every 60-120s for SL/TP/Liquidation triggers and Break-Even / ATR Trailing-Stop."""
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

                    entry_px = float(pos["entry_price"])
                    upnl = calc_unrealized_pnl(pos["side"], entry_px, float(spot), float(pos["quantity"]))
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
                    is_trailing = int(pos.get("trailing_active") or 0) == 1
                    trigger_reason: str | None = None

                    if pos["side"] == "LONG":
                        if spot <= liq:
                            trigger_reason = "LIQUIDATION"
                        elif spot <= sl:
                            trigger_reason = "TRAILING_STOP" if is_trailing else "STOP_LOSS"
                        elif spot >= tp:
                            trigger_reason = "TAKE_PROFIT"
                    else:
                        if spot >= liq:
                            trigger_reason = "LIQUIDATION"
                        elif spot >= sl:
                            trigger_reason = "TRAILING_STOP" if is_trailing else "STOP_LOSS"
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
                        continue

                    # Update favorable peak & evaluate Break-Even / ATR Trailing-Stop
                    prev_peak = float(pos.get("peak_favorable_price") or entry_px)
                    new_peak = max(prev_peak, spot) if pos["side"] == "LONG" else min(prev_peak, spot)
                    if new_peak != prev_peak:
                        conn.execute(
                            "UPDATE positions SET peak_favorable_price = ? WHERE id = ?",
                            (round_price(new_peak) or new_peak, pos["id"]),
                        )

                    if not self.trailing_stop_enabled:
                        continue

                    init_sl = float(pos.get("initial_stop_loss") or sl)
                    atr = float(pos.get("atr_at_entry") or 0.0)
                    if atr <= 0:
                        atr = max(abs(entry_px - init_sl) / 1.5, entry_px * 0.012)

                    new_sl: float | None = None
                    reason_tag: str | None = None
                    be_offset = max(0.003, 2.0 * (self.fee_rate + self.slippage_rate) + 0.001)

                    if pos["side"] == "LONG":
                        gain = new_peak - entry_px
                        if gain >= 1.5 * atr:
                            be_sl = round_price(entry_px * (1.0 + be_offset)) or (entry_px * (1.0 + be_offset))
                            if be_sl > sl and be_sl < spot * 0.998:
                                new_sl = be_sl
                                reason_tag = "AUTO_BREAK_EVEN"
                        if gain >= 2.2 * atr:
                            trail_sl = round_price(new_peak - 1.5 * atr) or (new_peak - 1.5 * atr)
                            cand = max(new_sl or sl, trail_sl)
                            if cand > sl and cand < spot * 0.998:
                                new_sl = cand
                                reason_tag = "AUTO_TRAILING_STOP"
                    else:
                        gain = entry_px - new_peak
                        if gain >= 1.5 * atr:
                            be_sl = round_price(entry_px * (1.0 - be_offset)) or (entry_px * (1.0 - be_offset))
                            if be_sl < sl and be_sl > spot * 1.002:
                                new_sl = be_sl
                                reason_tag = "AUTO_BREAK_EVEN"
                        if gain >= 2.2 * atr:
                            trail_sl = round_price(new_peak + 1.5 * atr) or (new_peak + 1.5 * atr)
                            cand = min(new_sl or sl, trail_sl)
                            if cand < sl and cand > spot * 1.002:
                                new_sl = cand
                                reason_tag = "AUTO_TRAILING_STOP"

                    if new_sl is not None and reason_tag:
                        conn.execute(
                            """
                            UPDATE positions
                            SET stop_loss = ?, trailing_active = 1,
                                sl_tp_updates_count = sl_tp_updates_count + 1,
                                last_sl_update_reason = ?
                            WHERE id = ?
                            """,
                            (new_sl, reason_tag, pos["id"]),
                        )
                        logger.info(
                            "%s %s (%s): Stop-Loss nachgezogen auf %.4f (Peak=%.4f, Spot=%.4f)",
                            reason_tag,
                            sym,
                            pos["side"],
                            new_sl,
                            new_peak,
                            spot,
                        )

            self.get_portfolio_summary(spot_prices)
            return closed_events

    async def manual_close_position(self, position_id: int, exit_price: float | None = None) -> dict[str, Any]:
        """Close an open position manually from the dashboard UI."""
        async with self._lock:
            pos = self.db.get_position_by_id(position_id)
            if pos is None or pos["status"] != "OPEN":
                raise ValueError(f"Offene Position #{position_id} nicht gefunden.")
            px = float(exit_price) if (exit_price and exit_price > 0) else float(pos["current_price"])
            now_iso = utc_now_iso()
            with self.db.transaction() as conn:
                res = self._close_position_in_tx(
                    conn,
                    pos,
                    px,
                    "MANUAL_CLOSE",
                    "Manuell über das Dashboard geschlossen.",
                    now_iso,
                )
            logger.info("Manuelles CLOSE #%d (%s) @ %.4f -> %+.2f USD", position_id, pos["asset"], px, res["net_pnl_usd"])
            return res

    async def manual_update_sl_tp(
        self,
        position_id: int,
        stop_loss: float,
        take_profit: float,
        current_price: float | None = None,
    ) -> dict[str, Any]:
        """Update SL/TP of an open position manually from the dashboard UI."""
        async with self._lock:
            pos = self.db.get_position_by_id(position_id)
            if pos is None or pos["status"] != "OPEN":
                raise ValueError(f"Offene Position #{position_id} nicht gefunden.")
            ref_px = float(current_price) if (current_price and current_price > 0) else float(pos["current_price"])
            liq_px = float(pos["liquidation_price"])
            ok, err = self._validate_sl_tp_values(pos["side"], ref_px, liq_px, stop_loss, take_profit)
            if not ok:
                raise ValueError(err)

            sl_r = round_price(stop_loss) or stop_loss
            tp_r = round_price(take_profit) or take_profit
            self.db.execute(
                """
                UPDATE positions
                SET stop_loss = ?, take_profit = ?,
                    sl_tp_updates_count = sl_tp_updates_count + 1,
                    last_sl_update_reason = 'MANUAL_UI'
                WHERE id = ?
                """,
                (sl_r, tp_r, position_id),
            )
            logger.info("Manuelles SL/TP Update #%d (%s): SL=%s, TP=%s", position_id, pos["asset"], sl_r, tp_r)
            return {"position_id": position_id, "asset": pos["asset"], "stop_loss": sl_r, "take_profit": tp_r}

    async def record_portfolio_snapshot(self, spot_prices: dict[str, float]) -> dict[str, Any]:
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

    async def reset_simulation(self, initial_capital_usd: float | None = None) -> dict[str, Any]:
        """Reset all simulation tables, cooldowns, and bot_state cleanly to starting capital."""
        async with self._lock:
            cap = max(
                100.0,
                float(initial_capital_usd if initial_capital_usd is not None else self.initial_capital_usd),
            )
            self.initial_capital_usd = cap
            now_iso = utc_now_iso()
            today_utc = datetime.now(timezone.utc).date().isoformat()

            with self.db.transaction() as conn:
                for table in (
                    "positions",
                    "trades",
                    "ai_cycles",
                    "daily_reviews",
                    "portfolio_snapshots",
                    "x_api_calls",
                    "seen_news",
                ):
                    conn.execute(f"DELETE FROM {table}")
                try:
                    conn.execute(
                        "DELETE FROM sqlite_sequence WHERE name IN "
                        "('positions', 'trades', 'ai_cycles', 'daily_reviews', 'portfolio_snapshots', 'x_api_calls')"
                    )
                except Exception:
                    pass
                conn.execute("DELETE FROM bot_state WHERE key LIKE 'stop_loss_cooldown:%'")
                reset_state = {
                    "cash_usd": f"{cap:.6f}",
                    "initial_capital_usd": f"{cap:.6f}",
                    "simulation_started_at": now_iso,
                    "is_paused": "false",
                    "circuit_breaker_date": "",
                    "day_start_date": today_utc,
                    "day_start_equity_usd": f"{cap:.6f}",
                    "spy_start_price": "",
                    "btc_start_price": "",
                }
                for k, v in reset_state.items():
                    conn.execute(
                        """
                        INSERT INTO bot_state (key, value, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, v, now_iso),
                    )
            return self.get_portfolio_summary()

