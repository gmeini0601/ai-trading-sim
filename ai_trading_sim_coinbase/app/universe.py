from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


from app.profile import DEFAULT_TRADING_PROFILE


@dataclass(frozen=True)
class AssetSpec:
    symbol: str
    name: str
    asset_class: str  # CRYPTO | STOCKS | COMMODITIES | INDICES
    source: str       # ccxt | yfinance
    market: str       # 24_7 | US_NYSE | EU_XETRA
    currency: str     # USD | EUR
    max_leverage: float
    keywords: tuple[str, ...]


MULTI_ASSET_UNIVERSE: tuple[AssetSpec, ...] = (
    # --- Krypto (10 Werte, 24/7, max 3x Hebel) ---
    AssetSpec("BTC/USDT", "Bitcoin", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("btc", "bitcoin", "btc/usdt", "btcusd")),
    AssetSpec("ETH/USDT", "Ethereum", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("eth", "ethereum", "ether", "eth/usdt")),
    AssetSpec("SOL/USDT", "Solana", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("sol", "solana", "sol/usdt")),
    AssetSpec("XRP/USDT", "Ripple XRP", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("xrp", "ripple", "xrp/usdt")),
    AssetSpec("LINK/USDT", "Chainlink", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("chainlink", "link/usdt")),
    AssetSpec("NEAR/USDT", "NEAR Protocol", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("near protocol", "near/usdt")),
    AssetSpec("ADA/USDT", "Cardano", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("ada", "cardano", "ada/usdt")),
    AssetSpec("AVAX/USDT", "Avalanche", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("avax", "avalanche", "avax/usdt")),
    AssetSpec("HBAR/USDT", "Hedera", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("hbar", "hedera", "hbar/usdt")),
    AssetSpec("DOGE/USDT", "Dogecoin", "CRYPTO", "ccxt", "24_7", "USD", 3.0, ("doge", "dogecoin", "doge/usdt")),

    # --- US-Aktien (12 Werte, NYSE/NASDAQ, max 5x Hebel) ---
    AssetSpec("NVDA", "NVIDIA", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("nvda", "nvidia")),
    AssetSpec("AMD", "AMD", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("amd", "advanced micro devices")),
    AssetSpec("MSFT", "Microsoft", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("msft", "microsoft")),
    AssetSpec("META", "Meta Platforms", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("meta platforms", "facebook", "zuckerberg", "meta ")),
    AssetSpec("AMZN", "Amazon", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("amzn", "amazon", "aws")),
    AssetSpec("TSLA", "Tesla", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("tsla", "tesla", "elon musk")),
    AssetSpec("PLTR", "Palantir", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("pltr", "palantir")),
    AssetSpec("MSTR", "Strategy (MicroStrategy)", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("mstr", "microstrategy", "strategy inc")),
    AssetSpec("COIN", "Coinbase", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("coinbase", "coin stock")),
    AssetSpec("RKLB", "Rocket Lab", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("rklb", "rocket lab")),
    AssetSpec("LLY", "Eli Lilly", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("lly", "eli lilly", "zepbound", "mounjaro")),
    AssetSpec("XOM", "Exxon Mobil", "STOCKS", "yfinance", "US_NYSE", "USD", 5.0, ("xom", "exxon", "exxonmobil")),

    # --- EU-Aktien (2 Werte, XETRA, automatische EUR->USD Umrechnung, max 5x Hebel) ---
    AssetSpec("RHM.DE", "Rheinmetall", "STOCKS", "yfinance", "EU_XETRA", "EUR", 5.0, ("rhm.de", "rheinmetall", "defense germany")),
    AssetSpec("SAP.DE", "SAP SE", "STOCKS", "yfinance", "EU_XETRA", "EUR", 5.0, ("sap.de", "sap se", "sap earnings")),

    # --- Edelmetalle & Rohstoffe (5 Werte, US ETFs, max 5x Hebel) ---
    AssetSpec("GLD", "SPDR Gold Shares", "COMMODITIES", "yfinance", "US_NYSE", "USD", 5.0, ("gld", "gold price", "gold rally", "spot gold", "bullion")),
    AssetSpec("SLV", "iShares Silver Trust", "COMMODITIES", "yfinance", "US_NYSE", "USD", 5.0, ("slv", "silver price", "silver rally")),
    AssetSpec("USO", "United States Oil Fund", "COMMODITIES", "yfinance", "US_NYSE", "USD", 5.0, ("uso", "crude oil", "wti", "brent", "opec", "oil price")),
    AssetSpec("CPER", "US Copper Index Fund", "COMMODITIES", "yfinance", "US_NYSE", "USD", 5.0, ("cper", "copper")),
    AssetSpec("UNG", "US Natural Gas Fund", "COMMODITIES", "yfinance", "US_NYSE", "USD", 5.0, ("ung", "natural gas", "henry hub")),

    # --- Indizes & Makro (3 Werte, US ETFs, max 5x Hebel) ---
    AssetSpec("SPY", "SPDR S&P 500 ETF (Benchmark)", "INDICES", "yfinance", "US_NYSE", "USD", 5.0, ("spy", "s&p 500", "s&p500", "sp500", "wall street", "fed ", "fomc", "inflation", "cpi")),
    AssetSpec("QQQ", "Invesco QQQ (Nasdaq 100)", "INDICES", "yfinance", "US_NYSE", "USD", 5.0, ("qqq", "nasdaq", "tech stocks")),
    AssetSpec("TLT", "iShares 20+ Year Treasury Bond", "INDICES", "yfinance", "US_NYSE", "USD", 5.0, ("tlt", "treasury yield", "bond yields", "10-year", "20-year treasury", "fed rates")),
)

