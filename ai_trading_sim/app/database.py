from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Database:
    """SQLite persistence optimized for Raspberry Pi SD/SSD via WAL mode & bundled transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._create_schema()
        self._migrate_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA temp_store=MEMORY;")
            cur.execute("PRAGMA busy_timeout=10000;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.close()

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    total_equity_usd REAL NOT NULL,
                    cash_usd REAL NOT NULL,
                    locked_margin_usd REAL NOT NULL,
                    unrealized_pnl_usd REAL NOT NULL,
                    realized_pnl_cum_usd REAL NOT NULL,
                    open_positions_count INTEGER NOT NULL,
                    spy_price REAL,
                    btc_price REAL,
                    spy_benchmark_usd REAL,
                    btc_benchmark_usd REAL,
                    daily_pnl_pct REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    asset TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    side TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    entry_price REAL NOT NULL,
                    current_price REAL NOT NULL,
                    exit_price REAL,
                    quantity REAL NOT NULL,
                    margin_usd REAL NOT NULL,
                    leverage REAL NOT NULL,
                    notional_usd REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    take_profit REAL NOT NULL,
                    liquidation_price REAL NOT NULL,
                    entry_fee_usd REAL NOT NULL,
                    entry_slippage_usd REAL NOT NULL,
                    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                    confidence INTEGER NOT NULL DEFAULT 0,
                    ai_reasoning TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    close_reason TEXT,
                    cycle_id INTEGER,
                    initial_stop_loss REAL,
                    trailing_active INTEGER NOT NULL DEFAULT 0,
                    peak_favorable_price REAL,
                    atr_at_entry REAL,
                    sl_tp_updates_count INTEGER NOT NULL DEFAULT 0,
                    last_sl_update_reason TEXT
                );

                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    position_id INTEGER NOT NULL,
                    asset TEXT NOT NULL,
                    asset_class TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL NOT NULL,
                    quantity REAL NOT NULL,
                    margin_usd REAL NOT NULL,
                    leverage REAL NOT NULL,
                    notional_usd REAL NOT NULL,
                    stop_loss REAL NOT NULL,
                    take_profit REAL NOT NULL,
                    gross_pnl_usd REAL NOT NULL,
                    fees_usd REAL NOT NULL,
                    slippage_usd REAL NOT NULL,
                    net_pnl_usd REAL NOT NULL,
                    return_on_margin_pct REAL NOT NULL,
                    close_reason TEXT NOT NULL,
                    confidence INTEGER NOT NULL DEFAULT 0,
                    entry_reasoning TEXT NOT NULL,
                    exit_reasoning TEXT,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ai_cycles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    trigger_source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    shortlist_json TEXT NOT NULL DEFAULT '[]',
                    decisions_json TEXT NOT NULL DEFAULT '[]',
                    executed_orders_json TEXT NOT NULL DEFAULT '[]',
                    rejected_orders_json TEXT NOT NULL DEFAULT '[]',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    cost_eur REAL NOT NULL DEFAULT 0.0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT
                );

                CREATE TABLE IF NOT EXISTS daily_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    review_date TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    trades_analyzed_count INTEGER NOT NULL DEFAULT 0,
                    daily_net_pnl_usd REAL NOT NULL DEFAULT 0.0,
                    win_rate_pct REAL NOT NULL DEFAULT 0.0,
                    summary TEXT NOT NULL,
                    mistakes_json TEXT NOT NULL DEFAULT '[]',
                    lessons_learned_json TEXT NOT NULL DEFAULT '[]',
                    rating_score INTEGER NOT NULL DEFAULT 5,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_eur REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS seen_news (
                    news_hash TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL,
                    url TEXT NOT NULL,
                    matched_assets_json TEXT NOT NULL DEFAULT '[]',
                    published_at TEXT,
                    first_seen_at TEXT NOT NULL,
                    evaluated_in_cycle_id INTEGER
                );

                CREATE TABLE IF NOT EXISTS x_api_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    posts_returned INTEGER NOT NULL DEFAULT 0,
                    billable_posts INTEGER NOT NULL DEFAULT 0,
                    users_returned INTEGER NOT NULL DEFAULT 0,
                    billable_users INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    cost_eur REAL NOT NULL DEFAULT 0.0,
                    since_id_used TEXT,
                    newest_id TEXT,
                    http_status INTEGER NOT NULL DEFAULT 200
                );

                CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
                CREATE INDEX IF NOT EXISTS idx_trades_closed_at ON trades(closed_at);
                CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON portfolio_snapshots(timestamp);
                CREATE INDEX IF NOT EXISTS idx_cycles_ts ON ai_cycles(timestamp);
                CREATE INDEX IF NOT EXISTS idx_seen_news_eval ON seen_news(evaluated_in_cycle_id, first_seen_at);
                CREATE INDEX IF NOT EXISTS idx_x_api_calls_ts ON x_api_calls(timestamp);
                """
            )

    def _migrate_schema(self) -> None:
        """Backward-compatible ALTER TABLE migrations for existing v1.0.0 databases."""
        with self._lock:
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(positions);").fetchall()
            }
            migrations = [
                ("initial_stop_loss", "ALTER TABLE positions ADD COLUMN initial_stop_loss REAL"),
                ("trailing_active", "ALTER TABLE positions ADD COLUMN trailing_active INTEGER NOT NULL DEFAULT 0"),
                ("peak_favorable_price", "ALTER TABLE positions ADD COLUMN peak_favorable_price REAL"),
                ("atr_at_entry", "ALTER TABLE positions ADD COLUMN atr_at_entry REAL"),
                ("sl_tp_updates_count", "ALTER TABLE positions ADD COLUMN sl_tp_updates_count INTEGER NOT NULL DEFAULT 0"),
                ("last_sl_update_reason", "ALTER TABLE positions ADD COLUMN last_sl_update_reason TEXT"),
            ]
            with self.transaction() as conn:
                for col_name, ddl in migrations:
                    if col_name not in cols:
                        conn.execute(ddl)
                conn.execute(
                    "UPDATE positions SET initial_stop_loss = stop_loss WHERE initial_stop_loss IS NULL"
                )
                conn.execute(
                    "UPDATE positions SET peak_favorable_price = current_price WHERE peak_favorable_price IS NULL"
                )

            done_row = self._conn.execute(
                "SELECT value FROM bot_state WHERE key = 'cost_recalc_v112'"
            ).fetchone()
            if done_row is None:
                from app.ai_trader import calculate_gemini_cost

                cycle_rows = self._conn.execute(
                    """
                    SELECT id, model_used, input_tokens, output_tokens, thinking_tokens, cost_usd, cost_eur
                    FROM ai_cycles
                    WHERE input_tokens > 0 OR output_tokens > 0 OR thinking_tokens > 0
                    """
                ).fetchall()
                now_iso = utc_now_iso()
                with self.transaction() as conn:
                    for r in cycle_rows:
                        old_usd = float(r["cost_usd"] or 0.0)
                        old_eur = float(r["cost_eur"] or 0.0)
                        fx = (old_usd / old_eur) if (old_usd > 0 and old_eur > 0) else 1.088
                        new_usd, new_eur = calculate_gemini_cost(
                            int(r["input_tokens"] or 0),
                            int(r["output_tokens"] or 0),
                            int(r["thinking_tokens"] or 0),
                            0,
                            fx,
                            model_id=str(r["model_used"] or ""),
                        )
                        conn.execute(
                            "UPDATE ai_cycles SET cost_usd = ?, cost_eur = ? WHERE id = ?",
                            (new_usd, new_eur, r["id"]),
                        )
                    conn.execute(
                        """
                        INSERT INTO bot_state (key, value, updated_at)
                        VALUES ('cost_recalc_v112', 'done', ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (now_iso,),
                    )

            x_backfill_row = self._conn.execute(
                "SELECT value FROM bot_state WHERE key = 'x_cost_backfill_v121'"
            ).fetchone()
            if x_backfill_row is None:
                x_rows = self._conn.execute(
                    """
                    SELECT source, url, first_seen_at
                    FROM seen_news
                    WHERE source LIKE '[X-SOCIAL |%'
                    ORDER BY first_seen_at ASC
                    """
                ).fetchall()
                by_day: dict[str, list[Any]] = {}
                for xr in x_rows:
                    day = str(xr["first_seen_at"] or "")[:10]
                    if len(day) == 10:
                        by_day.setdefault(day, []).append(xr)

                today_utc = datetime.now(timezone.utc).date().isoformat()
                now_iso = utc_now_iso()
                fx_row = self._conn.execute(
                    "SELECT value FROM bot_state WHERE key = 'last_eurusd_rate'"
                ).fetchone()
                try:
                    fx = float(fx_row["value"]) if fx_row and fx_row["value"] else 1.088
                    if not (0.5 < fx < 2.5):
                        fx = 1.088
                except Exception:
                    fx = 1.088

                with self.transaction() as conn:
                    for day, items_day in sorted(by_day.items()):
                        existing_cnt = conn.execute(
                            "SELECT COUNT(*) AS c FROM x_api_calls WHERE substr(timestamp, 1, 10) = ?",
                            (day,),
                        ).fetchone()
                        if existing_cnt and int(existing_cnt["c"]) > 0:
                            continue
                        post_ids: set[str] = set()
                        usernames: set[str] = set()
                        for r in items_day:
                            src = str(r["source"] or "").strip()
                            uname = src.replace("[X-SOCIAL | @", "").rstrip("]").strip().lower()
                            if uname:
                                usernames.add(uname)
                            url = str(r["url"] or "").strip()
                            tid = url.rsplit("/", 1)[-1] if "/status/" in url else ""
                            if tid.isdigit():
                                post_ids.add(tid)
                        posts_n = len(items_day)
                        users_n = len(usernames)
                        c_usd = round(posts_n * 0.005 + users_n * 0.010, 6)
                        c_eur = round(c_usd / fx, 6)
                        ts_day = str(items_day[-1]["first_seen_at"] or now_iso)
                        conn.execute(
                            """
                            INSERT INTO x_api_calls (
                                timestamp, posts_returned, billable_posts, users_returned, billable_users,
                                cost_usd, cost_eur, since_id_used, newest_id, http_status
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 200)
                            """,
                            (ts_day, posts_n, posts_n, users_n, users_n, c_usd, c_eur),
                        )
                        if day == today_utc:
                            billed_payload = json.dumps(
                                {
                                    "date": today_utc,
                                    "post_ids": sorted(post_ids),
                                    "usernames": sorted(usernames),
                                },
                                ensure_ascii=False,
                            )
                            conn.execute(
                                """
                                INSERT INTO bot_state (key, value, updated_at)
                                VALUES ('x_billed_resources_utc', ?, ?)
                                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                                """,
                                (billed_payload, now_iso),
                            )

                    conn.execute(
                        """
                        INSERT INTO bot_state (key, value, updated_at)
                        VALUES ('x_cost_backfill_v121', 'done', ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (now_iso,),
                    )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            started_here = not self._conn.in_transaction
            if started_here:
                self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
                if started_here and self._conn.in_transaction:
                    self._conn.execute("COMMIT;")
            except Exception:
                if started_here and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
            return [dict(r) for r in rows]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.transaction() as conn:
            cur = conn.execute(sql, params)
            return cur.lastrowid

    def get_pragma(self, name: str) -> str:
        with self._lock:
            cur = self._conn.execute(f"PRAGMA {name};")
            row = cur.fetchone()
            return str(row[0]) if row else ""

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM bot_state WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_state(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        val_str = str(value)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO bot_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, val_str, now),
            )

    def get_x_since_id(self) -> str | None:
        val = (self.get_state("x_last_since_id", "") or "").strip()
        return val or None

    def set_x_since_id(self, tweet_id: str) -> None:
        clean = str(tweet_id or "").strip()
        if not clean:
            return
        current = self.get_x_since_id()
        if current and current.isdigit() and clean.isdigit():
            if int(clean) <= int(current):
                return
        self.set_state("x_last_since_id", clean)

    def ensure_initial_state(self, initial_capital_usd: float) -> None:
        now = utc_now_iso()
        today_utc = datetime.now(timezone.utc).date().isoformat()
        defaults = {
            "cash_usd": f"{initial_capital_usd:.6f}",
            "initial_capital_usd": f"{initial_capital_usd:.6f}",
            "simulation_started_at": now,
            "is_paused": "false",
            "circuit_breaker_date": "",
            "day_start_date": today_utc,
            "day_start_equity_usd": f"{initial_capital_usd:.6f}",
            "spy_start_price": "",
            "btc_start_price": "",
        }
        with self.transaction() as conn:
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO bot_state (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    def get_open_positions(self) -> list[dict[str, Any]]:
        return self.query_all(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC"
        )

    def get_position_by_id(self, position_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM positions WHERE id = ?", (position_id,))

    def get_recent_trades(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.query_all(
            "SELECT * FROM trades ORDER BY closed_at DESC LIMIT ?", (limit,)
        )

    def get_all_trades(self) -> list[dict[str, Any]]:
        return self.query_all("SELECT * FROM trades ORDER BY closed_at DESC")

    def get_api_costs_breakdown(self) -> dict[str, Any]:
        today_utc = datetime.now(timezone.utc).date().isoformat()
        month_prefix = datetime.now(timezone.utc).strftime("%Y-%m")

        g_day_cyc = self.query_one(
            "SELECT COALESCE(SUM(cost_eur), 0.0) AS s FROM ai_cycles WHERE substr(timestamp, 1, 10) = ?",
            (today_utc,),
        )
        g_day_rev = self.query_one(
            "SELECT COALESCE(SUM(cost_eur), 0.0) AS s FROM daily_reviews WHERE substr(timestamp, 1, 10) = ?",
            (today_utc,),
        )
        g_mon_cyc = self.query_one(
            "SELECT COALESCE(SUM(cost_eur), 0.0) AS s FROM ai_cycles WHERE substr(timestamp, 1, 7) = ?",
            (month_prefix,),
        )
        g_mon_rev = self.query_one(
            "SELECT COALESCE(SUM(cost_eur), 0.0) AS s FROM daily_reviews WHERE substr(timestamp, 1, 7) = ?",
            (month_prefix,),
        )

        x_day = self.query_one(
            """
            SELECT COALESCE(SUM(cost_eur), 0.0) AS eur,
                   COALESCE(SUM(cost_usd), 0.0) AS usd,
                   COALESCE(SUM(posts_returned), 0) AS posts,
                   COUNT(*) AS calls
            FROM x_api_calls WHERE substr(timestamp, 1, 10) = ?
            """,
            (today_utc,),
        )
        x_mon = self.query_one(
            """
            SELECT COALESCE(SUM(cost_eur), 0.0) AS eur,
                   COALESCE(SUM(cost_usd), 0.0) AS usd,
                   COALESCE(SUM(posts_returned), 0) AS posts
            FROM x_api_calls WHERE substr(timestamp, 1, 7) = ?
            """,
            (month_prefix,),
        )

        gemini_today_eur = float((g_day_cyc or {}).get("s", 0.0)) + float((g_day_rev or {}).get("s", 0.0))
        gemini_month_eur = float((g_mon_cyc or {}).get("s", 0.0)) + float((g_mon_rev or {}).get("s", 0.0))
        x_today_eur = float((x_day or {}).get("eur", 0.0))
        x_month_eur = float((x_mon or {}).get("eur", 0.0))
        x_today_usd = float((x_day or {}).get("usd", 0.0))
        x_month_usd = float((x_mon or {}).get("usd", 0.0))
        x_today_posts = int((x_day or {}).get("posts", 0))
        x_month_posts = int((x_mon or {}).get("posts", 0))
        x_today_calls = int((x_day or {}).get("calls", 0))

        return {
            "gemini_today_eur": gemini_today_eur,
            "gemini_month_eur": gemini_month_eur,
            "x_today_eur": x_today_eur,
            "x_month_eur": x_month_eur,
            "x_today_usd": x_today_usd,
            "x_month_usd": x_month_usd,
            "x_today_posts": x_today_posts,
            "x_month_posts": x_month_posts,
            "x_today_calls": x_today_calls,
            "total_today_eur": gemini_today_eur + x_today_eur,
            "total_month_eur": gemini_month_eur + x_month_eur,
        }

    def get_today_api_cost_eur(self) -> float:
        return float(self.get_api_costs_breakdown()["total_today_eur"])

    def get_month_api_cost_eur(self) -> float:
        return float(self.get_api_costs_breakdown()["total_month_eur"])

    def get_latest_lessons(self, limit: int = 2) -> list[dict[str, Any]]:
        rows = self.query_all(
            "SELECT review_date, summary, lessons_learned_json, mistakes_json, rating_score "
            "FROM daily_reviews ORDER BY review_date DESC, id DESC LIMIT ?",
            (limit,),
        )
        parsed: list[dict[str, Any]] = []
        for r in rows:
            try:
                lessons = json.loads(r["lessons_learned_json"])
            except Exception:
                lessons = []
            try:
                mistakes = json.loads(r["mistakes_json"])
            except Exception:
                mistakes = []
            parsed.append(
                {
                    "review_date": r["review_date"],
                    "summary": r["summary"],
                    "lessons_learned": lessons,
                    "mistakes": mistakes,
                    "rating_score": r["rating_score"],
                }
            )
        return parsed

    def close(self) -> None:
        with self._lock:
            self._conn.close()
