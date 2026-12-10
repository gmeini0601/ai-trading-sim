from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import ccxt
import httpx
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
import yfinance as yf

try:
    import pandas_ta as ta  # type: ignore
except ImportError:
    import pandas_ta_classic as ta  # type: ignore

from app.settings import Settings
from app.universe import (
    ALL_KNOWN_ASSET_MAP,
    get_universe_for_profile,
    is_market_open,
    round_price,
)

logger = logging.getLogger(__name__)


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        if np.isnan(f) or np.isinf(f):
            return None
        return f
    except Exception:
        return None


def _col_by_prefix(df: pd.DataFrame, prefix: str) -> pd.Series | None:
    for col in df.columns:
        if str(col).startswith(prefix):
            return df[col]
    return None


def compute_timeframe_indicators(df: pd.DataFrame) -> dict[str, Any]:
    """Compute EMA 20/50/200, RSI(14), ATR(14), Volume Ratio, MACD(12,26,9), and Bollinger Squeeze."""
    if df is None or df.empty or len(df) < 15:
        return {}

    work = df.copy()
    work.columns = [str(c).lower() for c in work.columns]
    for col in ("open", "high", "low", "close", "volume"):
        if col not in work.columns:
            return {}
        work[col] = pd.to_numeric(work[col], errors="coerce")

    work = work.dropna(subset=["open", "high", "low", "close"]).copy()
    if len(work) < 15:
        return {}

    close = work["close"]
    high = work["high"]
    low = work["low"]
    volume = work["volume"].fillna(0.0)

    ema20_s = ta.ema(close, length=20) if len(work) >= 20 else None
    ema50_s = ta.ema(close, length=50) if len(work) >= 50 else None
    ema200_s = ta.ema(close, length=200) if len(work) >= 200 else None
    rsi14_s = ta.rsi(close, length=14) if len(work) >= 15 else None
    atr14_s = ta.atr(high, low, close, length=14) if len(work) >= 15 else None

    ema20 = _safe_float(ema20_s.iloc[-1]) if ema20_s is not None and not ema20_s.empty else None
    ema50 = _safe_float(ema50_s.iloc[-1]) if ema50_s is not None and not ema50_s.empty else None
    ema200 = _safe_float(ema200_s.iloc[-1]) if ema200_s is not None and not ema200_s.empty else None
    rsi14 = _safe_float(rsi14_s.iloc[-1]) if rsi14_s is not None and not rsi14_s.empty else None
    atr14 = _safe_float(atr14_s.iloc[-1]) if atr14_s is not None and not atr14_s.empty else None

    # MACD (12, 26, 9)
    macd_hist: float | None = None
    macd_cross: str | None = None
    if len(work) >= 35:
        macd_df = ta.macd(close, fast=12, slow=26, signal=9)
        if macd_df is not None and not macd_df.empty:
            hist_s = _col_by_prefix(macd_df, "MACDh_")
            if hist_s is not None:
                valid_hist = hist_s.dropna()
                if len(valid_hist) >= 2:
                    prev_h = _safe_float(valid_hist.iloc[-2])
                    curr_h = _safe_float(valid_hist.iloc[-1])
                    if curr_h is not None:
                        macd_hist = round(curr_h, 5)
                    if prev_h is not None and curr_h is not None:
                        if prev_h <= 0 < curr_h:
                            macd_cross = "BULLISH"
                        elif prev_h >= 0 > curr_h:
                            macd_cross = "BEARISH"

    # Bollinger Bands (20, 2.0) & Squeeze
    bb_upper: float | None = None
    bb_lower: float | None = None
    bb_width_pct: float | None = None
    bb_squeeze = False
    if len(work) >= 25:
        bb_df = ta.bbands(close, length=20, std=2.0)
        if bb_df is not None and not bb_df.empty:
            bbl_s = _col_by_prefix(bb_df, "BBL_")
            bbm_s = _col_by_prefix(bb_df, "BBM_")
            bbu_s = _col_by_prefix(bb_df, "BBU_")
            bbb_s = _col_by_prefix(bb_df, "BBB_")
            if bbl_s is not None and bbm_s is not None and bbu_s is not None:
                bb_lower = _safe_float(bbl_s.iloc[-1])
                bb_mid = _safe_float(bbm_s.iloc[-1])
                bb_upper = _safe_float(bbu_s.iloc[-1])
                bw_series = (
                    bbb_s.dropna()
                    if bbb_s is not None and not bbb_s.dropna().empty
                    else ((bbu_s - bbl_s) / bbm_s.replace(0, np.nan) * 100.0).dropna()
                )
                if not bw_series.empty:
                    curr_bw = _safe_float(bw_series.iloc[-1])
                    if curr_bw is not None:
                        bb_width_pct = round(curr_bw, 2)
                        if len(bw_series) >= 20:
                            q20 = float(bw_series.tail(50).quantile(0.20))
                            bb_squeeze = curr_bw <= q20
                elif bb_lower and bb_upper and bb_mid and bb_mid > 0:
                    bb_width_pct = round((bb_upper - bb_lower) / bb_mid * 100.0, 2)

    vol_ratio: float | None = None
    if len(work) >= 21 and float(volume.sum()) > 0:
        completed_mean = float(volume.iloc[-21:-1].mean())
        if completed_mean > 0:
            latest_vol = float(volume.iloc[-1])
            prev_completed_vol = float(volume.iloc[-2])
            if latest_vol < prev_completed_vol * 0.1 and len(work) >= 22:
                prev_mean = float(volume.iloc[-22:-2].mean())
                if prev_mean > 0:
                    vol_ratio = round(prev_completed_vol / prev_mean, 2)
                else:
                    vol_ratio = round(latest_vol / completed_mean, 2)
            else:
                vol_ratio = round(latest_vol / completed_mean, 2)

    last_close = _safe_float(close.iloc[-1])
    return {
        "close": round_price(last_close),
        "ema_20": round_price(ema20),
        "ema_50": round_price(ema50),
        "ema_200": round_price(ema200),
        "rsi_14": round(rsi14, 2) if rsi14 is not None else None,
        "atr_14": round_price(atr14),
        "volume_ratio": vol_ratio,
        "macd_hist": macd_hist,
        "macd_cross": macd_cross,
        "bb_upper": round_price(bb_upper),
        "bb_lower": round_price(bb_lower),
        "bb_width_pct": bb_width_pct,
        "bb_squeeze": bb_squeeze,
        "bars": int(len(work)),
    }


