# Changelog

Alle wesentlichen Änderungen am Home Assistant Add-on **AI Trading Sim** werden hier sowie in [ai_trading_sim/CHANGELOG.md](ai_trading_sim/CHANGELOG.md) dokumentiert.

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
