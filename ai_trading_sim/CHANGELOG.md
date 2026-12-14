# Changelog

Alle wesentlichen Änderungen am Home Assistant Add-on **AI Trading Sim** werden in dieser Datei dokumentiert.

## [1.4.0] - 2026-12-14

### Hinzugefügt & Behoben
- **Harte Python-Guardrails (`trading_engine.py`):** 4x-Roundtrip-Mindest-TP-Sperre, Kosten-Break-Even-Schutz bei `UPDATE_SL_TP` und `240-Minuten`-Asset-Cooldown nach `STOP_LOSS`.
- **TradFi-Wochenend- & Off-Hours-Filter (`scheduler.py`, `screener.py`, `ai_trader.py`):** Markiert geschlossene `STOCKS`/`INDICES`/`COMMODITIES`-Positionen als `[MARKT GESCHLOSSEN - KEINE SL/TP-ÄNDERUNG MÖGLICH]` und verwirft `UPDATE_SL_TP` vor der Order-Ausführung.
- **Daily-Review-Coach & Sharpe-Ratio (`ai_trader.py`, `analytics.py`, `app.js`):** Profil- und Kostenkontext (`trading_profile`, `spot_long_only`, `roundtrip_cost_pct`, `allowed_sides`) im Tages-Review; tägliche Sharpe-Ratio erst ab `14 Tagen` (sonst `"n/a (<14 Tage)"`).
- **X-Social-Signalqualität & Reset (`news.py`, `main.py`, `config.yaml`):** Fokussierter Standard (`tier10k,whale_alert,lookonchain,glassnodealerts`), `[BEARISH EXCHANGE INFLOW]`-Tagging für Börsen-Einzahlungen und `POST /api/control/reset`.

## [1.3.3] - 2026-12-10

### Behoben & Geändert
- **Gemini-Modell-Standard & schneller 404-Fallback (`ai_trader.py`, `settings.py`, `config.yaml`):** Setzt `gemini_model` standardmäßig auf `gemini-3.8-flash`, ersetzt veraltete Fallbacks durch `["gemini-3.8-flash", "gemini-2.5-flash"]` und wechselt bei HTTP `404` / `NOT_FOUND` sofort auf das nächste Fallback-Modell.

## [1.3.2] - 2026-12-10

### Geändert
- **Gemeinsame Codebasis-Synchronisation & Manuell-Override (`scheduler.py`, `settings.py`, `ai_trader.py`, `app.js`):**
  - `risk_off_skip_empty` steht standardmäßig auf `false`; zudem überspringt `MANUAL` (Button *„Manueller Zyklus jetzt starten“*) den optionalen KI-Sparmodus niemals.
  - Optimierte `spot_long_only`-Regeln für Rebounds in `RISK_OFF`/`Extreme Fear` sowie saubere Anzeige/Toast-Meldungen im Dashboard.

## [1.3.1] - 2026-12-10

### Behoben
- Hinterlegt `gemini_api_key: ""`, `finnhub_api_key: ""` und `cryptopanic_api_key: ""` explizit in `options:` der `config.yaml`, sodass alle API-Key-Eingabefelder in Home Assistant direkt sichtbar sind.

## [1.3.0] - 2026-12-10

### Geändert & Hinzugefügt
- **X-API-Kostenoptimierung & gemeinsamer X-Cache (`/share/ai_trading_sim_x_cache.json`):**
  - Entfernt `expansions=author_id` und `user.fields=username` aus `/2/tweets/search/recent`, senkt `max_results` auf `10`, löst `@username` lokal über gecachte `author_id → username`-Maps (`bot_state.x_author_id_map`) auf und reduziert den Abruf-Standard auf `30` Minuten mit den fokussierten Accounts `tier10k,whale_alert,lookonchain,glassnodealerts,elonmusk,saylor,VitalikButerin,brian_armstrong` (inkl. `@glassnodealerts → BTC/ETH`).
  - Schreibt gefilterte `[X-SOCIAL]`-Signale automatisch nach `/share/ai_trading_sim_x_cache.json` (`map: [share:rw]`), damit Geschwister-Instanzen wie `AI Trading Sim - Coinbase Spot` ohne eigene X-API-Kosten mitlesen können.
- **Live-Benchmark „Spot-Long-Only (1x)“ (`spot_long_benchmark`):**
  - Normalisiert alle abgeschlossenen `CRYPTO`-`LONG`-Trades auf `1,0x` Spot-Größe (`margin_usd`) inklusive `0,40 %` Ordergebühr (`0,80 %` Roundtrip) und zeigt die Vergleichsbox im Analyse-Tab an.

## [1.2.1] - 2026-12-10

