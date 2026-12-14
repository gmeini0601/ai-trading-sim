from __future__ import annotations

import os
from typing import Any

DEFAULT_TRADING_PROFILE = (
    os.environ.get("DEFAULT_TRADING_PROFILE", "").strip().lower() or "coinbase_spot"
)

PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "multi_asset": {
        "initial_capital_usd": 10000.0,
        "cycle_interval_minutes": 20,
        "daily_api_cost_limit_eur": 1.50,
        "risk_off_skip_empty": False,
        "shortlist_max_assets": 8,
        "max_same_class_positions": 2,
        "earnings_blackout_hours": 48,
        "max_position_equity_pct": 0.20,
        "fee_rate": 0.0010,
        "slippage_rate": 0.0002,
        "thinking_level": "HIGH",
        "crypto_exchange": "auto",
        "spot_long_only": False,
    },
    "coinbase_spot": {
        "initial_capital_usd": 1000.0,
        "cycle_interval_minutes": 60,
        "daily_api_cost_limit_eur": 0.80,
        "risk_off_skip_empty": True,
        "shortlist_max_assets": 6,
        "max_same_class_positions": 5,
        "earnings_blackout_hours": 0,
        "max_position_equity_pct": 0.12,
        "fee_rate": 0.0040,
        "slippage_rate": 0.0005,
        "thinking_level": "MEDIUM",
        "crypto_exchange": "coinbase",
        "spot_long_only": True,
    },
}
