# Changelog

Alle wesentlichen Änderungen an den Home Assistant Add-ons **AI Trading Sim** (`ai_trading_sim/`) und **AI Trading Sim - Coinbase Spot** (`ai_trading_sim_coinbase/`) werden hier dokumentiert.

## [1.4.0] - 2026-12-14
- **Harte Python-Guardrails (`trading_engine.py`):**
  - **4x-Roundtrip-Mindest-TP-Sperre:** Neue `BUY_LONG`/`SELL_SHORT`-Orders mit Brutto-TP-Distanz `< 4 * 2 * (fee_rate + slippage_rate)` (z. B. `< +3,60 %` bei Coinbase Spot) werden hart abgelehnt.
  - **Kosten-Break-Even-Schutz bei `UPDATE_SL_TP`:** Verhindert das Nachziehen des Stop-Loss durch die KI zwischen Initial-SL und Netto-Break-Even (`entry_price * (1 +/- (2*(fee+slip)+0.001))`).
  - **4-Stunden-Cooldown nach `STOP_LOSS`:** Speichert je Symbol den letzten `STOP_LOSS`-Zeitstempel in `bot_state` und blockiert Re-Entries auf demselben Asset für `240 Min.`.
- **TradFi-Wochenend- & Off-Hours-Filter (`scheduler.py`, `screener.py`, `ai_trader.py`):** Geschlossene `STOCKS`/`INDICES`/`COMMODITIES`-Positionen werden im KI-Prompt klar mit `[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]` markiert und `UPDATE_SL_TP`-Aufrufe bei geschlossenem Markt vor Ausführung verworfen.
- **Coinbase-Spot 4h-Swing & Kapitalschutz (`profile.py`, `ai_trader.py`, `config.yaml`):** Entschärft Regel 8 (kein Kaufzwang bei `RISK_OFF`/`Extreme Fear`; 4h-EMA20/1h-Trendbestätigung & Netto-CRV >= 1:2 im Zielbereich +4,5 % bis +9,0 % TP / -2,0 % bis -3,0 % SL) und setzt Coinbase-Defaults auf `risk_off_skip_empty: true`, `cycle_interval_minutes: 60`, `daily_api_cost_limit_eur: 0.80`.
- **Daily-Review-Coach & Sharpe-Ratio (`ai_trader.py`, `analytics.py`, `app.js`):** Übergibt `trading_profile`, `spot_long_only`, `roundtrip_cost_pct` und `allowed_sides` an `run_daily_review()` (verbietet Short-Vorschläge bei Spot-Long-Only sowie erfundene Time-Stops). Die Sharpe-Ratio wird erst ab mindestens `14 Tagen` auf Basis täglicher Renditen (`sqrt(365)` bzw. `sqrt(252)`) berechnet und darunter als `"n/a (<14 Tage)"` angezeigt.
- **X-Social-Rauschen & Simulation-Reset (`news.py`, `main.py`, `config.yaml`):** Reduziert Standard-Accounts auf `"tier10k,whale_alert,lookonchain,glassnodealerts"`, markiert Börsen-Einzahlungen von `@whale_alert` als `[BEARISH EXCHANGE INFLOW]` und ergänzt `POST /api/control/reset`.

## [1.3.3] - 2026-12-10
- **Aktiver Gemini-Modell-Standard & Fallback (`gemini-3.8-flash`):** Stellt den Standard in `config.yaml`, `settings.py`, `.env.example` und der Fallback-Kette in `ai_trader.py` auf `gemini-3.8-flash` (mit Sekundär-Fallback `gemini-2.5-flash`) um und bricht bei `404`/`NOT_FOUND` sofort zum nächsten Modell durch, sodass veraltete Modell-IDs (`gemini-3.1-pro-preview`, `gemini-2.5-pro`, `gemini-pro-latest`) keine Zyklen mehr blockieren.

## [1.3.2] - 2026-12-10
- **Aktives Trading auch bei `Extreme Fear` / `RISK_OFF` (`risk_off_skip_empty: false`):** Deaktiviert den automatischen KI-Sparmodus im Standard (`risk_off_skip_empty` ist jetzt opt-in in `config.yaml`, Standard `false`), damit die 30-Tage-Coinbase-Spot-Simulation auch in anhaltenden `Extreme Fear`-Phasen (`Fear & Greed <= 15`) regulär analysiert und handelt.
- **Manuelle Zyklen überspringen nie mehr:** Selbst bei explizit aktiviertem KI-Sparmodus löst der Button *„Manueller Zyklus jetzt starten“* (`MANUAL`) ab sofort immer eine vollständige KI-Analyse aus (nur geplante Zyklen nutzen das opt-in Cash-Gate).
- **Spot-Prompt-Optimierung:** Schärft die `spot_long_only`-Regeln in `ai_trader.py` auf `CRV >= 1,8` nach Gebühren und selektives `1,0x` Spot-Rebound- & Ausbruchs-Trading in `RISK_OFF`-/`Extreme Fear`-Märkten (mit engem Stop-Loss statt Dauer-`HOLD`).

