from __future__ import annotations

import asyncio
import json
import logging
from enum import Enum
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.settings import Settings

logger = logging.getLogger(__name__)


class OrderAction(str, Enum):
    BUY_LONG = "BUY_LONG"
    SELL_SHORT = "SELL_SHORT"
    CLOSE = "CLOSE"
    UPDATE_SL_TP = "UPDATE_SL_TP"
    HOLD = "HOLD"


class AIOrderDecision(BaseModel):
    action: OrderAction
    asset: str = Field(description="Exaktes Asset-Symbol aus der Shortlist, z. B. BTC/USDT oder NVDA")
    margin_usd: float = Field(ge=0.0, description="Einsatz/Margin in USD (max 20% Gesamtkapital, 0 bei CLOSE/HOLD/UPDATE_SL_TP)")
    leverage: float = Field(ge=0.0, description="Hebel: 1.0 bis 3.0 für Krypto, 1.0 bis 5.0 für Aktien/Rohstoffe/Indizes (0 oder 1 bei CLOSE/HOLD/UPDATE_SL_TP)")
    stop_loss: float = Field(ge=0.0, description="Pflicht-Stop-Loss-Kurs in USD (auch bei UPDATE_SL_TP; 0 bei HOLD/CLOSE)")
    take_profit: float = Field(ge=0.0, description="Pflicht-Take-Profit-Kurs in USD (auch bei UPDATE_SL_TP; 0 bei HOLD/CLOSE)")
    confidence: int = Field(ge=0, le=100, description="Überzeugungsgrad von 0 bis 100")
    reasoning: str = Field(description="Präzise Begründung auf Deutsch, maximal 3 Sätze.")


class DailyReviewOutput(BaseModel):
    summary: str = Field(description="Kompakte Tageszusammenfassung auf Deutsch (max. 4 Sätze).")
    mistakes: list[str] = Field(description="Identifizierte Fehler oder Schwachstellen des Tages auf Deutsch.")
    lessons_learned: list[str] = Field(
        min_length=3,
        max_length=5,
        description="3 bis 5 konkrete, umsetzbare Regeln ('Lessons Learned') für den Folgetag auf Deutsch.",
    )
    rating_score: int = Field(ge=1, le=10, description="Qualitätsbewertung des heutigen Tradings (1-10).")


def resolve_gemini_token_rates(model_id: str, input_tokens: int = 0) -> tuple[float, float, float]:
    """Return (input_rate, output_rate, cached_input_rate) in USD per 1M tokens for the given Gemini model."""
    m = (model_id or "").strip().lower()

    if "flash-lite" in m or "lite" in m:
        if "2.0" in m or "2.5" in m:
            return 0.10, 0.40, 0.01
        if "3.1" in m:
            return 0.25, 1.50, 0.025
        return 0.30, 2.50, 0.03

    if "hydrogen" in m:
        return 1.50, 7.50, 0.075
    if "neon" in m:
        return 3.00, 15.00, 0.15
    if "argon" in m or "carbon" in m:
        return 4.00, 20.00, 0.20

    if "flash" in m:
        if "2.0" in m:
            return 0.10, 0.40, 0.025
        if "2.5" in m:
            return 0.30, 2.50, 0.03
        if "3.5" in m:
            return 1.50, 9.00, 0.15
        return 0.75, 3.75, 0.075

    if input_tokens > 200_000:
        return 4.00, 18.00, 0.40
    return 2.00, 12.00, 0.20


def calculate_gemini_cost(
    input_tokens: int,
    output_tokens: int,
    thinking_tokens: int,
    total_tokens: int,
    eurusd_rate: float,
    model_id: str = "",
    cached_tokens: int = 0,
) -> tuple[float, float]:
    in_rate, out_rate, cache_rate = resolve_gemini_token_rates(model_id, input_tokens)
    safe_in = max(0, int(input_tokens or 0))
    safe_cached = max(0, min(int(cached_tokens or 0), safe_in))
    uncached_input = safe_in - safe_cached
    billed_output = max(
        max(0, int(output_tokens or 0)) + max(0, int(thinking_tokens or 0)),
        max(0, int(total_tokens or 0) - safe_in),
    )

    cost_usd = (
        uncached_input * in_rate
        + safe_cached * cache_rate
        + billed_output * out_rate
    ) / 1_000_000.0
    fx = eurusd_rate if eurusd_rate and 0.5 < eurusd_rate < 2.5 else 1.08
    cost_eur = cost_usd / fx
    return round(cost_usd, 6), round(cost_eur, 6)


