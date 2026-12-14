from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


from app.profile import DEFAULT_TRADING_PROFILE, PROFILE_DEFAULTS

DEFAULT_X_ACCOUNTS = "tier10k,whale_alert,lookonchain,glassnodealerts"
DEFAULT_X_SHARED_CACHE_PATH = "/share/ai_trading_sim_x_cache.json"


@dataclass
class Settings:
    gemini_api_key: str
    gemini_model: str
    thinking_level: str
    daily_api_cost_limit_eur: float
    initial_capital_usd: float
    cycle_interval_minutes: int
    monitor_interval_seconds: int
    shortlist_max_assets: int
    crypto_exchange: str
    finnhub_api_key: str
    cryptopanic_api_key: str
    review_timezone: str
    simulation_days: int
    ha_notifications_enabled: bool
    ha_notify_service: str
    trailing_stop_enabled: bool
    max_same_class_positions: int
    earnings_blackout_hours: int
    log_level: str
    data_dir: Path
    options_source: str
    x_bearer_token: str = ""
    x_accounts: str = DEFAULT_X_ACCOUNTS
    x_poll_interval_minutes: int = 30
    trading_profile: str = "multi_asset"
    spot_long_only: bool = False
    max_position_equity_pct: float = 0.20
    fee_rate: float = 0.0010
    slippage_rate: float = 0.0002
    risk_off_skip_empty: bool = False
    x_shared_cache_path: Path = Path(DEFAULT_X_SHARED_CACHE_PATH)
    ha_entity_prefix: str = "ai_trading_sim"
    ha_friendly_prefix: str = "AI Trading"
    app_title: str = "AI Trading Sim"


