# Changelog

Alle wesentlichen Änderungen am Home Assistant Add-on **AI Trading Sim - Coinbase Spot** werden hier dokumentiert.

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
