from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from app.settings import Settings

logger = logging.getLogger(__name__)


class HomeAssistantBridge:
    """Publishes native HA sensor entities & mobile push notifications via Supervisor Core API."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _get_api_config(self) -> tuple[str, str]:
        token = (
            os.environ.get("SUPERVISOR_TOKEN")
            or os.environ.get("HASSIO_TOKEN")
            or os.environ.get("HA_CORE_TOKEN")
            or ""
        ).strip()
        base_url = (
            os.environ.get("HA_CORE_URL", "").strip() or "http://supervisor/core/api"
        ).rstrip("/")
        return base_url, token

    @property
    def is_available(self) -> bool:
        _, token = self._get_api_config()
        return bool(token)

    async def publish_sensors(
        self,
        dashboard_payload: dict[str, Any],
        macro_regime: dict[str, Any] | None = None,
    ) -> int:
        """Push portfolio KPIs, API cost, macro regime, and circuit breaker state to HA."""
        base_url, token = self._get_api_config()
        if not token:
            return 0

        summary = dashboard_payload.get("summary") or {}
        kpis = dashboard_payload.get("kpis") or {}
        api_costs = dashboard_payload.get("api_costs") or {}
        system = dashboard_payload.get("system") or {}
        macro = macro_regime or dashboard_payload.get("macro_regime") or {}

        ep = (self.settings.ha_entity_prefix or "ai_trading_sim").strip()
        fp = (self.settings.ha_friendly_prefix or "AI Trading").strip()

        states: list[tuple[str, dict[str, Any]]] = [
            (
                f"sensor.{ep}_kapital",
                {
                    "state": round(float(summary.get("total_equity_usd", 0.0)), 2),
                    "attributes": {
                        "unit_of_measurement": "USD",
                        "state_class": "measurement",
                        "icon": "mdi:wallet-outline",
                        "friendly_name": f"{fp} Kapital",
                        "cash_usd": summary.get("cash_usd", 0.0),
                        "locked_margin_usd": summary.get("locked_margin_usd", 0.0),
                        "simulation_day": system.get("simulation_day", 1),
                        "simulation_days": system.get("simulation_days", 30),
                        "is_paused": bool(summary.get("is_paused", False)),
                    },
                },
            ),
            (
                f"sensor.{ep}_gesamt_pnl",
                {
                    "state": round(float(summary.get("total_pnl_usd", 0.0)), 2),
                    "attributes": {
                        "unit_of_measurement": "USD",
                        "state_class": "measurement",
                        "icon": "mdi:chart-areaspline",
                        "friendly_name": f"{fp} Gesamt-PnL",
                        "total_pnl_pct": summary.get("total_pnl_pct", 0.0),
                        "realized_pnl_cum_usd": summary.get("realized_pnl_cum_usd", 0.0),
                    },
                },
            ),
            (
                f"sensor.{ep}_tages_pnl",
                {
                    "state": round(float(summary.get("daily_pnl_pct", 0.0)), 2),
                    "attributes": {
                        "unit_of_measurement": "%",
                        "state_class": "measurement",
                        "icon": "mdi:percent-outline",
                        "friendly_name": f"{fp} Tages-PnL",
                    },
                },
            ),
            (
                f"sensor.{ep}_offener_pnl",
                {
                    "state": round(float(summary.get("unrealized_pnl_usd", 0.0)), 2),
                    "attributes": {
                        "unit_of_measurement": "USD",
                        "state_class": "measurement",
                        "icon": "mdi:trending-up",
                        "friendly_name": f"{fp} Offener PnL",
                    },
                },
            ),
            (
                f"sensor.{ep}_offene_positionen",
                {
                    "state": int(summary.get("open_positions_count", 0)),
                    "attributes": {
                        "unit_of_measurement": "Positionen",
                        "state_class": "measurement",
                        "icon": "mdi:briefcase-outline",
                        "friendly_name": f"{fp} Offene Positionen",
                    },
                },
            ),
            (
                f"sensor.{ep}_win_rate",
                {
                    "state": round(float(kpis.get("win_rate_pct", 0.0)), 1),
                    "attributes": {
                        "unit_of_measurement": "%",
                        "state_class": "measurement",
                        "icon": "mdi:trophy-outline",
                        "friendly_name": f"{fp} Win-Rate",
                        "total_trades": kpis.get("total_trades", 0),
                        "sharpe_ratio": kpis.get("sharpe_ratio", "n/a (<14 Tage)"),
                        "max_drawdown_pct": kpis.get("max_drawdown_pct", 0.0),
                    },
                },
            ),
            (
                f"sensor.{ep}_api_kosten_heute",
                {
                    "state": round(float(api_costs.get("today_eur", 0.0)), 4),
                    "attributes": {
                        "unit_of_measurement": "EUR",
                        "state_class": "measurement",
                        "icon": "mdi:currency-eur",
                        "friendly_name": f"{fp} API-Kosten Heute",
                        "month_eur": api_costs.get("month_eur", 0.0),
                        "gemini_today_eur": api_costs.get("gemini_today_eur", 0.0),
                        "gemini_month_eur": api_costs.get("gemini_month_eur", 0.0),
                        "x_today_eur": api_costs.get("x_today_eur", 0.0),
                        "x_month_eur": api_costs.get("x_month_eur", 0.0),
                        "x_today_posts": api_costs.get("x_today_posts", 0),
                        "daily_limit_eur": api_costs.get("daily_limit_eur", 1.50),
                        "cap_reached": bool(api_costs.get("cap_reached", False)),
                    },
                },
            ),
            (
                f"sensor.{ep}_x_api_kosten_heute",
                {
                    "state": round(float(api_costs.get("x_today_eur", 0.0)), 4),
                    "attributes": {
                        "unit_of_measurement": "EUR",
                        "state_class": "measurement",
                        "icon": "mdi:currency-eur",
                        "friendly_name": f"{fp} X-API-Kosten Heute",
                        "month_eur": api_costs.get("x_month_eur", 0.0),
                        "today_usd": api_costs.get("x_today_usd", 0.0),
                        "month_usd": api_costs.get("x_month_usd", 0.0),
                        "today_posts": api_costs.get("x_today_posts", 0),
                        "month_posts": api_costs.get("x_month_posts", 0),
                        "today_calls": api_costs.get("x_today_calls", 0),
                    },
                },
            ),
            (
                f"sensor.{ep}_markt_regime",
                {
                    "state": str(macro.get("regime", "NEUTRAL")),
                    "attributes": {
                        "icon": "mdi:compass-outline",
                        "friendly_name": f"{fp} Markt-Regime",
                        "vix": macro.get("vix"),
                        "dxy": macro.get("dxy"),
                        "fear_greed_value": macro.get("fear_greed_value"),
                        "fear_greed_label": macro.get("fear_greed_label"),
                        "summary_de": macro.get("summary_de", ""),
                    },
                },
            ),
            (
                f"binary_sensor.{ep}_notbremse",
                {
                    "state": "on" if summary.get("circuit_breaker_active") else "off",
                    "attributes": {
                        "device_class": "problem",
                        "icon": "mdi:shield-alert",
                        "friendly_name": f"{fp} Tages-Notbremse",
                    },
                },
            ),
        ]

        published = 0
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                for entity_id, payload in states:
                    resp = await client.post(
                        f"{base_url}/states/{entity_id}",
                        json=payload,
                        headers=headers,
                    )
                    if resp.status_code in (200, 201):
                        published += 1
                    else:
                        logger.debug(
                            "HA Sensor-Update %s fehlgeschlagen (HTTP %d)",
                            entity_id,
                            resp.status_code,
                        )
        except Exception as exc:
            logger.debug("HA Sensor-Publish Fehler: %s", exc)
        return published

    async def send_notification(self, title: str, message: str) -> int:
        """Send push notification via configured HA notify service(s)."""
        if not self.settings.ha_notifications_enabled:
            return 0
        base_url, token = self._get_api_config()
        if not token:
            return 0

        services = [
            s.strip().removeprefix("notify.")
            for s in self.settings.ha_notify_service.split(",")
            if s.strip()
        ]
        if not services:
            return 0

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        sent = 0
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                for svc in services:
                    resp = await client.post(
                        f"{base_url}/services/notify/{svc}",
                        json={"title": title, "message": message},
                        headers=headers,
                    )
                    if resp.status_code in (200, 201):
                        sent += 1
                    else:
                        logger.debug(
                            "HA Notify notify.%s fehlgeschlagen (HTTP %d)",
                            svc,
                            resp.status_code,
                        )
        except Exception as exc:
            logger.debug("HA Notify Fehler: %s", exc)
        return sent
