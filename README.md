# AI Trading Sim (Home Assistant App-Repository)

Dieses Repository enthält das Home Assistant Add-on / App **`AI Trading Sim`** (`ai_trading_sim/`, aktuell **v1.2.0**).

## Installation in Home Assistant

1. In Home Assistant unter **Einstellungen → Apps → App-Store → (⋮) Repositories** hinzufügen:
   `https://github.com/gmeini0601/ai-trading-sim`
2. **AI Trading Sim** installieren, `gemini_api_key` in der Konfiguration eintragen und starten.
3. Optional für Smartphone-Push-Nachrichten unter `ha_notify_service` den gewünschten Dienst eintragen (z. B. `notify` oder `mobile_app_s24_ralf`) sowie optional `x_bearer_token` für gebündelte X-(Twitter)-Social-Signale hinterlegen.

Weitere Details siehe [ai_trading_sim/README.md](ai_trading_sim/README.md).