## [1.3.1] - 2026-12-10
- **Konfiguration UI-Fix (`gemini_api_key`):** Hinterlegt `gemini_api_key: ""` (sowie `cryptopanic_api_key` / `finnhub_api_key`) explizit an erster Stelle in `options:` beider `config.yaml`-Dateien, sodass das Eingabefeld für den Google Gemini API-Key in Home Assistant immer sofort sichtbar angezeigt wird (ohne den Toggle „Nicht verwendete optionale Optionen“).

## [1.3.0] - 2026-12-10
- **X-API-Kostenoptimierung & gemeinsamer `/share`-Cache (`map: [share:rw]`):** `GET /2/tweets/search/recent` ohne `expansions=author_id` (`user_reads = 0` pro Suchlauf), `max_results=10`, lokale `author_id → @username` Map (`bot_state.x_author_id_map` + einmaliger `/2/users/by`-Bootstrap), fokussierte Standard-Accounts (`tier10k,whale_alert,lookonchain,glassnodealerts,elonmusk,saylor,VitalikButerin,brian_armstrong`), 30-Min.-Intervall und Atom-Export nach `/share/ai_trading_sim_x_cache.json`.
- **1x-Spot-Long-Only Live-Benchmark (`spot_long_benchmark`):** Berechnet in der Analyse aller abgeschlossenen `CRYPTO`-`LONG`-Trades den auf `1,0x` Spot (`margin_usd`) normalisierten Netto-PnL inkl. `0,40%` Spot-Gebühr pro Order (`0,80%` Roundtrip) mit eigener Vergleichsbox im Tab „Analyse & KI-Reviews“.
- **Zweites eigenständiges Add-on `AI Trading Sim - Coinbase Spot` (`ai_trading_sim_coinbase/`):** Parallele 1:1 Coinbase-Advanced-Spot-Instanz (Port `8098`, `1.000 USD`, 12% Max-Margin, strikt `1,0x Long-Only` inkl. harter Short-Blockade, 10 Spot-Coins inkl. `SUI/USDT` & `DOT/USDT`, `0,40%` Gebühr + `0,05%` Slippage, `MEDIUM` Thinking, 30-Min.-Intervall, `RISK_OFF` KI-Sparmodus bei 0 Positionen & kostenloses Mitlesen von `/share/ai_trading_sim_x_cache.json`).

## [1.2.1] - 2026-12-10
- **X-API-v2-Kostenanzeige & -Tracking:** Erfasst X-Bearer-Token-Abrufe nach Pay-Per-Use (`$0,005`/Post + `$0,010`/User innerhalb 24h UTC) in `x_api_calls`, zeigt `Gemini` vs. `X-API` im Dashboard sowie `sensor.ai_trading_sim_x_api_kosten_heute` in Home Assistant und bezieht X-Kosten ins Tageslimit ein.

## [1.2.0] - 2026-12-10
- **Optionale X-(Twitter)-Social-Signal-Integration (`x_bearer_token`, `x_accounts`, `x_poll_interval_minutes`):**
  - Kostensparender 1-Request-Batch via X API v2 (`/2/tweets/search/recent`) mit `(from:acc1 OR ...) -is:retweet -is:reply`, `max_results=20`, persistentem `since_id` (`bot_state.x_last_since_id`) und SHA-256-Deduplizierung (`seen_news`).
  - Keyword-, `$TICKER`- und direkte Account-Zuordnung (`@elonmusk`, `@saylor`, `@VitalikButerin`, `@brian_armstrong`) mit eindeutiger `[X-SOCIAL | @username]`-Kennzeichnung in Feed, Screener, Chef-Trader-Prompt, 23:55-Tages-Review und Dashboard.

## [1.1.2] - 2026-12-10
- Modellgenaue Gemini-API-Kostenberechnung (`Flash`, `Hydrogen`, `Pro`, `Flash-Lite` + Cached-Input) inkl. Rückrechnung bestehender Zyklen.

## [1.1.1] - 2026-12-10
- Cache-Busting und `Cache-Control`-Header für `/static/*` zur zuverlässigen Hell-/Dunkel-Umschaltung in Home Assistant Ingress.

## [1.1.0] - 2026-12-10
- Native HA-Sensoren & Push-Benachrichtigungen, Break-Even & ATR-Trailing-Stop, Makro-Regime-Filter, MACD/Bollinger-Squeeze, Klumpenrisiko- & Earnings-Schutz, interaktive Positions-/Chart-Modals und Light/Dark-Theme.

## [1.0.0] - 2026-12-09
- Erstveröffentlichung der vollautomatischen 30-Tage-KI-Paper-Trading-Simulation.