### Hinzugefügt
- **X-Bearer-Token-Kostenanzeige & HA-Sensor (`x_api_calls`):**
  - Erfasst jeden X-API-v2-Abruf exakt nach Pay-Per-Use-Tarif (`$0,005` pro neuem Post + `$0,010` pro neuem User innerhalb eines UTC-Tages inkl. 24h-Deduplizierung) in SQLite (`x_api_calls`) samt Rückberechnung (`x_cost_backfill_v121`) bereits abgerufener X-Posts.
  - Getrennte Kostenaufschlüsselung in der API-Kosten-Kachel (`Gemini` vs. `X-API`), im News-Header (`#x-api-cost-pill`) sowie in der Schutzleiste (`X-Social: Aktiv (EUR · Posts)`).
  - Neuer nativer Home-Assistant-Sensor `sensor.ai_trading_sim_x_api_kosten_heute` sowie kombiniertes Tages-Budget-Limit über Gemini + X API.

## [1.2.0] - 2026-12-10

### Hinzugefügt
- **Optionale, kostensparende X-(Twitter)-Social-Signal-Integration (X API v2):**
  - Neue Konfigurationsoptionen in `config.yaml`, Übersetzungen (`de.yaml` / `en.yaml`) und `.env.example`: `x_bearer_token`, `x_accounts` (10 voreingestellte Finanz-/Krypto-Accounts) sowie `x_poll_interval_minutes` (10–120 Min., Standard: 20).
  - Gebündelter **1-Request-Abruf** via `GET https://api.x.com/2/tweets/search/recent` (`(from:acc1 OR ...) -is:retweet -is:reply`, `max_results=20`, `expansions=author_id`, `user.fields=username`) mit Intervall-Drosselung (`x_last_poll_at`).
  - Persistentes `since_id`-Tracking (`x_last_since_id`) in `bot_state` (SQLite) zusätzlich zur bestehenden SHA-256-Deduplizierung in `seen_news`, sodass keine alten Posts doppelt abgerufen oder abgerechnet werden.
  - Asset-Zuordnung über bestehende `universe.py`-Keywords, `$TICKER`-Cashtags und direkte Account-Mappings (`@elonmusk` → `DOGE/USDT, BTC/USDT, TSLA`; `@saylor` → `BTC/USDT, MSTR`; `@VitalikButerin` → `ETH/USDT`; `@brian_armstrong` → `COIN`).
  - Eindeutige Kennzeichnung mit `[X-SOCIAL | @username]` im News-Feed, im Screener und im KI-Prompt.
  - Feste Sicherheitsregel im Chef-Trader-Prompt & 23:55-Tages-Review: X-Signale dürfen niemals allein ohne technische Bestätigung einen neuen Trade auslösen, dienen aber als Katalysator oder Frühwarnsignal; das tägliche Review wertet Trefferquote vs. Fehlsignale aus.
  - Visuelle Hervorhebung von `[X-SOCIAL | @username]` im Dashboard (Dark & Light Mode) sowie Status-Chip `X-Social` in der Schutzleiste.
  - Unit-Tests für `[X-SOCIAL]`-Tagging, Account-/Keyword-Mapping, Intervall-Drosselung und `since_id`-Persistenz (`tests/test_system.py`).

## [1.1.2] - 2026-12-10

### Geändert & Behoben
- **Modellgenaue Gemini API-Kostenberechnung:** Berechnet Input-, Cached-Input-, Output- und Thinking-Tokens exakt nach dem jeweiligen Modelltarif (`gemini-3.8-flash`, `gemini-4-hydrogen`, `gemini-3.1-pro-preview`, `Flash-Lite` usw.) inkl. einmaliger Rückrechnung älterer `ai_cycles`-Einträge (`cost_recalc_v112`).

## [1.1.1] - 2026-12-10

### Behoben
- **Light/Dark-Theme-Umschaltung im HA Ingress:** Versionierte Asset-URLs (`?v=...`) und `Cache-Control: no-cache, must-revalidate` für `/static/*` verhindern veraltetes Browser-Caching im Ingress-`<iframe>`; Event-Registrierung in `app.js` gehärtet.

## [1.1.0] - 2026-12-10

### Hinzugefügt
- Native Home Assistant Sensoren (`sensor.ai_trading_sim_*`, `binary_sensor.ai_trading_sim_notbremse`) und Smartphone-Push-Alerts (`notify.*`).
- Dynamischer Break-Even (`+1,5x ATR`) & ATR-Trailing-Stop (`+2,2x ATR`) sowie KI-Aktion `UPDATE_SL_TP` mit Anti-Widening-Schutz.
- Makro-Regime-Filter (`^VIX`, `DX-Y.NYB`, Crypto Fear & Greed), `MACD (12,26,9)` und `Bollinger-Band-Squeeze (20,2)`.
- Klumpenrisiko-Limit (`max_same_class_positions: 2`) und `48h`-Earnings-Blackout.
- Manuelle Positions-Steuerung im Dashboard (Schließen, SL/TP-Editor, 1h-Kurschart-Modal) und Hell-/Dunkel-Umschalter.

## [1.0.0] - 2026-12-09

### Hinzugefügt
- Initiales Release der KI-Paper-Trading-Simulation (`10.000 USD` Startkapital, 32 liquide Assets, 2-Stufen-Gemini-Pro-Pipeline, 23:55-Tages-Review, SQLite WAL, FastAPI Ingress Dashboard).
