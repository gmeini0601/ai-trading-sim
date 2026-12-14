from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import feedparser
import httpx

from app.database import Database, utc_now_iso
from app.settings import Settings
from app.universe import ALL_KNOWN_ASSETS, ASSET_UNIVERSE, get_universe_for_profile

logger = logging.getLogger(__name__)

RSS_FEEDS: tuple[tuple[str, str], ...] = (
    (
        "Yahoo Finance",
        "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,AMD,MSFT,META,AMZN,TSLA,PLTR,MSTR,COIN,SPY,QQQ,GLD,SLV,USO,TLT,BTC-USD&region=US&lang=en-US",
    ),
    (
        "Reuters Markets",
        "https://news.google.com/rss/search?q=source:Reuters+finance+OR+stocks+OR+markets&hl=en-US&gl=US&ceid=US:en",
    ),
    (
        "CoinDesk",
        "https://news.google.com/rss/search?q=site:coindesk.com&hl=en-US&gl=US&ceid=US:en",
    ),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    (
        "CNBC Finance",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
    ),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
)


def normalize_title(title: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", title.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def compute_news_hash(title: str) -> str:
    norm = normalize_title(title)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def match_assets_for_headline(
    title: str,
    summary: str = "",
    universe: tuple[Any, ...] | None = None,
) -> list[str]:
    text = f" {title} {summary} ".lower()
    matched: list[str] = []
    specs = universe if universe is not None else ALL_KNOWN_ASSETS
    for spec in specs:
        for kw in spec.keywords:
            kw_clean = kw.strip().lower()
            if not kw_clean:
                continue
            if len(kw_clean) <= 5 and "/" not in kw_clean and "." not in kw_clean:
                pattern = rf"(?<![a-z0-9]){re.escape(kw_clean)}(?![a-z0-9])"
                if re.search(pattern, text):
                    matched.append(spec.symbol)
                    break
            else:
                if kw_clean in text:
                    matched.append(spec.symbol)
                    break
    return matched


X_RECENT_SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
X_USERS_BY_URL = "https://api.x.com/2/users/by"
X_POST_READ_USD = 0.005
X_USER_READ_USD = 0.010

KNOWN_X_AUTHOR_IDS_FALLBACK: dict[str, str] = {
    "44196397": "elonmusk",
}


def calculate_x_api_cost(
    billable_posts: int,
    billable_users: int,
    eurusd_rate: float = 1.088,
) -> tuple[float, float]:
    fx = eurusd_rate if eurusd_rate and 0.5 < eurusd_rate < 2.5 else 1.088
    cost_usd = round(
        max(0, billable_posts) * X_POST_READ_USD + max(0, billable_users) * X_USER_READ_USD,
        6,
    )
    cost_eur = round(cost_usd / fx, 6)
    return cost_usd, cost_eur


X_ACCOUNT_ASSET_MAP: dict[str, tuple[str, ...]] = {
    "elonmusk": ("DOGE/USDT", "BTC/USDT", "TSLA"),
    "saylor": ("BTC/USDT", "MSTR"),
    "vitalikbuterin": ("ETH/USDT",),
    "brian_armstrong": ("COIN",),
    "glassnodealerts": ("BTC/USDT", "ETH/USDT"),
}

_CASHTAG_TO_ASSET: dict[str, str] = {}
for _spec in ALL_KNOWN_ASSETS:
    _base = _spec.symbol.split("/")[0].split(".")[0].upper()
    _CASHTAG_TO_ASSET[_base] = _spec.symbol


def parse_x_accounts(raw_accounts: str) -> list[str]:
    handles: list[str] = []
    seen_lower: set[str] = set()
    for part in str(raw_accounts or "").replace(";", ",").split(","):
        handle = part.strip().lstrip("@").strip()
        if not handle or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
            continue
        low = handle.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            handles.append(handle)
    return handles


def build_x_search_query(accounts: list[str], max_len: int = 512) -> str:
    if not accounts:
        return ""
    suffix = " -is:retweet -is:reply"
    clauses: list[str] = []
    for acc in accounts:
        candidate_clauses = clauses + [f"from:{acc}"]
        candidate = f"({' OR '.join(candidate_clauses)}){suffix}"
        if len(candidate) <= max_len:
            clauses = candidate_clauses
        else:
            break
    if not clauses:
        return ""
    return f"({' OR '.join(clauses)}){suffix}"


def format_x_social_tag(username: str) -> str:
    clean = str(username or "unknown").strip().lstrip("@") or "unknown"
    return f"[X-SOCIAL | @{clean}]"


def _extract_x_username_from_tag(source: str) -> str:
    m = re.search(r"\[X-SOCIAL\s*\|\s*@?([^\]]+)\]", str(source or ""))
    if m:
        return m.group(1).strip().lstrip("@")
    return ""


BEARISH_INFLOW_TAG = "[BEARISH EXCHANGE INFLOW]"
_INFLOW_ASSETS_RE = re.compile(r"\b(btc|bitcoin|eth|ethereum|sol|solana)\b", re.IGNORECASE)
_INFLOW_DEST_RE = re.compile(
    r"(?:\bto\s+#?(?:coinbase|binance|kraken|bitfinex|okx|bybit|bitstamp|gemini|robinhood|upbit|kucoin|bitget|htx|huobi|crypto\.com|gate\.?io|exchange)\b"
    r"|\bdeposited?\s+(?:to|on|into|at)\s+#?(?:coinbase|binance|kraken|bitfinex|okx|bybit|bitstamp|gemini|exchange)\b)",
    re.IGNORECASE,
)


def is_bearish_whale_exchange_inflow(text: str, username: str) -> bool:
    if str(username or "").strip().lstrip("@").lower() != "whale_alert":
        return False
    raw = str(text or "")
    return bool(_INFLOW_ASSETS_RE.search(raw) and _INFLOW_DEST_RE.search(raw))


def annotate_x_social_title(text: str, username: str) -> str:
    clean = str(text or "").strip()
    if not clean:
        return clean
    if is_bearish_whale_exchange_inflow(clean, username) and BEARISH_INFLOW_TAG not in clean:
        return f"{BEARISH_INFLOW_TAG} {clean}"
    return clean


def match_assets_for_x_post(
    text: str,
    username: str,
    allowed_symbols: set[str] | None = None,
) -> list[str]:
    universe_specs = (
        tuple(s for s in ALL_KNOWN_ASSETS if s.symbol in allowed_symbols)
        if allowed_symbols is not None
        else ALL_KNOWN_ASSETS
    )
    matched = list(match_assets_for_headline(text, "", universe=universe_specs))
    seen = set(matched)
    for tag in re.findall(r"\$([A-Za-z]{2,6})\b", text or ""):
        sym = _CASHTAG_TO_ASSET.get(tag.upper())
        if sym and sym not in seen and (allowed_symbols is None or sym in allowed_symbols):
            seen.add(sym)
            matched.append(sym)
    account_assets = X_ACCOUNT_ASSET_MAP.get(str(username or "").strip().lstrip("@").lower(), ())
    for sym in account_assets:
        if sym not in seen and (allowed_symbols is None or sym in allowed_symbols):
            seen.add(sym)
            matched.append(sym)
    return matched


class NewsAggregator:
    """Aggregates RSS + optional Finnhub/CryptoPanic/X-Social signals with strict SQLite SHA-256 deduplication."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._universe, self._asset_map = get_universe_for_profile(settings.trading_profile)
        self._allowed_symbols = set(self._asset_map.keys())
        self._x_author_map: dict[str, str] = {}

    async def _fetch_rss_feed(
        self, client: httpx.AsyncClient, source: str, url: str
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                logger.debug("RSS %s HTTP %d", source, resp.status_code)
                return items
            parsed = feedparser.parse(resp.text)
            for entry in parsed.entries[:25]:
                title = str(entry.get("title", "")).strip()
                if not title:
                    continue
                link = str(entry.get("link", "")).strip()
                summary = str(entry.get("summary", "") or entry.get("description", "")).strip()
                published = str(entry.get("published", "") or entry.get("updated", "")).strip()
                matched = match_assets_for_headline(title, summary, universe=self._universe)
                items.append(
                    {
                        "news_hash": compute_news_hash(title),
                        "title": title[:300],
                        "source": source,
                        "url": link[:500],
                        "matched_assets": matched,
                        "published_at": published[:80],
                    }
                )
        except Exception as exc:
            logger.debug("RSS Fehler (%s): %s", source, exc)
        return items

    async def _fetch_finnhub(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        key = self.settings.finnhub_api_key
        if not key:
            return []
        items: list[dict[str, Any]] = []
        try:
            resp = await client.get(
                "https://finnhub.io/api/v1/news",
                params={"category": "general", "token": key},
            )
            if resp.status_code == 200:
                for row in resp.json()[:30]:
                    title = str(row.get("headline", "")).strip()
                    if not title:
                        continue
                    summary = str(row.get("summary", "")).strip()
                    ts = row.get("datetime")
                    pub = (
                        datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                        if ts
                        else ""
                    )
                    items.append(
                        {
                            "news_hash": compute_news_hash(title),
                            "title": title[:300],
                            "source": f"Finnhub:{row.get('source', 'Market')}",
                            "url": str(row.get("url", ""))[:500],
                            "matched_assets": match_assets_for_headline(
                                title, summary, universe=self._universe
                            ),
                            "published_at": pub,
                        }
                    )
        except Exception as exc:
            logger.debug("Finnhub News Fehler: %s", exc)
        return items

    async def _fetch_cryptopanic(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        key = self.settings.cryptopanic_api_key
        if not key:
            return []
        items: list[dict[str, Any]] = []
        try:
            resp = await client.get(
                "https://cryptopanic.com/api/v1/posts/",
                params={"auth_token": key, "public": "true"},
            )
            if resp.status_code == 200:
                for row in resp.json().get("results", [])[:30]:
                    title = str(row.get("title", "")).strip()
                    if not title:
                        continue
                    items.append(
                        {
                            "news_hash": compute_news_hash(title),
                            "title": title[:300],
                            "source": "CryptoPanic",
                            "url": str(row.get("url", ""))[:500],
                            "matched_assets": match_assets_for_headline(
                                title, "", universe=self._universe
                            ),
                            "published_at": str(row.get("published_at", ""))[:80],
                        }
                    )
        except Exception as exc:
            logger.debug("CryptoPanic News Fehler: %s", exc)
        return items

    def _x_poll_due(self) -> bool:
        last_iso = (self.db.get_state("x_last_poll_at", "") or "").strip()
        if not last_iso:
            return True
        try:
            last_dt = datetime.fromisoformat(last_iso)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
            min_interval = max(10, int(self.settings.x_poll_interval_minutes)) * 60 - 15
            return elapsed >= min_interval
        except Exception:
            return True

    def _load_x_author_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        raw = self.db.get_state("x_author_id_map", "") or ""
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for uid, uname in parsed.items():
                        uid_s = str(uid).strip()
                        uname_s = str(uname).strip().lstrip("@")
                        if uid_s and uname_s:
                            mapping[uid_s] = uname_s
            except Exception:
                pass
        mapping.update(self._x_author_map)
        self._x_author_map = dict(mapping)
        return mapping

    def _save_x_author_map(self, mapping: dict[str, str]) -> None:
        cleaned = {
            str(uid).strip(): str(uname).strip().lstrip("@")
            for uid, uname in mapping.items()
            if str(uid).strip() and str(uname).strip()
        }
        self._x_author_map.update(cleaned)
        self.db.set_state("x_author_id_map", json.dumps(self._x_author_map, ensure_ascii=False))

    async def _ensure_x_author_ids(
        self,
        client: httpx.AsyncClient,
        accounts: list[str],
        headers: dict[str, str],
    ) -> dict[str, str]:
        author_map = self._load_x_author_map()
        known_lower = {u.lower() for u in author_map.values()}
        resolved_handles: set[str] = set()
        raw_resolved = self.db.get_state("x_author_handles_resolved", "") or ""
        if raw_resolved:
            try:
                parsed = json.loads(raw_resolved)
                if isinstance(parsed, list):
                    resolved_handles = {str(h).strip().lower() for h in parsed if h}
            except Exception:
                pass

        missing = [
            acc
            for acc in accounts
            if acc.lower() not in known_lower and acc.lower() not in resolved_handles
        ]
        if not missing:
            return author_map

        try:
            resp = await client.get(
                X_USERS_BY_URL,
                params={"usernames": ",".join(missing[:100])},
                headers=headers,
            )
            if resp.status_code == 200:
                payload = resp.json()
                newly_resolved: dict[str, str] = {}
                for u in payload.get("data") or []:
                    uid = str(u.get("id", "")).strip()
                    uname = str(u.get("username", "")).strip().lstrip("@")
                    if uid and uname:
                        author_map[uid] = uname
                        newly_resolved[uid] = uname
                resolved_handles.update(acc.lower() for acc in missing[:100])
                self.db.set_state(
                    "x_author_handles_resolved",
                    json.dumps(sorted(resolved_handles), ensure_ascii=False),
                )
                if newly_resolved:
                    self._save_x_author_map(author_map)
                    self._record_x_api_cost(
                        tweets=[],
                        users_map=newly_resolved,
                        since_id_used=None,
                        newest_id=None,
                        http_status=resp.status_code,
                    )
            else:
                logger.debug("X /2/users/by HTTP %d", resp.status_code)
        except Exception as exc:
            logger.debug("X /2/users/by Fehler: %s", exc)
        return author_map

    def _write_shared_x_cache(
        self,
        new_items: list[dict[str, Any]],
        since_id: str | None,
    ) -> None:
        cache_path = self.settings.x_shared_cache_path
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            existing_items: list[dict[str, Any]] = []
            if cache_path.exists():
                try:
                    raw = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
                        existing_items = [
                            dict(it)
                            for it in raw["items"]
                            if isinstance(it, dict) and it.get("news_hash") and it.get("title")
                        ]
                except Exception:
                    existing_items = []
            else:
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(hours=24)
                ).replace(microsecond=0).isoformat()
                rows = self.db.query_all(
                    """
                    SELECT news_hash, title, source, url, matched_assets_json, published_at, first_seen_at
                    FROM seen_news
                    WHERE source LIKE '[X-SOCIAL |%' AND first_seen_at >= ?
                    ORDER BY first_seen_at DESC
                    LIMIT 40
                    """,
                    (cutoff,),
                )
                for r in rows:
                    try:
                        matched = json.loads(r.get("matched_assets_json") or "[]")
                    except Exception:
                        matched = []
                    existing_items.append(
                        {
                            "news_hash": r["news_hash"],
                            "title": r["title"],
                            "source": r["source"],
                            "url": r["url"],
                            "matched_assets": matched,
                            "published_at": r.get("published_at") or r.get("first_seen_at") or "",
                        }
                    )

            merged: list[dict[str, Any]] = []
            seen_hashes: set[str] = set()
            for item in [*new_items, *existing_items]:
                h = str(item.get("news_hash") or "").strip()
                if not h or h in seen_hashes:
                    continue
                seen_hashes.add(h)
                merged.append(
                    {
                        "news_hash": h,
                        "title": str(item.get("title") or "")[:300],
                        "source": str(item.get("source") or ""),
                        "url": str(item.get("url") or "")[:500],
                        "matched_assets": list(item.get("matched_assets") or []),
                        "published_at": str(item.get("published_at") or "")[:80],
                    }
                )
                if len(merged) >= 50:
                    break

            payload = {
                "updated_at": utc_now_iso(),
                "source_profile": self.settings.trading_profile,
                "since_id": since_id,
                "poll_interval_minutes": int(self.settings.x_poll_interval_minutes),
                "items": merged,
            }
            tmp_path = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, cache_path)
        except Exception as exc:
            logger.debug("Shared X-Cache konnte nicht nach %s geschrieben werden: %s", cache_path, exc)

    def _read_shared_x_cache(self) -> list[dict[str, Any]]:
        cache_path = self.settings.x_shared_cache_path
        if not cache_path.exists():
            return []
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            rows = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(rows, list):
                return []
            items: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = str(row.get("title") or "").strip()
                source = str(row.get("source") or "").strip()
                if not title or not source.startswith("[X-SOCIAL |"):
                    continue
                username = _extract_x_username_from_tag(source)
                annotated_title = annotate_x_social_title(title, username)
                matched = match_assets_for_x_post(
                    annotated_title,
                    username,
                    allowed_symbols=self._allowed_symbols,
                )
                items.append(
                    {
                        "news_hash": str(row.get("news_hash") or compute_news_hash(title)),
                        "title": annotated_title[:300],
                        "source": source,
                        "url": str(row.get("url") or "https://x.com")[:500],
                        "matched_assets": matched,
                        "published_at": str(row.get("published_at") or "")[:80],
                    }
                )
            return items
        except Exception as exc:
            logger.debug("Shared X-Cache Lesefehler (%s): %s", cache_path, exc)
            return []

    def _record_x_api_cost(
        self,
        tweets: list[dict[str, Any]],
        users_map: dict[str, str],
        since_id_used: str | None,
        newest_id: str | None,
        http_status: int,
    ) -> tuple[float, float]:
        today_utc = datetime.now(timezone.utc).date().isoformat()
        raw_billed = self.db.get_state("x_billed_resources_utc", "") or ""
        seen_posts: set[str] = set()
        seen_users: set[str] = set()
        try:
            parsed = json.loads(raw_billed) if raw_billed else {}
            if parsed.get("date") == today_utc:
                seen_posts = set(str(x) for x in parsed.get("post_ids") or [] if x)
                seen_users = set(str(x).lower() for x in parsed.get("usernames") or [] if x)
        except Exception:
            seen_posts, seen_users = set(), set()

        ret_post_ids = {str(tw.get("id", "")).strip() for tw in tweets if tw.get("id")}
        ret_usernames = {str(u or "").strip().lower() for u in users_map.values() if u}

        new_posts = ret_post_ids - seen_posts
        new_users = ret_usernames - seen_users

        seen_posts.update(ret_post_ids)
        seen_users.update(ret_usernames)
        self.db.set_state(
            "x_billed_resources_utc",
            json.dumps(
                {
                    "date": today_utc,
                    "post_ids": sorted(seen_posts)[-2000:],
                    "usernames": sorted(seen_users),
                },
                ensure_ascii=False,
            ),
        )

        try:
            fx = float(self.db.get_state("last_eurusd_rate", "1.088") or 1.088)
            if not (0.5 < fx < 2.5):
                fx = 1.088
        except Exception:
            fx = 1.088

        billable_posts = len(new_posts)
        billable_users = len(new_users)
        cost_usd, cost_eur = calculate_x_api_cost(billable_posts, billable_users, fx)

        self.db.execute(
            """
            INSERT INTO x_api_calls (
                timestamp, posts_returned, billable_posts, users_returned, billable_users,
                cost_usd, cost_eur, since_id_used, newest_id, http_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                len(ret_post_ids),
                billable_posts,
                len(ret_usernames),
                billable_users,
                cost_usd,
                cost_eur,
                since_id_used,
                newest_id,
                http_status,
            ),
        )
        return cost_usd, cost_eur

    async def _fetch_x_recent(
        self, client: httpx.AsyncClient, force: bool = False
    ) -> list[dict[str, Any]]:
        token = (self.settings.x_bearer_token or "").strip()
        if not token:
            return self._read_shared_x_cache()
        accounts = parse_x_accounts(self.settings.x_accounts)
        query = build_x_search_query(accounts)
        if not query:
            return []
        if not force and not self._x_poll_due():
            logger.debug("X-Social Fetch übersprungen (Intervall %d Min. noch aktiv)", self.settings.x_poll_interval_minutes)
            return []
        if not force and self.db.get_today_api_cost_eur() >= self.settings.daily_api_cost_limit_eur:
            logger.info("X-Social Fetch pausiert (Tages-API-Kostenlimit erreicht).")
            return []

        headers = {"Authorization": f"Bearer {token}"}
        author_map = await self._ensure_x_author_ids(client, accounts, headers)

        params: dict[str, Any] = {
            "query": query,
            "max_results": 10,
            "tweet.fields": "created_at,author_id,text",
        }
        since_id = self.db.get_x_since_id()
        if since_id:
            params["since_id"] = since_id

        try:
            resp = await client.get(X_RECENT_SEARCH_URL, params=params, headers=headers)
            if resp.status_code == 400 and "since_id" in params:
                logger.warning("X-Social HTTP 400 mit since_id=%s — setze x_last_since_id zurück.", since_id)
                self.db.set_state("x_last_since_id", "")
                params.pop("since_id", None)
                since_id = None
                resp = await client.get(X_RECENT_SEARCH_URL, params=params, headers=headers)

            self.db.set_state("x_last_poll_at", utc_now_iso())

            if resp.status_code != 200:
                logger.warning("X-Social API HTTP %d", resp.status_code)
                self._record_x_api_cost([], {}, since_id, None, resp.status_code)
                return []

            payload = resp.json()
            extra_users: dict[str, str] = {}
            for u in (payload.get("includes") or {}).get("users") or []:
                uid = str(u.get("id", "")).strip()
                uname = str(u.get("username", "")).strip().lstrip("@")
                if uid and uname:
                    author_map[uid] = uname
                    extra_users[uid] = uname
            if extra_users:
                self._save_x_author_map(author_map)

            tweets = payload.get("data") or []
            highest_id: str | None = None
            meta_newest = str((payload.get("meta") or {}).get("newest_id") or "").strip()
            if meta_newest.isdigit():
                highest_id = meta_newest

            local_items: list[dict[str, Any]] = []
            shared_cache_items: list[dict[str, Any]] = []
            for tw in tweets:
                tid = str(tw.get("id", "")).strip()
                text_raw = str(tw.get("text", "")).strip()
                if not text_raw:
                    continue
                if tid.isdigit() and (highest_id is None or int(tid) > int(highest_id)):
                    highest_id = tid

                clean_text = re.sub(r"\s+", " ", text_raw).strip()
                author_id = str(tw.get("author_id", "")).strip()
                resolved_username = (
                    author_map.get(author_id)
                    or KNOWN_X_AUTHOR_IDS_FALLBACK.get(author_id)
                    or ""
                )
                annotated_text = annotate_x_social_title(clean_text, resolved_username)
                tag_name = resolved_username or (f"id_{author_id}" if author_id else "unknown")
                matched_all = match_assets_for_x_post(clean_text, resolved_username)
                matched_local = [sym for sym in matched_all if sym in self._allowed_symbols]
                url = (
                    f"https://x.com/{resolved_username}/status/{tid}"
                    if tid and resolved_username
                    else f"https://x.com/i/web/status/{tid}" if tid else "https://x.com"
                )
                news_hash = compute_news_hash(clean_text)
                pub_at = str(tw.get("created_at", ""))[:80]
                source_tag = format_x_social_tag(tag_name)

                shared_cache_items.append(
                    {
                        "news_hash": news_hash,
                        "title": annotated_text[:300],
                        "source": source_tag,
                        "url": url[:500],
                        "matched_assets": matched_all,
                        "published_at": pub_at,
                    }
                )
                local_items.append(
                    {
                        "news_hash": news_hash,
                        "title": annotated_text[:300],
                        "source": source_tag,
                        "url": url[:500],
                        "matched_assets": matched_local,
                        "published_at": pub_at,
                    }
                )

            if highest_id:
                self.db.set_x_since_id(highest_id)

            self._write_shared_x_cache(shared_cache_items, highest_id or since_id)

            cost_usd, cost_eur = self._record_x_api_cost(
                tweets=tweets,
                users_map=extra_users,
                since_id_used=since_id,
                newest_id=highest_id,
                http_status=resp.status_code,
            )
            logger.info(
                "X-Social API: %d Posts abgerufen (since_id=%s, Kosten=$%.4f / %.4f €)",
                len(local_items),
                highest_id or since_id or "-",
                cost_usd,
                cost_eur,
            )
            return local_items
        except Exception as exc:
            logger.debug("X-Social Fetch Fehler: %s", exc)
            return []

    async def refresh_news(self, force_x: bool = False) -> int:
        """Fetch feeds + optional X API v2 / shared cache concurrently, deduplicate via SHA-256 hash, and batch insert into SQLite."""
        headers = {"User-Agent": "Mozilla/5.0 (compatible; AITradingSim/1.3)"}
        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=True, headers=headers
        ) as client:
            tasks = [self._fetch_rss_feed(client, src, url) for src, url in RSS_FEEDS]
            tasks.append(self._fetch_finnhub(client))
            tasks.append(self._fetch_cryptopanic(client))
            tasks.append(self._fetch_x_recent(client, force=force_x))
            batches = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: dict[str, dict[str, Any]] = {}
        for batch in batches:
            if not isinstance(batch, list):
                continue
            for item in batch:
                h = item["news_hash"]
                if h not in all_items:
                    all_items[h] = item

        if not all_items:
            return 0

        now_iso = utc_now_iso()
        inserted = 0
        with self.db.transaction() as conn:
            for item in all_items.values():
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO seen_news
                    (news_hash, title, source, url, matched_assets_json, published_at, first_seen_at, evaluated_in_cycle_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        item["news_hash"],
                        item["title"],
                        item["source"],
                        item["url"],
                        json.dumps(item["matched_assets"], ensure_ascii=False),
                        item["published_at"],
                        now_iso,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1

        logger.info("News-Aggregator: %d Meldungen geprüft, %d neu gespeichert", len(all_items), inserted)
        return inserted

    def get_unseen_news_by_asset(self, hours: int = 24) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
        """Return unseen headlines mapped to matched assets plus all unseen hashes."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(microsecond=0).isoformat()
        rows = self.db.query_all(
            """
            SELECT news_hash, title, source, url, matched_assets_json, published_at, first_seen_at
            FROM seen_news
            WHERE evaluated_in_cycle_id IS NULL AND first_seen_at >= ?
            ORDER BY first_seen_at DESC
            LIMIT 120
            """,
            (cutoff,),
        )
        by_asset: dict[str, list[dict[str, Any]]] = {}
        hashes: list[str] = []
        for r in rows:
            hashes.append(r["news_hash"])
            try:
                assets = json.loads(r["matched_assets_json"])
            except Exception:
                assets = []
            entry = {
                "title": r["title"],
                "source": r["source"],
                "published_at": r["published_at"] or r["first_seen_at"],
            }
            for sym in assets:
                by_asset.setdefault(sym, []).append(entry)
        return by_asset, hashes

    def get_recent_news_counts(self, hours: int = 24) -> dict[str, int]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(microsecond=0).isoformat()
        rows = self.db.query_all(
            "SELECT matched_assets_json FROM seen_news WHERE first_seen_at >= ?",
            (cutoff,),
        )
        counts: dict[str, int] = {}
        for r in rows:
            try:
                assets = json.loads(r["matched_assets_json"])
            except Exception:
                assets = []
            for sym in assets:
                counts[sym] = counts.get(sym, 0) + 1
        return counts

    def mark_news_evaluated(self, news_hashes: list[str], cycle_id: int) -> None:
        if not news_hashes:
            return
        with self.db.transaction() as conn:
            conn.executemany(
                "UPDATE seen_news SET evaluated_in_cycle_id = ? WHERE news_hash = ? AND evaluated_in_cycle_id IS NULL",
                [(cycle_id, h) for h in news_hashes],
            )
