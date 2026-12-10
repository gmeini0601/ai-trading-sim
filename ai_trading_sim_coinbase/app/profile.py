from __future__ import annotations

import os

DEFAULT_TRADING_PROFILE = (
    os.environ.get("DEFAULT_TRADING_PROFILE", "").strip().lower() or "coinbase_spot"
)