def _resolve_data_dir() -> Path:
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        path = Path(env_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    ha_data = Path("/data")
    if ha_data.exists() and os.access(ha_data, os.W_OK):
        return ha_data

    local_data = Path.cwd() / "data"
    local_data.mkdir(parents=True, exist_ok=True)
    return local_data


def _read_options_json(options_path: Path) -> dict[str, Any]:
    if not options_path.exists():
        return {}
    try:
        with options_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return raw
    except Exception as exc:
        logging.getLogger(__name__).warning("Konnte %s nicht laden: %s", options_path, exc)
    return {}


def _pick(
    options: dict[str, Any],
    opt_key: str,
    env_key: str,
    default: Any,
    cast: type,
) -> Any:
    val = options.get(opt_key)
    if val is not None and str(val).strip() != "":
        try:
            return cast(val)
        except Exception:
            pass
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val.strip() != "":
        try:
            return cast(env_val.strip())
        except Exception:
            pass
    return cast(default)


def _pick_bool(options: dict[str, Any], opt_key: str, env_key: str, default: bool) -> bool:
    val = options.get(opt_key)
    if val is not None and str(val).strip() != "":
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in {"1", "true", "yes", "on"}
    env_val = os.environ.get(env_key)
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() in {"1", "true", "yes", "on"}
    return default


def load_settings() -> Settings:
    load_dotenv(override=False)

    data_dir = _resolve_data_dir()
    options_path = Path(os.environ.get("OPTIONS_JSON_PATH", str(data_dir / "options.json")))
    if not options_path.exists() and Path("/data/options.json").exists():
        options_path = Path("/data/options.json")

    options = _read_options_json(options_path)
    source = str(options_path) if options else "env/.env"

    raw_profile = str(
        _pick(options, "trading_profile", "TRADING_PROFILE", DEFAULT_TRADING_PROFILE, str)
    ).strip().lower()
    profile = "coinbase_spot" if "coinbase" in raw_profile else "multi_asset"
    is_coinbase = profile == "coinbase_spot"
    p_def = PROFILE_DEFAULTS[profile]

    log_level = str(
        _pick(options, "log_level", "LOG_LEVEL", "info", str)
    ).strip().lower()
    if log_level not in {"debug", "info", "warning", "error", "critical"}:
        log_level = "info"

    default_thinking = str(p_def["thinking_level"])
    thinking_level = str(
        _pick(options, "thinking_level", "THINKING_LEVEL", default_thinking, str)
    ).strip().upper()
    if thinking_level not in {"LOW", "MEDIUM", "HIGH"}:
        thinking_level = default_thinking

    monitor_seconds = max(
        60,
        min(120, _pick(options, "monitor_interval_seconds", "MONITOR_INTERVAL_SECONDS", 60, int)),
    )
    cycle_minutes = max(
        5,
        min(
            240,
            _pick(
                options,
                "cycle_interval_minutes",
                "CYCLE_INTERVAL_MINUTES",
                int(p_def["cycle_interval_minutes"]),
                int,
            ),
        ),
    )
    shortlist_max = max(
        4,
        min(
            12,
            _pick(
                options,
                "shortlist_max_assets",
                "SHORTLIST_MAX_ASSETS",
                int(p_def["shortlist_max_assets"]),
                int,
            ),
        ),
    )

    default_exchange = str(p_def["crypto_exchange"])
    crypto_exchange = str(
        _pick(options, "crypto_exchange", "CRYPTO_EXCHANGE", default_exchange, str)
    ).strip().lower()
    if crypto_exchange not in {"auto", "coinbase", "binance", "kraken", "kucoin"}:
        crypto_exchange = default_exchange

    max_pos_pct = max(
        0.02,
        min(
            0.50,
            _pick(
                options,
                "max_position_equity_pct",
                "MAX_POSITION_EQUITY_PCT",
                float(p_def["max_position_equity_pct"]),
                float,
            ),
        ),
    )
    fee_rate = max(
        0.0,
        min(
            0.02,
            _pick(options, "fee_rate", "FEE_RATE", float(p_def["fee_rate"]), float),
        ),
    )
    slippage_rate = max(
        0.0,
        min(
            0.01,
            _pick(
                options,
                "slippage_rate",
                "SLIPPAGE_RATE",
                float(p_def["slippage_rate"]),
                float,
            ),
        ),
    )
    x_cache_raw = str(
        _pick(
            options,
            "x_shared_cache_path",
            "X_SHARED_CACHE_PATH",
            DEFAULT_X_SHARED_CACHE_PATH,
            str,
        )
    ).strip() or DEFAULT_X_SHARED_CACHE_PATH

    daily_limit_default = float(p_def["daily_api_cost_limit_eur"])
    daily_limit_val = _pick(
        options,
        "daily_api_cost_limit_eur",
        "DAILY_API_COST_LIMIT_EUR",
        _pick(
            options,
            "max_daily_api_cost_eur",
            "MAX_DAILY_API_COST_EUR",
            daily_limit_default,
            float,
        ),
        float,
    )

    return Settings(
        gemini_api_key=str(_pick(options, "gemini_api_key", "GEMINI_API_KEY", "", str)).strip(),
        gemini_model=str(
            _pick(options, "gemini_model", "GEMINI_MODEL", "gemini-3.8-flash", str)
        ).strip(),
        thinking_level=thinking_level,
        daily_api_cost_limit_eur=max(0.05, daily_limit_val),
        initial_capital_usd=max(
            100.0,
            _pick(
                options,
                "initial_capital_usd",
                "INITIAL_CAPITAL_USD",
                float(p_def["initial_capital_usd"]),
                float,
            ),
        ),
        cycle_interval_minutes=cycle_minutes,
        monitor_interval_seconds=monitor_seconds,
        shortlist_max_assets=shortlist_max,
        crypto_exchange=crypto_exchange,
        finnhub_api_key=str(_pick(options, "finnhub_api_key", "FINNHUB_API_KEY", "", str)).strip(),
        cryptopanic_api_key=str(
            _pick(options, "cryptopanic_api_key", "CRYPTOPANIC_API_KEY", "", str)
        ).strip(),
        review_timezone=str(
            _pick(options, "review_timezone", "REVIEW_TIMEZONE", "Europe/Berlin", str)
        ).strip(),
        simulation_days=max(1, _pick(options, "simulation_days", "SIMULATION_DAYS", 30, int)),
        ha_notifications_enabled=_pick_bool(
            options, "ha_notifications_enabled", "HA_NOTIFICATIONS_ENABLED", True
        ),
        ha_notify_service=str(
            _pick(options, "ha_notify_service", "HA_NOTIFY_SERVICE", "notify", str)
        ).strip()
        or "notify",
        trailing_stop_enabled=_pick_bool(
            options, "trailing_stop_enabled", "TRAILING_STOP_ENABLED", True
        ),
        max_same_class_positions=max(
            1,
            min(
                5,
                _pick(
                    options,
                    "max_same_class_positions",
                    "MAX_SAME_CLASS_POSITIONS",
                    int(p_def["max_same_class_positions"]),
                    int,
                ),
            ),
        ),
        earnings_blackout_hours=max(
            0,
            min(
                168,
                _pick(
                    options,
                    "earnings_blackout_hours",
                    "EARNINGS_BLACKOUT_HOURS",
                    int(p_def["earnings_blackout_hours"]),
                    int,
                ),
            ),
        ),
        x_bearer_token=str(
            _pick(options, "x_bearer_token", "X_BEARER_TOKEN", "", str)
        ).strip(),
        x_accounts=str(
            _pick(options, "x_accounts", "X_ACCOUNTS", DEFAULT_X_ACCOUNTS, str)
        ).strip()
        or DEFAULT_X_ACCOUNTS,
        x_poll_interval_minutes=max(
            10,
            min(120, _pick(options, "x_poll_interval_minutes", "X_POLL_INTERVAL_MINUTES", 30, int)),
        ),
        trading_profile=profile,
        spot_long_only=_pick_bool(
            options, "spot_long_only", "SPOT_LONG_ONLY", bool(p_def["spot_long_only"])
        ),
        max_position_equity_pct=max_pos_pct,
        fee_rate=fee_rate,
        slippage_rate=slippage_rate,
        risk_off_skip_empty=_pick_bool(
            options, "risk_off_skip_empty", "RISK_OFF_SKIP_EMPTY", bool(p_def["risk_off_skip_empty"])
        ),
        x_shared_cache_path=Path(x_cache_raw),
        ha_entity_prefix="ai_trading_sim_coinbase" if is_coinbase else "ai_trading_sim",
        ha_friendly_prefix="Coinbase Spot" if is_coinbase else "AI Trading",
        app_title="AI Trading Sim - Coinbase Spot" if is_coinbase else "AI Trading Sim",
        log_level=log_level,
        data_dir=data_dir,
        options_source=source,
    )


def configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    for noisy in ("httpx", "httpcore", "urllib3", "ccxt", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
