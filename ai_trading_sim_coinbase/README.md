# AI Trading Sim - Coinbase Spot (Home Assistant Add-on & Docker)

Eigenständige Home-Assistant-App als exakter **1:1-Zwilling für Coinbase Advanced Spot** mit **1.000 USD Startkapital**, striktem **1,0x Spot Long-Only Regelwerk** und optionalem **RISK_OFF KI-Sparmodus** (Standard: Aus, damit auch in Extreme-Fear-Phasen gehandelt wird).

## Coinbase-Spot-Spezifikation

- **Asset-Universum (10 liquide Coinbase-Spot-Coins, 24/7):**
  `BTC/USDT`, `ETH/USDT`, `SOL/USDT`, `XRP/USDT`, `ADA/USDT`, `LINK/USDT`, `AVAX/USDT`, `NEAR/USDT`, `SUI/USDT`, `DOT/USDT` (via `ccxt` Coinbase Public API mit Fallback auf Kraken/KuCoin/Binance).
- **Harte Risikoregeln (im Python-Code erzwungen):**
  - Startkapital-Default: **1.000,00 USD**
  - Max. Positionsgröße: **12 %** (`120 USD` bei 1.000 USD Startkapital), max. **5** Positionen gleichzeitig
  - Striktes **1,0x Spot Long-Only**: `leverage = 1.0`, alle `SELL_SHORT`-Signale oder Hebel `!= 1.0` werden hart abgewiesen
  - Realistische Coinbase-Advanced-Gebühren: **0,40 %** (`0.004`) Gebühr + **0,05 %** (`0.0005`) Slippage je Order (`0,90 %` Roundtrip)
  - Intervall: **30 Minuten** | Reasoning-Level: **MEDIUM**
- **Optionaler KI-Sparmodus bei Crash-Regime (`risk_off_skip_empty`):**
  - Im Standard deaktiviert (`risk_off_skip_empty: false`), sodass auch in längeren `RISK_OFF`- oder `Extreme Fear`-Phasen (`<= 15`) regulär analysiert und gehandelt wird.
  - Wenn explizit in der Add-on-Konfiguration aktiviert (`true`), überspringt nur der **geplante** Zyklus bei `0` offenen Positionen den Gemini-Call (`0,00 €` Kosten, `RISK_OFF_SKIP`). Manuelle Zyklen (*„Manueller Zyklus jetzt starten“*) laufen immer.
- **Kostenloser Shared X-Cache (`/share/ai_trading_sim_x_cache.json`):**
  - Bleibt `x_bearer_token` leer, liest diese Instanz automatisch die gefilterten `[X-SOCIAL | @username]`-Signale der Haupt-Instanz aus `/share/ai_trading_sim_x_cache.json` mit **0,00 €** X-API-Kosten.
- **Eigene HA-Sensoren & Port:**
  - Ingress auf Port **8098**, Sensoren unter `sensor.ai_trading_sim_coinbase_*` sowie `binary_sensor.ai_trading_sim_coinbase_notbremse` (keine Kollision mit `ai_trading_sim`).