def extract_usage_metrics(
    response: Any,
    eurusd_rate: float,
    model_id: str = "",
) -> dict[str, Any]:
    usage = getattr(response, "usage_metadata", None)
    input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
    output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
    thinking_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0) if usage else 0
    cached_tokens = int(getattr(usage, "cached_content_token_count", 0) or 0) if usage else 0
    total_tokens = int(getattr(usage, "total_token_count", 0) or 0) if usage else 0
    cost_usd, cost_eur = calculate_gemini_cost(
        input_tokens,
        output_tokens,
        thinking_tokens,
        total_tokens,
        eurusd_rate,
        model_id=model_id,
        cached_tokens=cached_tokens,
    )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "cached_tokens": cached_tokens,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "cost_eur": cost_eur,
    }


def _parse_json_response(response: Any) -> Any:
    parsed = getattr(response, "parsed", None)
    if parsed is not None:
        if isinstance(parsed, list):
            return [p.model_dump(mode="json") if isinstance(p, BaseModel) else p for p in parsed]
        if isinstance(parsed, BaseModel):
            return parsed.model_dump(mode="json")
        return parsed

    raw_text = (getattr(response, "text", None) or "").strip()
    if raw_text.startswith("```"):
        lines = raw_text.splitlines()
        if len(lines) >= 3:
            raw_text = "\n".join(lines[1:-1]).strip()
    return json.loads(raw_text)