def _resample_1h_to_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
    if df_1h is None or df_1h.empty:
        return pd.DataFrame()
    work = df_1h.copy()
    if not isinstance(work.index, pd.DatetimeIndex):
        work.index = pd.to_datetime(work.index, utc=True)
    return (
        work.resample("4h")
        .agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
        )
        .dropna(subset=["open", "high", "low", "close"])
    )


def _ohlcv_to_df(rows: list[list[float]]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df = df.set_index("timestamp").sort_index()
    return df


def _parse_calendar_earnings_dt(cal: Any) -> datetime | None:
    if cal is None:
        return None
    raw_val: Any = None
    if isinstance(cal, dict):
        dates = cal.get("Earnings Date")
        if isinstance(dates, (list, tuple)) and dates:
            raw_val = dates[0]
        elif dates is not None:
            raw_val = dates
    elif isinstance(cal, pd.DataFrame) and not cal.empty:
        for key in ("Earnings Date", 0):
            if key in cal.index:
                raw_val = cal.loc[key].iloc[0]
                break
            if key in cal.columns:
                raw_val = cal[key].iloc[0]
                break

    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val if raw_val.tzinfo else raw_val.replace(tzinfo=timezone.utc)
    if isinstance(raw_val, date):
        return datetime(raw_val.year, raw_val.month, raw_val.day, 14, 0, tzinfo=timezone.utc)
    try:
        ts = pd.to_datetime(raw_val, utc=True)
        return ts.to_pydatetime()
    except Exception:
        return None


class MarketDataService:
    """Fetches real-time, OHLCV, macro regime, earnings, and chart series across ccxt and yfinance."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._universe, self._asset_map = get_universe_for_profile(settings.trading_profile)
        self._crypto_assets = tuple(a for a in self._universe if a.source == "ccxt")
        self._yf_assets = tuple(a for a in self._universe if a.source == "yfinance")
        self._eurusd_rate: float = 1.08
        self._eurusd_fetched_at: float = 0.0
        self._ccxt_clients: dict[str, ccxt.Exchange] = {}
        self._latest_snapshots: dict[str, dict[str, Any]] = {}
        self._recent_ohlcv_1h: dict[str, list[dict[str, Any]]] = {}
        self._earnings_cache: dict[str, str | None] = {}
        self._earnings_fetched_at: float = 0.0
        self._macro_regime: dict[str, Any] = {
            "regime": "NEUTRAL",
            "vix": None,
            "dxy": None,
            "fear_greed_value": None,
            "fear_greed_label": None,
            "summary_de": "Makro-Daten werden geladen…",
            "updated_at": None,
        }
        self._macro_fetched_at: float = 0.0
        self._last_snapshot_at: str | None = None

        self._yf_session = requests.Session()
        self._yf_session.headers.update(
            {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        )
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        self._yf_session.mount("https://", adapter)
        self._yf_session.mount("http://", adapter)

    @property
    def last_eurusd_rate(self) -> float:
        return self._eurusd_rate

    @property
    def latest_snapshots(self) -> dict[str, dict[str, Any]]:
        return self._latest_snapshots

    @property
    def last_snapshot_at(self) -> str | None:
        return self._last_snapshot_at

    @property
    def macro_regime(self) -> dict[str, Any]:
        return self._macro_regime

    def _exchange_order(self) -> list[str]:
        pref = self.settings.crypto_exchange
        if pref == "coinbase":
            return ["coinbase", "kraken", "kucoin", "binance"]
        base_order = ["kraken", "kucoin", "binance", "coinbase"]
        if pref in base_order:
            return [pref] + [e for e in base_order if e != pref]
        return base_order

    def _get_ccxt_client(self, exchange_id: str) -> ccxt.Exchange:
        if exchange_id not in self._ccxt_clients:
            cls = getattr(ccxt, exchange_id)
            client = cls({"enableRateLimit": True, "timeout": 12000})
            client.load_markets()
            self._ccxt_clients[exchange_id] = client
        return self._ccxt_clients[exchange_id]

    def _resolve_ccxt_symbol(self, client: ccxt.Exchange, canonical_symbol: str) -> str | None:
        base, quote = canonical_symbol.split("/")
        ex_id = getattr(client, "id", "")
        if ex_id in ("coinbase", "coinbaseexchange"):
            if quote == "USDT" and f"{base}/USD" in client.markets:
                return f"{base}/USD"
            if canonical_symbol in client.markets:
                return canonical_symbol
            if f"{base}/USDC" in client.markets:
                return f"{base}/USDC"
            return None
        if canonical_symbol in client.markets:
            return canonical_symbol
        if quote == "USDT" and f"{base}/USD" in client.markets:
            return f"{base}/USD"
        return None

    async def get_eurusd_rate(self, force: bool = False) -> float:
        now = time.monotonic()
        if not force and (now - self._eurusd_fetched_at) < 300 and self._eurusd_rate > 0:
            return self._eurusd_rate

        def _fetch_yf_fx() -> float | None:
            try:
                hist = yf.Ticker("EURUSD=X", session=self._yf_session).history(period="5d", interval="1h")
                if hist is not None and not hist.empty:
                    val = _safe_float(hist["Close"].dropna().iloc[-1])
                    if val and 0.5 < val < 2.5:
                        return val
            except Exception as exc:
                logger.debug("yfinance EURUSD=X Fehler: %s", exc)
            return None

        rate = await asyncio.to_thread(_fetch_yf_fx)
        if rate is None:
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    resp = await client.get("https://api.frankfurter.app/latest?from=EUR&to=USD")
                    if resp.status_code == 200:
                        val = _safe_float(resp.json().get("rates", {}).get("USD"))
                        if val and 0.5 < val < 2.5:
                            rate = val
            except Exception as exc:
                logger.debug("Frankfurter EUR/USD Fallback Fehler: %s", exc)

        if rate is not None:
            self._eurusd_rate = round(rate, 6)
            self._eurusd_fetched_at = now
        return self._eurusd_rate

    async def refresh_macro_regime(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - self._macro_fetched_at) < 900 and self._macro_regime.get("updated_at"):
            return self._macro_regime

        def _fetch_vix_dxy() -> tuple[float | None, float | None]:
            vix_val = None
            dxy_val = None
            try:
                raw = yf.download(
                    tickers=["^VIX", "DX-Y.NYB"],
                    period="5d",
                    interval="1h",
                    group_by="ticker",
                    auto_adjust=True,
                    progress=False,
                    threads=True,
                    session=self._yf_session,
                )
                if raw is not None and not raw.empty and isinstance(raw.columns, pd.MultiIndex):
                    top = set(raw.columns.get_level_values(0))
                    if "^VIX" in top and not raw["^VIX"]["Close"].dropna().empty:
                        vix_val = _safe_float(raw["^VIX"]["Close"].dropna().iloc[-1])
                    if "DX-Y.NYB" in top and not raw["DX-Y.NYB"]["Close"].dropna().empty:
                        dxy_val = _safe_float(raw["DX-Y.NYB"]["Close"].dropna().iloc[-1])
            except Exception as exc:
                logger.debug("VIX/DXY Fehler: %s", exc)
            return vix_val, dxy_val

        async def _fetch_fng() -> tuple[int | None, str | None]:
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    resp = await client.get("https://api.alternative.me/fng/?limit=1")
                    if resp.status_code == 200:
                        data = resp.json().get("data", [])
                        if data:
                            return int(data[0]["value"]), str(data[0].get("value_classification", ""))
            except Exception as exc:
                logger.debug("Fear & Greed Fehler: %s", exc)
            return None, None

        (vix_val, dxy_val), (fng_val, fng_label) = await asyncio.gather(
            asyncio.to_thread(_fetch_vix_dxy),
            _fetch_fng(),
        )

        ref_snap = self._latest_snapshots.get("SPY") or self._latest_snapshots.get("BTC/USDT") or {}
        ref_px = _safe_float(ref_snap.get("price_usd"))
        ref_ema50 = _safe_float(((ref_snap.get("timeframes") or {}).get("1h") or {}).get("ema_50"))
        ref_below_ema50 = bool(ref_px and ref_ema50 and ref_px < ref_ema50)

        regime = "NEUTRAL"
        if (
            (vix_val is not None and vix_val >= 25.0)
            or (fng_val is not None and fng_val <= 25 and ref_below_ema50)
            or (self.settings.trading_profile == "coinbase_spot" and fng_val is not None and fng_val <= 15)
        ):
            regime = "RISK_OFF"
        elif (
            (vix_val is None or vix_val < 18.5)
            and (fng_val is None or fng_val >= 48)
            and not ref_below_ema50
        ):
            regime = "RISK_ON"

        parts: list[str] = []
        if vix_val is not None:
            parts.append(f"VIX {vix_val:.2f}")
        if dxy_val is not None:
            parts.append(f"DXY {dxy_val:.2f}")
        if fng_val is not None:
            parts.append(f"Crypto F&G {fng_val} ({fng_label})")

        self._macro_regime = {
            "regime": regime,
            "vix": round(vix_val, 2) if vix_val is not None else None,
            "dxy": round(dxy_val, 2) if dxy_val is not None else None,
            "fear_greed_value": fng_val,
            "fear_greed_label": fng_label,
            "spy_above_ema50": not ref_below_ema50 if (ref_px and ref_ema50) else None,
            "summary_de": " · ".join(parts) if parts else "Keine Makro-Indikatoren verfügbar",
            "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }
        self._macro_fetched_at = now
        return self._macro_regime

    async def refresh_earnings_dates(self, force: bool = False) -> dict[str, str | None]:
        stock_syms = [a.symbol for a in self._yf_assets if a.asset_class == "STOCKS"]
        if not stock_syms:
            return {}
        now = time.monotonic()
        if not force and self._earnings_cache and (now - self._earnings_fetched_at) < 21600:
            return self._earnings_cache

        def _fetch_one(sym: str) -> tuple[str, str | None]:
            try:
                cal = yf.Ticker(sym, session=self._yf_session).calendar
                dt = _parse_calendar_earnings_dt(cal)
                return sym, (dt.isoformat() if dt else None)
            except Exception:
                return sym, self._earnings_cache.get(sym)

        results = await asyncio.gather(*(asyncio.to_thread(_fetch_one, s) for s in stock_syms))
        for sym, iso_dt in results:
            self._earnings_cache[sym] = iso_dt
        self._earnings_fetched_at = now
        return self._earnings_cache

    def _fetch_single_crypto_ohlcv_sync(self, canonical_symbol: str) -> dict[str, pd.DataFrame]:
        frames: dict[str, pd.DataFrame] = {}
        for ex_id in self._exchange_order():
            try:
                client = self._get_ccxt_client(ex_id)
                ex_symbol = self._resolve_ccxt_symbol(client, canonical_symbol)
                if not ex_symbol:
                    continue

                raw_15m = client.fetch_ohlcv(ex_symbol, timeframe="15m", limit=240)
                raw_1h = client.fetch_ohlcv(ex_symbol, timeframe="1h", limit=240)

                df_15m = _ohlcv_to_df(raw_15m)
                df_1h = _ohlcv_to_df(raw_1h)
                if df_1h.empty:
                    continue

                df_4h = pd.DataFrame()
                if "4h" in getattr(client, "timeframes", {}):
                    try:
                        raw_4h = client.fetch_ohlcv(ex_symbol, timeframe="4h", limit=240)
                        df_4h = _ohlcv_to_df(raw_4h)
                    except Exception:
                        df_4h = pd.DataFrame()
                if df_4h.empty or len(df_4h) < 50:
                    df_4h = _resample_1h_to_4h(df_1h)

                frames = {"15m": df_15m, "1h": df_1h, "4h": df_4h, "_exchange": ex_id}  # type: ignore[dict-item]
                return frames
            except Exception as exc:
                logger.debug("ccxt %s (%s) fehlgeschlagen: %s", ex_id, canonical_symbol, exc)
                self._ccxt_clients.pop(ex_id, None)
        return frames

    def _fetch_yfinance_batch_sync(
        self, symbols: list[str], interval: str, period: str
    ) -> dict[str, pd.DataFrame]:
        result: dict[str, pd.DataFrame] = {}
        if not symbols:
            return result
        try:
            raw = yf.download(
                tickers=symbols,
                period=period,
                interval=interval,
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
                session=self._yf_session,
            )
            if raw is not None and not raw.empty:
                if isinstance(raw.columns, pd.MultiIndex):
                    top_levels = set(raw.columns.get_level_values(0))
                    for sym in symbols:
                        if sym in top_levels:
                            sub = raw[sym].dropna(subset=["Close"]).copy()
                            sub.columns = [str(c).lower() for c in sub.columns]
                            if not sub.empty:
                                result[sym] = sub
                elif len(symbols) == 1:
                    sub = raw.dropna(subset=["Close"]).copy()
                    sub.columns = [str(c).lower() for c in sub.columns]
                    if not sub.empty:
                        result[symbols[0]] = sub
        except Exception as exc:
            logger.warning("yfinance Batch-Download (%s) fehlgeschlagen: %s", interval, exc)

        for sym in symbols:
            if sym not in result or result[sym].empty:
                try:
                    hist = yf.Ticker(sym, session=self._yf_session).history(
                        period=period, interval=interval, auto_adjust=True
                    )
                    if hist is not None and not hist.empty:
                        sub = hist.dropna(subset=["Close"]).copy()
                        sub.columns = [str(c).lower() for c in sub.columns]
                        result[sym] = sub
                except Exception as exc:
                    logger.debug("yfinance Fallback %s (%s) Fehler: %s", sym, interval, exc)
        return result

    def _store_chart_series(self, symbol: str, df_1h: pd.DataFrame | None) -> None:
        if df_1h is None or df_1h.empty:
            return
        work = df_1h.tail(140).copy()
        work.columns = [str(c).lower() for c in work.columns]
        close = pd.to_numeric(work["close"], errors="coerce")
        ema20 = ta.ema(close, length=20) if len(work) >= 20 else None
        ema50 = ta.ema(close, length=50) if len(work) >= 50 else None
        tail = work.tail(96)
        bars: list[dict[str, Any]] = []
        for idx_ts, row in tail.iterrows():
            c_val = _safe_float(row.get("close"))
            if c_val is None:
                continue
            e20 = _safe_float(ema20.loc[idx_ts]) if ema20 is not None and idx_ts in ema20.index else None
            e50 = _safe_float(ema50.loc[idx_ts]) if ema50 is not None and idx_ts in ema50.index else None
            bars.append(
                {
                    "t": idx_ts.isoformat() if hasattr(idx_ts, "isoformat") else str(idx_ts),
                    "o": round_price(_safe_float(row.get("open"))),
                    "h": round_price(_safe_float(row.get("high"))),
                    "l": round_price(_safe_float(row.get("low"))),
                    "c": round_price(c_val),
                    "ema_20": round_price(e20),
                    "ema_50": round_price(e50),
                }
            )
        if bars:
            self._recent_ohlcv_1h[symbol] = bars

    async def get_chart_series(self, symbol: str) -> list[dict[str, Any]]:
        spec = self._asset_map.get(symbol)
        if spec is None:
            return []
        if symbol in self._recent_ohlcv_1h and self._recent_ohlcv_1h[symbol]:
            return self._recent_ohlcv_1h[symbol]

        eurusd = await self.get_eurusd_rate()
        df_1h: pd.DataFrame | None = None
        if spec.source == "ccxt":
            res = await asyncio.to_thread(self._fetch_single_crypto_ohlcv_sync, symbol)
            df_1h = res.get("1h")
        else:
            res = await asyncio.to_thread(self._fetch_yfinance_batch_sync, [symbol], "1h", "1mo")
            df_1h = res.get(symbol)
            if df_1h is not None and not df_1h.empty and spec.currency == "EUR":
                for col in ("open", "high", "low", "close"):
                    if col in df_1h.columns:
                        df_1h[col] = pd.to_numeric(df_1h[col], errors="coerce") * eurusd

        if df_1h is not None and not df_1h.empty:
            self._store_chart_series(symbol, df_1h)
        return self._recent_ohlcv_1h.get(symbol, [])

    def _build_asset_snapshot(
        self,
        symbol: str,
        df_15m: pd.DataFrame | None,
        df_1h: pd.DataFrame | None,
        df_4h: pd.DataFrame | None,
        eurusd_rate: float,
        source_detail: str,
    ) -> dict[str, Any] | None:
        spec = self._asset_map.get(symbol) or ALL_KNOWN_ASSET_MAP[symbol]
        fx = eurusd_rate if spec.currency == "EUR" else 1.0

        def _scale(df: pd.DataFrame | None) -> pd.DataFrame | None:
            if df is None or df.empty:
                return None
            out = df.copy()
            out.columns = [str(c).lower() for c in out.columns]
            if fx != 1.0:
                for col in ("open", "high", "low", "close"):
                    if col in out.columns:
                        out[col] = pd.to_numeric(out[col], errors="coerce") * fx
            if not isinstance(out.index, pd.DatetimeIndex):
                out.index = pd.to_datetime(out.index, utc=True)
            elif out.index.tz is None:
                out.index = out.index.tz_localize(timezone.utc)
            else:
                out.index = out.index.tz_convert(timezone.utc)
            return out.sort_index()

        s15 = _scale(df_15m)
        s1h = _scale(df_1h)
        s4h = _scale(df_4h)
        if s4h is None and s1h is not None:
            s4h = _resample_1h_to_4h(s1h)

        if s1h is not None and not s1h.empty:
            self._store_chart_series(symbol, s1h)

        ref_df = s15 if (s15 is not None and not s15.empty) else s1h
        if ref_df is None or ref_df.empty:
            return None

        price = _safe_float(ref_df["close"].iloc[-1])
        if price is None or price <= 0:
            return None

        now_utc = datetime.now(timezone.utc)
        cutoff_24h = now_utc - timedelta(hours=24)
        cutoff_7d = now_utc - timedelta(days=7)

        hist_src = s1h if (s1h is not None and not s1h.empty) else ref_df
        window_24h = hist_src[hist_src.index >= cutoff_24h]
        if window_24h.empty:
            window_24h = hist_src.tail(24)
        high_24h = _safe_float(window_24h["high"].max())
        low_24h = _safe_float(window_24h["low"].min())

        window_7d = hist_src[hist_src.index >= cutoff_7d]
        if window_7d.empty:
            window_7d = hist_src.tail(168)
        high_7d = _safe_float(window_7d["high"].max())
        low_7d = _safe_float(window_7d["low"].min())

        change_1h_pct = 0.0
        if s1h is not None and len(s1h) >= 2:
            prev_1h = _safe_float(s1h["close"].iloc[-2])
            curr_1h = _safe_float(s1h["close"].iloc[-1])
            if prev_1h and curr_1h and prev_1h > 0:
                change_1h_pct = round(((curr_1h - prev_1h) / prev_1h) * 100.0, 2)

        change_24h_pct = 0.0
        if s1h is not None and not window_24h.empty:
            open_24h = _safe_float(window_24h["open"].iloc[0])
            if open_24h and open_24h > 0:
                change_24h_pct = round(((price - open_24h) / open_24h) * 100.0, 2)

        ind_15m = compute_timeframe_indicators(s15) if s15 is not None else {}
        ind_1h = compute_timeframe_indicators(s1h) if s1h is not None else {}
        ind_4h = compute_timeframe_indicators(s4h) if s4h is not None else {}

        next_earnings_iso = self._earnings_cache.get(symbol)
        earnings_blackout = False
        if next_earnings_iso and self.settings.earnings_blackout_hours > 0:
            try:
                e_dt = datetime.fromisoformat(next_earnings_iso)
                hrs = (e_dt - now_utc).total_seconds() / 3600.0
                if -12.0 <= hrs <= float(self.settings.earnings_blackout_hours):
                    earnings_blackout = True
            except Exception:
                pass

        market_open, market_note = is_market_open(symbol, now_utc)
        return {
            "asset": symbol,
            "name": spec.name,
            "asset_class": spec.asset_class,
            "currency_native": spec.currency,
            "price_usd": round_price(price),
            "eurusd_rate": round(eurusd_rate, 6) if spec.currency == "EUR" else None,
            "max_leverage": spec.max_leverage,
            "market_open": market_open,
            "market_note": market_note,
            "high_24h": round_price(high_24h),
            "low_24h": round_price(low_24h),
            "high_7d": round_price(high_7d),
            "low_7d": round_price(low_7d),
            "change_1h_pct": change_1h_pct,
            "change_24h_pct": change_24h_pct,
            "next_earnings_at": next_earnings_iso,
            "earnings_blackout": earnings_blackout,
            "timeframes": {
                "15m": ind_15m,
                "1h": ind_1h,
                "4h": ind_4h,
            },
            "source": source_detail,
            "updated_at": now_utc.replace(microsecond=0).isoformat(),
        }

    async def refresh_all_snapshots(self) -> dict[str, dict[str, Any]]:
        """Fetch OHLCV (15m/1h/4h), earnings calendar, indicators, and macro regime."""
        eurusd_rate, _ = await asyncio.gather(
            self.get_eurusd_rate(),
            self.refresh_earnings_dates(),
        )

        yf_symbols = [a.symbol for a in self._yf_assets]
        crypto_tasks = [
            asyncio.to_thread(self._fetch_single_crypto_ohlcv_sync, a.symbol)
            for a in self._crypto_assets
        ]
        yf_15m_task = (
            asyncio.to_thread(self._fetch_yfinance_batch_sync, yf_symbols, "15m", "60d")
            if yf_symbols
            else asyncio.sleep(0, result={})
        )
        yf_1h_task = (
            asyncio.to_thread(self._fetch_yfinance_batch_sync, yf_symbols, "1h", "6mo")
            if yf_symbols
            else asyncio.sleep(0, result={})
        )

        crypto_results, yf_15m_map, yf_1h_map = await asyncio.gather(
            asyncio.gather(*crypto_tasks, return_exceptions=True),
            yf_15m_task,
            yf_1h_task,
        )

        snapshots: dict[str, dict[str, Any]] = {}

        for asset, res in zip(self._crypto_assets, crypto_results):
            if isinstance(res, dict) and res:
                snap = self._build_asset_snapshot(
                    asset.symbol,
                    res.get("15m"),
                    res.get("1h"),
                    res.get("4h"),
                    eurusd_rate,
                    f"ccxt:{res.get('_exchange', 'auto')}",
                )
                if snap:
                    snapshots[asset.symbol] = snap
            else:
                logger.warning("Krypto-Snapshot für %s fehlgeschlagen: %s", asset.symbol, res)

        for asset in self._yf_assets:
            df_15m = yf_15m_map.get(asset.symbol)
            df_1h = yf_1h_map.get(asset.symbol)
            snap = self._build_asset_snapshot(
                asset.symbol,
                df_15m,
                df_1h,
                None,
                eurusd_rate,
                "yfinance",
            )
            if snap:
                snapshots[asset.symbol] = snap
            else:
                logger.warning("yfinance-Snapshot für %s nicht verfügbar", asset.symbol)

        merged = dict(self._latest_snapshots)
        merged.update(snapshots)
        self._latest_snapshots = merged
        self._last_snapshot_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        await self.refresh_macro_regime()

        logger.info(
            "Marktdaten aktualisiert: %d/%d Assets geladen (EUR/USD=%.4f, Regime=%s)",
            len(snapshots),
            len(self._universe),
            eurusd_rate,
            self._macro_regime.get("regime"),
        )
        return self._latest_snapshots

    def _fetch_crypto_spots_sync(self, symbols: list[str]) -> dict[str, float]:
        prices: dict[str, float] = {}
        remaining = list(symbols)
        for ex_id in self._exchange_order():
            if not remaining:
                break
            try:
                client = self._get_ccxt_client(ex_id)
                still_missing: list[str] = []
                for sym in remaining:
                    ex_sym = self._resolve_ccxt_symbol(client, sym)
                    if not ex_sym:
                        still_missing.append(sym)
                        continue
                    try:
                        ticker = client.fetch_ticker(ex_sym)
                        last = _safe_float(ticker.get("last") or ticker.get("close"))
                        if last and last > 0:
                            prices[sym] = round_price(last) or last
                        else:
                            still_missing.append(sym)
                    except Exception:
                        still_missing.append(sym)
                remaining = still_missing
            except Exception as exc:
                logger.debug("ccxt Spot %s Fehler: %s", ex_id, exc)
                self._ccxt_clients.pop(ex_id, None)
        return prices

    def _fetch_yf_spots_sync(self, symbols: list[str], eurusd_rate: float) -> dict[str, float]:
        prices: dict[str, float] = {}
        if not symbols:
            return prices
        batches = self._fetch_yfinance_batch_sync(symbols, interval="5m", period="2d")
        for sym in symbols:
            df = batches.get(sym)
            if df is None or df.empty:
                continue
            val = _safe_float(df["close"].dropna().iloc[-1])
            if val and val > 0:
                spec = self._asset_map.get(sym) or ALL_KNOWN_ASSET_MAP.get(sym)
                if spec and spec.currency == "EUR":
                    val *= eurusd_rate
                prices[sym] = round_price(val) or val
        return prices

    async def fetch_spot_prices(self, symbols: list[str]) -> dict[str, float]:
        unique_syms = list(
            dict.fromkeys(s for s in symbols if (s in self._asset_map or s == "SPY"))
        )
        if not unique_syms:
            return {}

        crypto_syms = [
            s
            for s in unique_syms
            if (self._asset_map.get(s) or ALL_KNOWN_ASSET_MAP[s]).source == "ccxt"
        ]
        yf_syms = [
            s
            for s in unique_syms
            if (self._asset_map.get(s) or ALL_KNOWN_ASSET_MAP[s]).source == "yfinance"
        ]

        needs_fx = any(
            (self._asset_map.get(s) or ALL_KNOWN_ASSET_MAP[s]).currency == "EUR"
            for s in yf_syms
        )
        eurusd = await self.get_eurusd_rate() if needs_fx else self._eurusd_rate

        crypto_task = (
            asyncio.to_thread(self._fetch_crypto_spots_sync, crypto_syms)
            if crypto_syms
            else asyncio.sleep(0, result={})
        )
        yf_task = (
            asyncio.to_thread(self._fetch_yf_spots_sync, yf_syms, eurusd)
            if yf_syms
            else asyncio.sleep(0, result={})
        )
        c_prices, y_prices = await asyncio.gather(crypto_task, yf_task)
        combined: dict[str, float] = {}
        if isinstance(c_prices, dict):
            combined.update(c_prices)
        if isinstance(y_prices, dict):
            combined.update(y_prices)

        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        for sym, px in combined.items():
            if sym in self._latest_snapshots:
                self._latest_snapshots[sym]["price_usd"] = px
                self._latest_snapshots[sym]["updated_at"] = now_iso
        return combined
