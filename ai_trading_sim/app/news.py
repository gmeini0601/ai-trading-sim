from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx

from app.database import Database, utc_now_iso
from app.settings import Settings
from app.universe import ASSET_UNIVERSE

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


def match_assets_for_headline(title: str, summary: str = "") -> list[str]:
    text = f" {title} {summary} ".lower()
    matched: list[str] = []
    for spec in ASSET_UNIVERSE:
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


class NewsAggregator:
    """Aggregates RSS + optional Finnhub/CryptoPanic headlines with strict SQLite SHA-256 deduplication."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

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
                matched = match_assets_for_headline(title, summary)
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
                            "matched_assets": match_assets_for_headline(title, summary),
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
                            "matched_assets": match_assets_for_headline(title, ""),
                            "published_at": str(row.get("published_at", ""))[:80],
                        }
                    )
        except Exception as exc:
            logger.debug("CryptoPanic News Fehler: %s", exc)
        return items

    async def refresh_news(self) -> int:
        """Fetch feeds concurrently, deduplicate via SHA-256 hash, and batch insert into SQLite."""
        headers = {"User-Agent": "Mozilla/5.0 (compatible; AITradingSim/1.0)"}
        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=True, headers=headers
        ) as client:
            tasks = [self._fetch_rss_feed(client, src, url) for src, url in RSS_FEEDS]
            tasks.append(self._fetch_finnhub(client))
            tasks.append(self._fetch_cryptopanic(client))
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
