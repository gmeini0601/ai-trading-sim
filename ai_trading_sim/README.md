# AI Trading Sim (Home Assistant Add-on & Docker)

Vollautomatisches KI-Paper-Trading-System in Python mit **10.000 USD virtuellem Startkapital** (30-Tage-Simulation), Echtzeit-Marktdaten (`ccxt` + `yfinance`), technischer Analyse (`pandas-ta`), News-Deduplizierung (SQLite WAL) und zweistufiger Entscheidungsarchitektur über die **Google Gemini API (`google-genai` SDK mit Thinking)**.

## Features

- **32 liquide Assets:** 10 Krypto-Paare (24/7 via `ccxt`), 12 US-Aktien, 2 EU-Aktien (`RHM.DE`, `SAP.DE` inkl. automatischer `EUR → USD`-Umrechnung via `EURUSD=X`), 5 Rohstoffe/Edelmetalle und 3 Indizes/Makro-ETFs (`SPY`-Benchmark, `QQQ`, `TLT`).
- **2-Stufen-KI-Pipeline + Tages-Review:**
  1. Kostenloser Python-Vorfilter (alle 20 Min.) wählt bis zu 8 Assets (offene Positionen, neue News, Volumen-Ratio > 1,5, RSI < 32 / > 68, starke 1h-Bewegung).
  2. Gemini Pro mit Thinking und striktem Structured JSON Output.
  3. Tägliches Review um 23:55 Uhr speichert 3–5 „Lessons Learned“ für den Folgetag.
- **Harte Risikoregeln (im Python-Code erzwungen):**
  - Max. 20 % des Gesamtkapitals als Margin pro Trade
  - Max. 5 gleichzeitig offene Positionen
  - Hebel-Limits: Krypto max. 3x, Aktien/Edelmetalle/Indizes max. 5x
  - Pflicht-Stop-Loss & Take-Profit (60s-Monitor prüft Live-Kurse auf SL, TP, Trailing-Stop & Liquidation)
  - 0,10 % Gebühr + 0,02 % Slippage bei Eröffnung und Schließung
  - Tages-Notbremse (Circuit Breaker) bei > 5 % Tagesverlust bis 00:00 UTC
  - Konfigurierbares API-Kostenlimit in EUR/Tag (Standard: 1,50 €/Tag)
- **Optionale X-(Twitter)-Social-Signale (`x_bearer_token`):** Kostenoptimierter 1-Request-Abruf per X API v2 (`max_results=10`, ohne `expansions=author_id`, lokale `author_id → @username`-Auflösung, `since_id`-Persistenz & SHA-256-Deduplizierung) inkl. automatischem Cache-Export nach `/share/ai_trading_sim_x_cache.json`.
- **Home Assistant Ingress Dashboard (Port 8099):** Hell/Dunkel-Weboberfläche mit Kapitalkurve (Bot vs. Buy-&-Hold `SPY` vs. `BTC`), Live-Vergleichsbox **Spot-Long-Only (1x) – Coinbase / BSDEX**, aufklappbaren KI-Begründungen, 1h-Chart-Modal sowie CSV/JSON-Export.

## Installation auf Home Assistant OS (Raspberry Pi 5)

1. Projektordner unter `/addons/ai_trading_sim/` ablegen (per `git clone` oder via `bash install_on_pi.sh`).
2. In Home Assistant: **Einstellungen → Add-ons → Add-on-Store → (⋮) Auf Updates prüfen**.
3. Das lokale Add-on **„AI Trading Sim“** installieren, unter **Konfiguration** den `gemini_api_key` hinterlegen und starten.
4. Über **Web-UI öffnen** oder die Seitenleiste (*AI Trading Sim*) aufrufen.

## Lokales Testen mit Docker Compose

```bash
cp .env.example .env
# GEMINI_API_KEY in .env eintragen
docker compose up -d --build
```

Dashboard anschließend unter `http://localhost:8099` öffnen.
