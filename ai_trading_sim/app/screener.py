from __future__ import annotations

from typing import Any

from app.universe import ASSET_MAP


def build_shortlist(
    snapshots: dict[str, dict[str, Any]],
    open_positions: list[dict[str, Any]],
    unseen_news_by_asset: dict[str, list[dict[str, Any]]],
    max_assets: int = 8,
    trigger_source: str = "SCHEDULED",
    asset_map: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Stage 1 Python Pre-Filter (0 EUR cost):
    Always includes all open positions plus top open-market candidates triggered by
    unseen news, Volume Ratio > 1.5, RSI < 32 / > 68, strong 1h move, MACD Cross, or Bollinger Squeeze.
    """
    active_map = asset_map if asset_map is not None else ASSET_MAP
    open_symbols = {pos["asset"] for pos in open_positions}
    shortlist: list[dict[str, Any]] = []
    candidates: list[tuple[float, dict[str, Any]]] = []

    def _pack_item(
        sym: str,
        snap: dict[str, Any],
        triggers: list[str],
        score: float,
        is_open: bool,
    ) -> dict[str, Any]:
        news_items = unseen_news_by_asset.get(sym, [])[:3]
        formatted_news: list[str] = []
        for n in news_items:
            src = str(n.get("source") or "").strip()
            title = str(n.get("title") or "").strip()
            prefix = src if src.startswith("[") else f"[{src}]"
            formatted_news.append(f"{prefix} {title}" if prefix else title)
        return {
            "asset": sym,
            "name": snap.get("name", sym),
            "asset_class": snap.get("asset_class"),
            "price_usd": snap.get("price_usd"),
            "max_leverage": snap.get("max_leverage"),
            "market_open": snap.get("market_open"),
            "earnings_blackout": bool(snap.get("earnings_blackout", False)),
            "next_earnings_at": snap.get("next_earnings_at"),
            "is_open_position": is_open,
            "triggers": triggers,
            "score": round(score, 2),
            "high_24h": snap.get("high_24h"),
            "low_24h": snap.get("low_24h"),
            "high_7d": snap.get("high_7d"),
            "low_7d": snap.get("low_7d"),
            "change_1h_pct": snap.get("change_1h_pct"),
            "change_24h_pct": snap.get("change_24h_pct"),
            "timeframes": snap.get("timeframes", {}),
            "news": formatted_news,
        }

    for sym, snap in snapshots.items():
        if sym not in active_map or not snap.get("price_usd"):
            continue

        is_open = sym in open_symbols
        market_open = bool(snap.get("market_open", False))
        if not is_open and not market_open:
            continue

        # Skip new candidate entries during earnings blackout (keep open positions monitored)
        if not is_open and snap.get("earnings_blackout"):
            continue

        tfs = snap.get("timeframes", {})
        tf_15m = tfs.get("15m") or {}
        tf_1h = tfs.get("1h") or {}

        triggers: list[str] = []
        score = 0.0

        if is_open:
            triggers.append("OFFENE_POSITION")
            if not market_open and snap.get("asset_class") in ("STOCKS", "INDICES", "COMMODITIES"):
                triggers.append("[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]")
            score += 100.0

        news_list = unseen_news_by_asset.get(sym, [])
        if news_list:
            triggers.append(f"NEUE_NEWS({len(news_list)})")
            x_tags = [
                str(n.get("source", "")).strip()
                for n in news_list
                if str(n.get("source", "")).strip().startswith("[X-SOCIAL |")
            ]
            if x_tags:
                triggers.append(x_tags[0])
            score += 3.0 + min(len(news_list), 3) * 0.25

        vol_1h = tf_1h.get("volume_ratio")
        vol_15m = tf_15m.get("volume_ratio")
        max_vol = (
            max(v for v in (vol_1h, vol_15m) if v is not None)
            if (vol_1h is not None or vol_15m is not None)
            else 0.0
        )
        if max_vol > 1.5:
            triggers.append(f"VOL_RATIO({max_vol:.2f})")
            score += 2.5 + min(max_vol - 1.5, 3.0) * 0.5

        rsi_1h = tf_1h.get("rsi_14")
        rsi_15m = tf_15m.get("rsi_14")
        rsi_hit = False
        for label, r in (("1h", rsi_1h), ("15m", rsi_15m)):
            if r is not None and (r < 32.0 or r > 68.0):
                triggers.append(f"RSI_{label}({r:.1f})")
                rsi_hit = True
        if rsi_hit:
            score += 2.0

        chg_1h = abs(float(snap.get("change_1h_pct") or 0.0))
        move_threshold = 2.0 if snap.get("asset_class") == "CRYPTO" else 1.5
        if chg_1h >= move_threshold:
            triggers.append(f"MOVE_1H({snap.get('change_1h_pct'):+.2f}%)")
            score += 2.0 + min(chg_1h - move_threshold, 5.0) * 0.4

        if tf_1h.get("bb_squeeze") or tf_15m.get("bb_squeeze"):
            triggers.append("BB_SQUEEZE")
            score += 1.8

        macd_cross_1h = tf_1h.get("macd_cross")
        macd_cross_15m = tf_15m.get("macd_cross")
        if macd_cross_1h or macd_cross_15m:
            cross_dir = macd_cross_1h or macd_cross_15m
            triggers.append(f"MACD_{cross_dir}")
            score += 1.5

        if is_open:
            shortlist.append(_pack_item(sym, snap, triggers, score, True))
        elif triggers:
            candidates.append((score, _pack_item(sym, snap, triggers, score, False)))

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    slots_left = max(0, max_assets - len(shortlist))
    shortlist.extend(item for _, item in candidates[:slots_left])

    if trigger_source == "MANUAL" and len(shortlist) < min(4, max_assets):
        included = {x["asset"] for x in shortlist}
        movers: list[tuple[float, str, dict[str, Any]]] = []
        for sym, snap in snapshots.items():
            if (
                sym in included
                or not snap.get("market_open")
                or not snap.get("price_usd")
                or snap.get("earnings_blackout")
            ):
                continue
            movers.append((abs(float(snap.get("change_1h_pct") or 0.0)), sym, snap))
        movers.sort(key=lambda t: t[0], reverse=True)
        for _, sym, snap in movers:
            if len(shortlist) >= min(4, max_assets):
                break
            shortlist.append(
                _pack_item(
                    sym,
                    snap,
                    [f"MANUELLER_CHECK({snap.get('change_1h_pct', 0.0):+.2f}%)"],
                    0.5,
                    False,
                )
            )

    return shortlist
