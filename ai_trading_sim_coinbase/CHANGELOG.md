# Changelog

Alle wesentlichen Änderungen am Home Assistant Add-on **AI Trading Sim - Coinbase Spot** werden hier dokumentiert.

## [1.4.0] - 2026-12-14

### Geändert & Behoben
- **Umbau auf 4h-Swing & Kapitalschutz (`profile.py`, `ai_trader.py`, `config.yaml`):**
  - Entschärft Regel 8 (kein Kaufzwang bei `RISK_OFF`/`Extreme Fear`; Longs nur bei Trendbestätigung über 4h-EMA20 und Netto-CRV >= 1:2 im Zielbereich +4,5 % bis +9,0 % TP / -2,0 % bis -3,0 % SL).
  - Neue Standardwerte: `risk_off_skip_empty: true`, `cycle_interval_minutes: 60`, `daily_api_cost_limit_eur: 0.80`.
- **Harte Python-Guardrails (`trading_engine.py`):** 4x-Roundtrip-Mindest-TP-Sperre (`>= +3,60 %`), Kosten-Break-Even-Schutz (`+1,00 %`) bei KI-`UPDATE_SL_TP` und `240-Minuten`-Asset-Cooldown nach `STOP_LOSS`.
- **Daily-Review-Coach, Sharpe-Ratio & X-Social (`ai_trader.py`, `analytics.py`, `news.py`, `main.py`):**
  - Übergibt `spot_long_only` & `allowed_sides` an `run_daily_review()` (verhindert Short-Empfehlungen und schädliche Time-Stops).
  - Tägliche Sharpe-Ratio (`sqrt(365)`) erst ab `14 Tagen` (sonst `"n/a (<14 Tage)"`).
  - Fokussierte X-Accounts (`tier10k,whale_alert,lookonchain,glassnodealerts`), `[BEARISH EXCHANGE INFLOW]`-Warnung und `POST /api/control/reset`.

## [1.3.3] - 2026-12-10

### Behoben
- **Aktives Standardmodell (`gemini-3.8-flash`):** Ersetzt das veraltete Standard- & Fallback-Set (`gemini-3.1-pro-preview` / `gemini-2.5-pro` / `gemini-pro-latest`, `404 NOT_FOUND`) durch `gemini-3.8-flash` (Fallback `gemini-2.5-flash`) inkl. sofortigem Modellwechsel bei `404`, sodass auch frische Coinbase-Spot-Installationen direkt fehlerfrei traden.

## [1.3.2] - 2026-12-10

### Geändert & Behoben
- **Aktives 30-Tage-Trading auch bei `Extreme Fear` / `RISK_OFF`:**
  - Setzt `risk_off_skip_empty` standardmäßig auf `false` und macht den KI-Sparmodus als echte HA-Option (`risk_off_skip_empty` in `config.yaml`) optional zuschaltbar.
  - Verhindert `RISK_OFF_SKIP` bei manuellen Durchläufen (*„Manueller Zyklus jetzt starten“* führt immer eine volle Gemini-Analyse aus).
  - Passt den `spot_long_only`-Chef-Trader-Prompt an, sodass technisch bestätigte `1,0x` Spot-Rebounds und Ausbrüche auch bei niedrigem Fear-&-Greed-Index (`<= 15`) mit `CRV >= 1,8` nach Gebühren gehandelt werden.

## [1.3.1] - 2026-12-10

### Behoben
- Hinterlegt `gemini_api_key: ""` (an erster Stelle) und `cryptopanic_api_key: ""` explizit unter `options:` in `config.yaml`, sodass das Eingabefeld für den Google Gemini API-Key in der Home-Assistant-Konfiguration direkt sichtbar ist.

## [1.3.0] - 2026-12-10

### Hinzugefügt
- **Erstveröffentlichung des eigenständigen Add-ons `AI Trading Sim - Coinbase Spot` (`ai_trading_sim_coinbase`):**
  - 1:1 Coinbase Advanced Spot Simulation auf eigenem Ingress-Port `8098`, eigenem `/data`-Verzeichnis, `map: [share:rw]` und eigenen HA-Sensoren (`sensor.ai_trading_sim_coinbase_*`).
  - Striktes **1,0x Spot-Long-Only-Regelwerk** mit harter Python-seitiger `SELL_SHORT`-Blockade, `12%` Max-Margin (`120 USD` bei `1.000 USD` Startkapital), max. 5 offenen Positionen und realistischen **0,40 %** Coinbase-Ordergebühren + **0,05 %** Slippage.
  - Eingeschränktes 10-Coin-Spot-Universum: `BTC/USDT`, `ETH/USDT`, `SOL/USDT`, `XRP/USDT`, `ADA/USDT`, `LINK/USDT`, `AVAX/USDT`, `NEAR/USDT`, `SUI/USDT`, `DOT/USDT`.
  - **RISK_OFF-KI-Sparmodus:** Überspringt Gemini-Calls (`0,00 €` Kosten) bei `RISK_OFF` bzw. Fear & Greed `<= 15`, solange `0` Positionen offen sind.
  - **Kostenloser X-Social-Feed:** Liest bei leerem `x_bearer_token` automatisch `/share/ai_trading_sim_x_cache.json` der Haupt-Instanz mit.