COINBASE_SPOT_UNIVERSE: tuple[AssetSpec, ...] = (
    # --- Coinbase Advanced Spot (10 liquide Werte, 24/7, strikt 1.0x Spot Long-Only) ---
    AssetSpec("BTC/USDT", "Bitcoin", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("btc", "bitcoin", "btc/usdt", "btcusd")),
    AssetSpec("ETH/USDT", "Ethereum", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("eth", "ethereum", "ether", "eth/usdt", "ethusd")),
    AssetSpec("SOL/USDT", "Solana", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("sol", "solana", "sol/usdt", "solusd")),
    AssetSpec("XRP/USDT", "Ripple XRP", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("xrp", "ripple", "xrp/usdt", "xrpusd")),
    AssetSpec("ADA/USDT", "Cardano", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("ada", "cardano", "ada/usdt", "adausd")),
    AssetSpec("LINK/USDT", "Chainlink", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("chainlink", "link/usdt", "linkusd")),
    AssetSpec("AVAX/USDT", "Avalanche", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("avax", "avalanche", "avax/usdt", "avaxusd")),
    AssetSpec("NEAR/USDT", "NEAR Protocol", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("near protocol", "near/usdt", "nearusd")),
    AssetSpec("SUI/USDT", "Sui", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("sui", "sui network", "sui/usdt", "suiusd")),
    AssetSpec("DOT/USDT", "Polkadot", "CRYPTO", "ccxt", "24_7", "USD", 1.0, ("polkadot", "dot/usdt", "dotusd")),
)


def get_universe_for_profile(profile: str) -> tuple[tuple[AssetSpec, ...], dict[str, AssetSpec]]:
    clean = str(profile or "").strip().lower()
    if "coinbase" in clean:
        u = COINBASE_SPOT_UNIVERSE
    else:
        u = MULTI_ASSET_UNIVERSE
    return u, {a.symbol: a for a in u}


_ALL_KNOWN_MAP: dict[str, AssetSpec] = {a.symbol: a for a in MULTI_ASSET_UNIVERSE}
for _spec in COINBASE_SPOT_UNIVERSE:
    if _spec.symbol not in _ALL_KNOWN_MAP:
        _ALL_KNOWN_MAP[_spec.symbol] = _spec
ALL_KNOWN_ASSETS: tuple[AssetSpec, ...] = tuple(_ALL_KNOWN_MAP.values())
ALL_KNOWN_ASSET_MAP: dict[str, AssetSpec] = _ALL_KNOWN_MAP

