# AI Trading Sim (Home Assistant App-Repository)

Dieses Repository enthält zwei parallel nutzbare Home Assistant Add-ons / Apps (aktuell **v1.3.2**):

1. **`AI Trading Sim`** ([`ai_trading_sim/`](ai_trading_sim/README.md), Port `8099`): Vollautomatische Multi-Asset-Simulation (`10.000 USD` Startkapital, 32 Werte, Long/Short bis 3x/5x Hebel, inkl. **1x-Spot-Long-Benchmark** und optionalem X-API-Abruf mit `/share`-Cache-Export).
2. **`AI Trading Sim - Coinbase Spot`** ([`ai_trading_sim_coinbase/`](ai_trading_sim_coinbase/README.md), Port `8098`): Exakter **1:1-Zwilling für Coinbase Advanced Spot** (`1.000 USD` Startkapital, 12% Max-Margin, strikt **1,0x Long-Only**, 10 liquide Spot-Coins, `0,40%` Order-Gebühr + `0,05%` Slippage, optionaler `RISK_OFF` KI-Sparmodus & kostenloser Shared X-Cache).

## Installation in Home Assistant

1. In Home Assistant unter **Einstellungen → Apps → App-Store → (⋮) Repositories** hinzufügen:
   `https://github.com/gmeini0601/ai-trading-sim`
2. Gewünschtes Add-on (oder beide parallel) installieren, `gemini_api_key` in der Konfiguration eintragen und starten.
3. Optional in **AI Trading Sim** `x_bearer_token` hinterlegen — die gefilterten `[X-SOCIAL]`-Signale werden automatisch nach `/share/ai_trading_sim_x_cache.json` geschrieben und von **AI Trading Sim - Coinbase Spot** kostenlos mitgelesen.