class AITrader:
    """Stage 2 (Chef-Trader) & Stage 3 (Daily Review) powered by google-genai SDK + Thinking."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client:
        if self._client is None:
            if not self.settings.gemini_api_key:
                raise RuntimeError("GEMINI_API_KEY ist nicht gesetzt.")
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    def _model_candidates(self) -> list[str]:
        candidates = [self.settings.gemini_model, "gemini-3.8-flash", "gemini-2.5-flash"]
        seen: list[str] = []
        for m in candidates:
            m_clean = (m or "").strip()
            if m_clean and m_clean not in seen:
                seen.append(m_clean)
        return seen

    def _build_thinking_config(self, model_id: str) -> types.ThinkingConfig | None:
        lower = model_id.lower()
        if "2.5" in lower:
            budget_map = {"LOW": 1024, "MEDIUM": 2048, "HIGH": 4096}
            return types.ThinkingConfig(
                thinking_budget=budget_map.get(self.settings.thinking_level, 4096)
            )
        if any(tag in lower for tag in ("3.", "3-", "4.", "4-", "pro-latest")):
            return types.ThinkingConfig(thinking_level=self.settings.thinking_level)
        return None

    def _generate_structured_sync(
        self,
        system_instruction: str,
        user_payload_json: str,
        response_schema: Any,
    ) -> tuple[Any, str, Any]:
        client = self._get_client()
        last_err: Exception | None = None

        for model_id in self._model_candidates():
            thinking_cfg = self._build_thinking_config(model_id)
            configs_to_try: list[types.GenerateContentConfig] = [
                types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=response_schema,
                    thinking_config=thinking_cfg,
                )
            ]
            if thinking_cfg is not None:
                configs_to_try.append(
                    types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=response_schema,
                    )
                )

            for cfg in configs_to_try:
                try:
                    resp = client.models.generate_content(
                        model=model_id,
                        contents=user_payload_json,
                        config=cfg,
                    )
                    parsed = _parse_json_response(resp)
                    return parsed, model_id, resp
                except Exception as exc:
                    last_err = exc
                    logger.warning("Gemini Call (%s) fehlgeschlagen: %s", model_id, exc)
                    err_text = str(exc)
                    if "404" in err_text or "NOT_FOUND" in err_text:
                        break

        raise RuntimeError(f"Alle Gemini-Modelle fehlgeschlagen: {last_err}")

    def _build_chef_trader_system_prompt(self, recent_lessons: list[dict[str, Any]]) -> str:
        lessons_block = "Keine bisherigen Tages-Reviews vorhanden."
        if recent_lessons:
            lines: list[str] = []
            for rev in recent_lessons:
                date_str = rev.get("review_date", "")
                for lesson in rev.get("lessons_learned", []):
                    lines.append(f"- [{date_str}] {lesson}")
            if lines:
                lessons_block = "\n".join(lines)

        if self.settings.spot_long_only:
            max_pct = int(round(self.settings.max_position_equity_pct * 100.0))
            fee_pct = self.settings.fee_rate * 100.0
            slip_pct = self.settings.slippage_rate * 100.0
            rt_pct = 2.0 * (fee_pct + slip_pct)
            return (
                "Du bist ein extrem disziplinierter Spot-Krypto-Portfoliomanager für ein 1:1 Coinbase Advanced "
                f"Spot Paper-Trading-System ({self.settings.initial_capital_usd:,.0f} USD Startkapital, strikt 1,0x Long-Only).\n\n"
                "HARTE SPOT-RISIKOREGELN (werden zusätzlich strikt im Python-Code geprüft):\n"
                f"1. Max. Positionsgröße: maximal {max_pct}% des aktuellen Gesamtkapitals (total_equity_usd) pro Position.\n"
                "2. Max. 5 offene Positionen gleichzeitig. Keine Doppelposition im selben Asset.\n"
                "3. STRIKT 1,0x SPOT LONG-ONLY: Hebel MUSS exakt 1.0 betragen. SELL_SHORT ist strikt verboten und wird hart abgelehnt!\n"
                "4. Universum: nur die 10 liquiden Coinbase-Spot-Coins (BTC, ETH, SOL, XRP, ADA, LINK, AVAX, NEAR, SUI, DOT).\n"
                "5. Pflicht-Stop-Loss & Take-Profit bei jeder BUY_LONG-Order: stop_loss < aktueller Kurs < take_profit.\n"
                f"6. Realistische Coinbase-Gebühren: {fee_pct:.2f}% Gebühr + {slip_pct:.2f}% Slippage je Ausführung ({rt_pct:.2f}% Roundtrip). "
                "Eröffne Setups mit klarem CRV >= 1.8 nach Kosten (nutze ATR(14), MACD-Histogramm, Bollinger-Squeeze, RSI und 24h/7d Range).\n"
                "7. Positions-Management offener Trades: CLOSE bei Setup-Invalidierung, UPDATE_SL_TP zum Nachziehen auf Break-Even/Gewinn (kein Anti-Widening), HOLD sonst.\n"
                "8. Aktives Spot-Trading auch bei RISK_OFF / Extreme Fear (Crypto Fear & Greed <= 20): Blockiere Käufe NICHT pauschal wegen Makro-Angst! "
                "Im ungehebelten 1,0x-Spot-Handel (0 Liquidationsrisiko, max. 12% Einsatz je Coin, enger ATR-Stop-Loss) bieten gerade Extreme-Fear-Phasen starke antizyklische Rebound-, Mean-Reversion- (überverkaufter RSI mit Stabilisierung/Volumen) und Bollinger-/MACD-Ausbruchs-Chancen. Kaufe nicht blind in einen freien Fall ohne Bodenbildung, aber nutze technisch bestätigte Long-Setups entschlossen.\n"
                "9. Umgang mit [X-SOCIAL | @username]-Signalen: Einträge mit '[X-SOCIAL | @username]' sind unbestätigte Echtzeit-Social-Signale. "
                "Sie dürfen NIEMALS allein ohne technische Bestätigung (Volumen-Ratio, RSI/MACD/ATR oder Makro-Kontext) einen Kauf auslösen, "
                "dienen aber als starker Katalysator oder Frühwarnsignal zum Absichern offener Spot-Positionen (UPDATE_SL_TP / CLOSE).\n"
                "10. Alle 'reasoning'-Felder MÜSSEN auf Deutsch verfasst sein (maximal 3 prägnante Sätze).\n\n"
                "LESSONS LEARNED AUS DEN LETZTEN TAGES-REVIEWS (strikt beachten!):\n"
                f"{lessons_block}"
            )

        return (
            "Du bist ein disziplinierter, quantitativer Chef-Trader für ein vollautomatisches "
            "Multi-Asset Paper-Trading-System (10.000 USD Startkapital, 30-Tage-Simulation).\n\n"
            "HARTE RISIKOREGELN (werden zusätzlich strikt im Python-Code geprüft):\n"
            "1. Max. Positionsgröße: maximal 20% des aktuellen Gesamtkapitals (total_equity_usd) als Margin pro Trade.\n"
            "2. Max. 5 offene Positionen gleichzeitig. Keine Doppelposition im selben Asset.\n"
            f"3. Klumpenrisiko-Schutz: maximal {self.settings.max_same_class_positions} gleichgerichtete Positionen pro Asset-Klasse "
            "(Krypto-Proxy-Aktien MSTR/COIN zählen zum Krypto-Cluster).\n"
            "4. Hebel-Limits: Krypto max. 3.0x, Aktien/Edelmetalle/Rohstoffe/Indizes max. 5.0x.\n"
            "5. Pflicht-Stop-Loss & Take-Profit bei jeder BUY_LONG / SELL_SHORT Order:\n"
            "   - BUY_LONG: stop_loss < aktueller Kurs < take_profit (und SL sicher über Liquidationspreis).\n"
            "   - SELL_SHORT: take_profit < aktueller Kurs < stop_loss (und SL sicher unter Liquidationspreis).\n"
            "   - Nutze ATR(14), MACD-Histogramm, Bollinger-Squeeze und 24h/7d High/Low für CRV >= 1.8.\n"
            "6. Gebühren (0,10%) + Slippage (0,02%) fallen je bei Eröffnung UND Schließung auf das Notional an. "
            "Vermeide Overtrading!\n"
            "7. Positions-Management offener Trades:\n"
            "   - CLOSE: wenn sich das Setup invalidiert hat.\n"
            "   - UPDATE_SL_TP: um Gewinne aktiv abzusichern (Stop-Loss enger ziehen / auf Break-Even setzen, niemals Stop-Loss über Initial-SL hinaus ausweiten!).\n"
            "   - HOLD: wenn kein Handlungsbedarf besteht.\n"
            "8. Beachte das globale Makro-Regime (VIX, DXY, Crypto Fear & Greed): Bei RISK_OFF keine aggressiven Hebel-Longs; bei Earnings-Blackout keine neuen Aktien-Positionen.\n"
            "9. Umgang mit [X-SOCIAL | @username]-Signalen: Einträge mit '[X-SOCIAL | @username]' sind unbestätigte Echtzeit-Social-Signale. "
            "Sie dürfen NIEMALS allein ohne technische Bestätigung (Volumen-Ratio, RSI/MACD/ATR oder Makro-Kontext) einen neuen Trade auslösen, "
            "dienen aber als starker Katalysator für technisch bestätigte Einstiege oder als Frühwarnsignal zum engeren Absichern offener Positionen (UPDATE_SL_TP / CLOSE).\n"
            "10. Alle 'reasoning'-Felder MÜSSEN auf Deutsch verfasst sein (maximal 3 prägnante Sätze).\n\n"
            "LESSONS LEARNED AUS DEN LETZTEN TAGES-REVIEWS (strikt beachten!):\n"
            f"{lessons_block}"
        )

    async def run_trading_cycle(
        self,
        portfolio_summary: dict[str, Any],
        open_positions: list[dict[str, Any]],
        shortlist: list[dict[str, Any]],
        recent_lessons: list[dict[str, Any]],
        eurusd_rate: float,
        macro_regime: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        compact_positions = [
            {
                "asset": p["asset"],
                "asset_class": p["asset_class"],
                "side": p["side"],
                "entry_price": p["entry_price"],
                "current_price": p["current_price"],
                "margin_usd": p["margin_usd"],
                "leverage": p["leverage"],
                "stop_loss": p["stop_loss"],
                "initial_stop_loss": p.get("initial_stop_loss"),
                "take_profit": p["take_profit"],
                "trailing_active": bool(p.get("trailing_active")),
                "unrealized_pnl_usd": p["unrealized_pnl_usd"],
                "opened_at": p["opened_at"],
            }
            for p in open_positions
        ]

        user_payload = {
            "depot_status": {
                "trading_profile": self.settings.trading_profile,
                "spot_long_only": self.settings.spot_long_only,
                "total_equity_usd": portfolio_summary["total_equity_usd"],
                "cash_usd": portfolio_summary["cash_usd"],
                "max_margin_per_trade_usd": round(
                    portfolio_summary["total_equity_usd"] * self.settings.max_position_equity_pct,
                    2,
                ),
                "open_positions_count": portfolio_summary["open_positions_count"],
                "max_open_positions": 5,
                "max_same_class_positions": self.settings.max_same_class_positions,
                "daily_pnl_pct": portfolio_summary["daily_pnl_pct"],
                "circuit_breaker_active": portfolio_summary["circuit_breaker_active"],
            },
            "makro_regime": macro_regime or {},
            "offene_positionen": compact_positions,
            "shortlist_assets": shortlist,
        }

        system_prompt = self._build_chef_trader_system_prompt(recent_lessons)
        payload_str = json.dumps(user_payload, ensure_ascii=False)

        parsed, model_used, resp = await asyncio.to_thread(
            self._generate_structured_sync,
            system_prompt,
            payload_str,
            list[AIOrderDecision],
        )
        decisions = parsed if isinstance(parsed, list) else []
        usage = extract_usage_metrics(resp, eurusd_rate, model_id=model_used)
        return {
            "decisions": decisions,
            "model_used": model_used,
            "usage": usage,
        }

    async def run_daily_review(
        self,
        review_date: str,
        portfolio_summary: dict[str, Any],
        trades_today: list[dict[str, Any]],
        open_positions: list[dict[str, Any]],
        cycles_today: list[dict[str, Any]],
        eurusd_rate: float,
        x_signals_today: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        system_prompt = (
            "Du bist ein strenger Risiko- und Performance-Coach für ein KI-Trading-System. "
            "Analysiere die heutigen abgeschlossenen Trades, abgelehnten Orders und offenen Positionen. "
            "Identifiziere konkrete Fehler (z. B. Overtrading, zu enger Stop-Loss gegen ATR, zu hoher Hebel, "
            "Klumpenrisiko, schlechtes Timing). Werte dabei gezielt aus, ob unbestätigte Echtzeit-Social-Signale "
            "([X-SOCIAL | @username]) heute die Trefferquote bzw. Risiko-Absicherung verbessert oder zu Fehlsignalen "
            "(Hype-Chasing ohne technische Bestätigung) geführt haben, und formuliere 3 bis 5 messbare 'Lessons Learned' "
            "auf Deutsch, die ab morgen im Chef-Trader-Prompt beachtet werden."
        )

        compact_trades = [
            {
                "asset": t["asset"],
                "asset_class": t["asset_class"],
                "side": t["side"],
                "entry_price": t["entry_price"],
                "exit_price": t["exit_price"],
                "leverage": t["leverage"],
                "net_pnl_usd": t["net_pnl_usd"],
                "return_on_margin_pct": t["return_on_margin_pct"],
                "fees_plus_slippage_usd": round(float(t["fees_usd"]) + float(t["slippage_usd"]), 2),
                "close_reason": t["close_reason"],
                "entry_reasoning": t["entry_reasoning"],
            }
            for t in trades_today
        ]

        rejected_today: list[Any] = []
        for c in cycles_today:
            try:
                rej = json.loads(c.get("rejected_orders_json") or "[]")
                rejected_today.extend(rej)
            except Exception:
                pass

        user_payload = {
            "review_date": review_date,
            "portfolio_summary": portfolio_summary,
            "abgeschlossene_trades_heute": compact_trades,
            "offene_positionen_ende_tag": len(open_positions),
            "abgelehnte_orders_heute": rejected_today[:20],
            "x_social_signale_heute": (x_signals_today or [])[:25],
            "ki_zyklen_heute": len(cycles_today),
        }

        parsed, model_used, resp = await asyncio.to_thread(
            self._generate_structured_sync,
            system_prompt,
            json.dumps(user_payload, ensure_ascii=False),
            DailyReviewOutput,
        )
        usage = extract_usage_metrics(resp, eurusd_rate, model_id=model_used)
        return {
            "review": parsed,
            "model_used": model_used,
            "usage": usage,
        }