ASSET_UNIVERSE, ASSET_MAP = get_universe_for_profile(DEFAULT_TRADING_PROFILE)
CRYPTO_ASSETS: tuple[AssetSpec, ...] = tuple(a for a in ASSET_UNIVERSE if a.source == "ccxt")
YFINANCE_ASSETS: tuple[AssetSpec, ...] = tuple(a for a in ASSET_UNIVERSE if a.source == "yfinance")

NY_TZ = ZoneInfo("America/New_York")
BERLIN_TZ = ZoneInfo("Europe/Berlin")


def round_price(value: float | None) -> float | None:
    if value is None:
        return None
    abs_val = abs(value)
    if abs_val < 1.0:
        return round(float(value), 6)
    if abs_val < 10.0:
        return round(float(value), 4)
    return round(float(value), 2)


def _easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday via Anonymous/Meeus algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_us(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last_day = date(year, 12, 31)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def nyse_holidays(year: int) -> set[date]:
    easter = _easter_sunday(year)
    holidays = {
        _observed_us(date(year, 1, 1)),                 # New Year's Day
        _nth_weekday(year, 1, 0, 3),                    # MLK Day
        _nth_weekday(year, 2, 0, 3),                    # Presidents' Day
        easter - timedelta(days=2),                     # Good Friday
        _last_weekday(year, 5, 0),                      # Memorial Day
        _observed_us(date(year, 6, 19)),                # Juneteenth
        _observed_us(date(year, 7, 4)),                 # Independence Day
        _nth_weekday(year, 9, 0, 1),                    # Labor Day
        _nth_weekday(year, 11, 3, 4),                   # Thanksgiving
        _observed_us(date(year, 12, 25)),               # Christmas
    }
    # Handle Dec 31 observed New Year's for year+1
    next_ny = _observed_us(date(year + 1, 1, 1))
    if next_ny.year == year:
        holidays.add(next_ny)
    return holidays


def xetra_holidays(year: int) -> set[date]:
    easter = _easter_sunday(year)
    return {
        date(year, 1, 1),
        easter - timedelta(days=2),  # Karfreitag
        easter + timedelta(days=1),  # Ostermontag
        date(year, 5, 1),
        date(year, 12, 24),
        date(year, 12, 25),
        date(year, 12, 26),
        date(year, 12, 31),
    }


def is_market_open(symbol: str, now_utc: datetime | None = None) -> tuple[bool, str]:
    spec = ASSET_MAP.get(symbol) or ALL_KNOWN_ASSET_MAP.get(symbol)
    if spec is None:
        return False, "Unbekanntes Asset"

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

    if spec.market == "24_7":
        return True, "24/7 Krypto"

    if spec.market == "US_NYSE":
        local_dt = now_utc.astimezone(NY_TZ)
        local_date = local_dt.date()
        local_time = local_dt.time()
        if local_dt.weekday() >= 5:
            return False, "US-Börse geschlossen (Wochenende)"
        if local_date in nyse_holidays(local_date.year):
            return False, "US-Börse geschlossen (Feiertag)"
        if time(9, 30) <= local_time < time(16, 0):
            return True, "NYSE/NASDAQ regulär geöffnet"
        return False, "US-Börse außerhalb regulärer Handelszeit (09:30–16:00 ET)"

    if spec.market == "EU_XETRA":
        local_dt = now_utc.astimezone(BERLIN_TZ)
        local_date = local_dt.date()
        local_time = local_dt.time()
        if local_dt.weekday() >= 5:
            return False, "XETRA geschlossen (Wochenende)"
        if local_date in xetra_holidays(local_date.year):
            return False, "XETRA geschlossen (Feiertag)"
        if time(9, 0) <= local_time < time(17, 30):
            return True, "XETRA regulär geöffnet"
        return False, "XETRA außerhalb regulärer Handelszeit (09:00–17:30 CET)"

    return False, "Unbekannter Handelsplatz"
