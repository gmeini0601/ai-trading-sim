(() => {
  "use strict";

  const THEME_STORAGE_KEY = "ai_trading_sim_theme";

  const state = {
    activeTab: "overview",
    theme: "dark",
    equityChart: null,
    classChart: null,
    detailChart: null,
    positions: [],
    trades: [],
    universe: [],
    expandedPositionIds: new Set(),
    expandedTradeIds: new Set(),
    isPaused: false,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtUsd(val, signed = false) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const num = Number(val);
    const abs = Math.abs(num).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    if (signed) {
      return `${num >= 0 ? "+" : "-"}$${abs}`;
    }
    return `${num < 0 ? "-" : ""}$${abs}`;
  }

  function fmtPrice(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const num = Number(val);
    const abs = Math.abs(num);
    const digits = abs < 1 ? 6 : abs < 10 ? 4 : 2;
    return `$${num.toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    })}`;
  }

  function fmtPct(val, signed = true) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const num = Number(val);
    const sign = signed && num > 0 ? "+" : "";
    return `${sign}${num.toFixed(2)}%`;
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return escapeHtml(iso);
    return d.toLocaleString("de-DE", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function pnlColor(val) {
    const n = Number(val || 0);
    if (n > 0) return "text-emerald-400";
    if (n < 0) return "text-rose-400";
    return "text-slate-300";
  }

  function chartPalette() {
    const isLight = state.theme === "light";
    return {
      grid: isLight ? "rgba(15, 23, 42, 0.08)" : "rgba(148, 163, 184, 0.08)",
      tick: isLight ? "#475569" : "#94a3b8",
      tooltipBg: isLight ? "#ffffff" : "#0f172a",
      tooltipBorder: isLight ? "rgba(15, 23, 42, 0.16)" : "rgba(148, 163, 184, 0.28)",
      tooltipTitle: isLight ? "#0f172a" : "#f8fafc",
      tooltipBody: isLight ? "#334155" : "#cbd5e1",
    };
  }

  function applyTheme(theme) {
    state.theme = theme === "light" ? "light" : "dark";
    const root = document.documentElement;
    if (state.theme === "light") {
      root.classList.remove("dark");
      root.classList.add("light");
    } else {
      root.classList.remove("light");
      root.classList.add("dark");
    }
    try {
      localStorage.setItem(THEME_STORAGE_KEY, state.theme);
    } catch (_) {}

    const btn = $("btn-toggle-theme");
    if (btn) {
      btn.textContent = state.theme === "light" ? "Dunkle Ansicht" : "Helle Ansicht";
    }

    const pal = chartPalette();
    for (const ch of [state.equityChart, state.classChart, state.detailChart]) {
      if (!ch) continue;
      if (ch.options.scales?.x) {
        if (ch.options.scales.x.grid) ch.options.scales.x.grid.color = pal.grid;
        if (ch.options.scales.x.ticks) ch.options.scales.x.ticks.color = pal.tick;
      }
      if (ch.options.scales?.y) {
        if (ch.options.scales.y.grid) ch.options.scales.y.grid.color = pal.grid;
        if (ch.options.scales.y.ticks) ch.options.scales.y.ticks.color = pal.tick;
      }
      if (ch.options.plugins?.tooltip) {
        ch.options.plugins.tooltip.backgroundColor = pal.tooltipBg;
        ch.options.plugins.tooltip.borderColor = pal.tooltipBorder;
        ch.options.plugins.tooltip.titleColor = pal.tooltipTitle;
        ch.options.plugins.tooltip.bodyColor = pal.tooltipBody;
      }
      ch.update("none");
    }
  }

  function showToast(msg, isError = false) {
    const el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.style.borderColor = isError ? "rgba(244,63,94,0.5)" : "rgba(16,185,129,0.45)";
    el.classList.remove("hidden");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add("hidden"), 4500);
  }

  async function apiGet(path) {
    const res = await fetch(path, { cache: "no-store" });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${res.status}`);
    }
    return res.json();
  }

  async function apiSend(path, method = "POST", body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  function renderMacroAndGuards(data) {
    const m = data.macro_regime || {};
    const sys = data.system || {};

    const regBadge = $("macro-regime-badge");
    const reg = m.regime || "NEUTRAL";
    regBadge.textContent = reg;
    regBadge.className = `status-pill ${
      reg === "RISK_ON" ? "status-ok" : reg === "RISK_OFF" ? "status-danger" : "status-neutral"
    }`;

    $("macro-vix").textContent = `VIX: ${m.vix !== null && m.vix !== undefined ? Number(m.vix).toFixed(2) : "—"}`;
    $("macro-dxy").textContent = `DXY: ${m.dxy !== null && m.dxy !== undefined ? Number(m.dxy).toFixed(2) : "—"}`;
    $("macro-fng").textContent =
      m.fear_greed_value !== null && m.fear_greed_value !== undefined
        ? `Crypto F&G: ${m.fear_greed_value} (${m.fear_greed_label || ""})`
        : "Crypto F&G: —";

    $("guard-trailing").textContent = `Trailing-Stop: ${sys.trailing_stop_enabled ? "Aktiv" : "Aus"}`;
    $("guard-cluster").textContent = `Klumpen-Limit: ${sys.max_same_class_positions || 2}`;
    const earnEl = $("guard-earnings");
    if (earnEl) {
      if (sys.spot_long_only) {
        earnEl.textContent = "Spot: 1,0x Long-Only";
      } else {
        earnEl.textContent = `Earnings-Schutz: ${sys.earnings_blackout_hours ?? 48}h`;
      }
    }
    const xGuard = $("guard-xsocial");
    if (xGuard) {
      const apiCosts = data.api_costs || {};
      const xToday = Number(apiCosts.x_today_eur || 0).toFixed(2);
      const xPosts = Number(apiCosts.x_today_posts || 0);
      if (sys.x_social_mode === "shared_cache") {
        xGuard.textContent = "X-Social: Shared-Cache (0.00 €)";
      } else if (sys.x_social_enabled) {
        xGuard.textContent = `X-Social: Aktiv (${xToday} € · ${xPosts} Posts)`;
      } else {
        xGuard.textContent = "X-Social: Aus";
      }
    }
    $("guard-ha").textContent = `HA-Sensoren: ${sys.ha_bridge_connected ? "Verbunden" : "Lokal"}`;
  }

  function renderDashboard(data) {
    const s = data.summary || {};
    const k = data.kpis || {};
    const api = data.api_costs || {};
    const sys = data.system || {};

    state.isPaused = Boolean(s.is_paused);

    const appTitle = sys.app_title || "AI Trading Sim";
    const ver = sys.version || "1.3.3";
    document.title = `${appTitle} v${ver} — KI-Paper-Trading-Dashboard`;
    if ($("app-main-title")) $("app-main-title").textContent = appTitle;
    if ($("version-badge")) $("version-badge").textContent = `v${ver}`;

    const uCount = sys.universe_count || 32;
    if ($("app-subtitle-mode")) {
      $("app-subtitle-mode").textContent = sys.spot_long_only
        ? `Coinbase Advanced Spot Engine (${uCount} Coins · 1,0x Long-Only)`
        : `Multi-Asset Paper-Trading-Engine (${uCount} Werte)`;
    }
    if ($("tab-btn-universe")) {
      $("tab-btn-universe").textContent = `${uCount} Assets, KI-Zyklen & News`;
    }
    if ($("universe-title")) {
      $("universe-title").textContent = sys.spot_long_only
        ? `Coinbase Spot-Universum (${uCount} liquide Coins)`
        : `Asset-Universum (${uCount} liquide Werte)`;
    }
    if ($("universe-subtitle")) {
      $("universe-subtitle").textContent = sys.spot_long_only
        ? "1h-Indikatoren (RSI, ATR, Vol-Ratio, MACD, Bollinger-Squeeze, EMA 20/50/200) · 24/7 Coinbase Spot & Kurschart"
        : "1h-Indikatoren (RSI, ATR, Vol-Ratio, MACD, Bollinger-Squeeze, EMA 20/50/200) · Earnings-Schutz & Kurschart";
    }
    if ($("cycles-subtitle")) {
      const cycMin = sys.cycle_interval_minutes || 20;
      $("cycles-subtitle").textContent = sys.risk_off_skip_empty
        ? `Alle ${cycMin}-Minuten-Durchläufe inkl. RISK_OFF-Sparmodus, HOLD, UPDATE_SL_TP & API-Kosten`
        : `Alle ${cycMin}-Minuten-Durchläufe inkl. HOLD, UPDATE_SL_TP, abgelehnter Regelverstöße & API-Kosten`;
    }
    if ($("history-subtitle")) {
      const feePct = (Number(sys.fee_rate ?? 0.001) * 100).toFixed(2).replace(".", ",");
      const slipPct = (Number(sys.slippage_rate ?? 0.0002) * 100).toFixed(2).replace(".", ",");
      $("history-subtitle").textContent = `Inklusive ${feePct}% Gebühr & ${slipPct}% Slippage pro Ausführung, Kurschart & KI-Begründung`;
    }
    if ($("equity-curve-subtitle")) {
      const initCapFmt = Number(s.initial_capital_usd || 10000).toLocaleString("de-DE", {
        maximumFractionDigits: 0,
      });
      $("equity-curve-subtitle").textContent =
        `Stündliche Momentaufnahmen normiert auf Startkapital ($${initCapFmt}) im Vergleich zu SPY und BTC/USDT`;
    }
    if (sys.spot_long_only && $("filter-history-side")) {
      $("filter-history-side").classList.add("hidden");
      $("filter-history-class")?.classList.add("hidden");
      $("filter-universe-class")?.classList.add("hidden");
    }

    const badge = $("status-badge");
    const pauseBtn = $("btn-toggle-pause");
    const lastCycleStatus = sys.last_cycle && sys.last_cycle.status;
    if (s.circuit_breaker_active) {
      badge.textContent = "Notbremse (-5% Tag)";
      badge.className = "status-pill status-danger";
    } else if (api.cap_reached) {
      badge.textContent = "API-Limit erreicht";
      badge.className = "status-pill status-warn";
    } else if (state.isPaused) {
      badge.textContent = "Pausiert";
      badge.className = "status-pill status-warn";
    } else if (!sys.gemini_configured) {
      badge.textContent = "API-Key fehlt";
      badge.className = "status-pill status-warn";
    } else if (sys.cycle_running) {
      badge.textContent = "KI analysiert…";
      badge.className = "status-pill status-ok";
    } else if (sys.risk_off_skip_empty && lastCycleStatus === "RISK_OFF_SKIP") {
      badge.textContent = "RISK_OFF · Cash";
      badge.className = "status-pill status-warn";
    } else {
      badge.textContent = `Aktiv (${sys.cycle_interval_minutes || 20}m)`;
      badge.className = "status-pill status-ok";
    }

    pauseBtn.dataset.paused = String(state.isPaused);
    pauseBtn.textContent = state.isPaused ? "Simulation fortsetzen" : "Simulation pausieren";

    $("sim-day-badge").textContent = `Tag ${sys.simulation_day || 1} / ${sys.simulation_days || 30}`;
    $("model-badge").textContent = `${sys.gemini_model || "Gemini Pro"} (${sys.thinking_level || "HIGH"})`;
    $("last-market-update").textContent = fmtDate(sys.last_market_update);
    $("eurusd-rate").textContent = sys.eurusd_rate ? Number(sys.eurusd_rate).toFixed(4) : "—";

    renderMacroAndGuards(data);

    const banner = $("alert-banner");
    const alerts = [];
    let isDanger = false;
    if (!sys.gemini_configured) {
      alerts.push("Kein Gemini API-Key hinterlegt. Bitte in den Add-on-Optionen (gemini_api_key) oder .env eintragen.");
    }
    if (s.circuit_breaker_active) {
      isDanger = true;
      alerts.push(`Tages-Notbremse aktiv: Tagesverlust liegt bei ${fmtPct(s.daily_pnl_pct)}. Bis 00:00 UTC werden keine neuen Positionen eröffnet.`);
    }
    if (api.cap_reached) {
      alerts.push(`Tägliches API-Kostenlimit (${Number(api.daily_limit_eur).toFixed(2)} €) erreicht. KI-Calls pausieren bis morgen.`);
    }
    if (alerts.length > 0) {
      banner.textContent = alerts.join(" | ");
      banner.className = `alert-banner mb-5 ${isDanger ? "alert-danger" : ""}`;
    } else {
      banner.className = "alert-banner mb-5 hidden";
    }

    $("kpi-equity").textContent = fmtUsd(s.total_equity_usd);
    $("kpi-cash-sub").textContent = `Cash: ${fmtUsd(s.cash_usd)} · Margin: ${fmtUsd(s.locked_margin_usd)}`;

    const totalPnlEl = $("kpi-total-pnl");
    totalPnlEl.textContent = fmtUsd(s.total_pnl_usd, true);
    totalPnlEl.className = `kpi-value mono-num ${pnlColor(s.total_pnl_usd)}`;
    $("kpi-total-pnl-sub").textContent = `${fmtPct(s.total_pnl_pct)} · Realisiert: ${fmtUsd(s.realized_pnl_cum_usd, true)}`;

    const upnlEl = $("kpi-unrealized-pnl");
    upnlEl.textContent = fmtUsd(s.unrealized_pnl_usd, true);
    upnlEl.className = `kpi-value mono-num ${pnlColor(s.unrealized_pnl_usd)}`;
    $("kpi-open-sub").textContent = `Positionen: ${s.open_positions_count || 0} / 5 · Heute: ${fmtPct(s.daily_pnl_pct)}`;

    $("kpi-win-rate").textContent = `${Number(k.win_rate_pct || 0).toFixed(1)}%`;
    $("kpi-win-sub").textContent = `${k.winning_trades || 0} Siege / ${k.losing_trades || 0} Verluste (${k.total_trades || 0} Trades)`;

    const sharpeDisplay =
      typeof k.sharpe_ratio === "number" && Number.isFinite(k.sharpe_ratio)
        ? k.sharpe_ratio.toFixed(2)
        : String(k.sharpe_ratio || "n/a (<14 Tage)");
    $("kpi-sharpe-dd").textContent = `${sharpeDisplay} / ${Number(k.max_drawdown_pct || 0).toFixed(2)}%`;

    const todayEur = Number(api.today_eur || 0);
    const monthEur = Number(api.month_eur || 0);
    const geminiToday = Number(api.gemini_today_eur || 0);
    const xTodayEur = Number(api.x_today_eur || 0);
    const xMonthEur = Number(api.x_month_eur || 0);
    const xTodayUsd = Number(api.x_today_usd || 0);
    const xTodayPosts = Number(api.x_today_posts || 0);
    const limitEur = Math.max(0.01, Number(api.daily_limit_eur || 1.5));
    $("kpi-api-cost").textContent = `${todayEur.toFixed(2)} € / ${monthEur.toFixed(2)} €`;
    $("kpi-api-sub").textContent = `Tageslimit: ${limitEur.toFixed(2)} € (${((todayEur / limitEur) * 100).toFixed(0)}%)`;
    const apiBreakdown = $("kpi-api-breakdown");
    if (apiBreakdown) {
      apiBreakdown.textContent = `Gemini: ${geminiToday.toFixed(2)} € · X-API: ${xTodayEur.toFixed(2)} € (${xTodayPosts} Posts)`;
    }
    const xNewsPill = $("x-api-cost-pill");
    if (xNewsPill) {
      xNewsPill.textContent =
        sys.x_social_mode === "shared_cache"
          ? "X-Cache: Aktiv (0.00 € · via /share)"
          : `X-API Heute: ${xTodayEur.toFixed(2)} € ($${xTodayUsd.toFixed(2)} · ${xTodayPosts} Posts) · Monat: ${xMonthEur.toFixed(2)} €`;
    }
    const pct = Math.min(100, (todayEur / limitEur) * 100);
    const bar = $("kpi-api-bar");
    bar.style.width = `${pct}%`;
    bar.className = `h-full rounded-full transition-all duration-300 ${
      pct >= 95 ? "bg-rose-500" : pct >= 70 ? "bg-amber-400" : "bg-emerald-500"
    }`;

    renderEquityCurve(data.equity_curve || []);
  }

  function renderEquityCurve(points) {
    const canvas = $("equity-chart");
    if (!canvas || typeof Chart === "undefined") return;

    const labels = points.map((p) => fmtDate(p.timestamp));
    const botData = points.map((p) => p.bot_equity_usd);
    const spyData = points.map((p) => p.spy_benchmark_usd);
    const btcData = points.map((p) => p.btc_benchmark_usd);
    const pal = chartPalette();

    if (state.equityChart) {
      state.equityChart.data.labels = labels;
      state.equityChart.data.datasets[0].data = botData;
      state.equityChart.data.datasets[1].data = spyData;
      state.equityChart.data.datasets[2].data = btcData;
      state.equityChart.update("none");
      return;
    }

    state.equityChart = new Chart(canvas, {
      type: "line",
      data: {
        labels,
        datasets: [
          {
            label: "Bot-Depot (USD)",
            data: botData,
            borderColor: "#10b981",
            backgroundColor: "rgba(16, 185, 129, 0.12)",
            borderWidth: 2.2,
            tension: 0.25,
            fill: true,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
          {
            label: "Buy & Hold SPY",
            data: spyData,
            borderColor: "#38bdf8",
            borderWidth: 1.7,
            borderDash: [4, 4],
            tension: 0.25,
            fill: false,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
          {
            label: "Buy & Hold BTC",
            data: btcData,
            borderColor: "#f59e0b",
            borderWidth: 1.7,
            borderDash: [2, 3],
            tension: 0.25,
            fill: false,
            pointRadius: 0,
            pointHoverRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: pal.tooltipBg,
            borderColor: pal.tooltipBorder,
            borderWidth: 1,
            titleColor: pal.tooltipTitle,
            bodyColor: pal.tooltipBody,
            callbacks: {
              label: (ctx) => `${ctx.dataset.label}: ${fmtUsd(ctx.parsed.y)}`,
            },
          },
        },
        scales: {
          x: {
            grid: { color: pal.grid },
            ticks: { color: pal.tick, maxTicksLimit: 8, font: { size: 11 } },
          },
          y: {
            grid: { color: pal.grid },
            ticks: {
              color: pal.tick,
              font: { size: 11 },
              callback: (v) => `$${Number(v).toLocaleString("en-US")}`,
            },
          },
        },
      },
    });
  }

  function renderPositions(positions) {
    state.positions = positions;
    const body = $("open-positions-body");
    $("open-positions-count").textContent = `${positions.length} / 5 aktiv`;

    if (!positions.length) {
      body.innerHTML = `<tr><td colspan="9" class="py-8 text-center text-slate-400">Aktuell keine offenen Positionen.</td></tr>`;
      return;
    }

    body.innerHTML = positions
      .map((p) => {
        const isOpen = state.expandedPositionIds.has(p.id);
        const sideCls = p.side === "LONG" ? "side-long" : "side-short";
        const trailBadge = p.trailing_active
          ? `<span class="status-pill status-ok ml-1 text-[10px]">TRAILING</span>`
          : "";
        return `
          <tr class="data-row">
            <td>
              <div class="font-semibold text-slate-100">${escapeHtml(p.asset)} ${trailBadge}</div>
              <div class="text-[11px] text-slate-400">${escapeHtml(p.asset_class)}</div>
            </td>
            <td><span class="side-badge ${sideCls}">${escapeHtml(p.side)}</span></td>
            <td class="mono-num text-slate-200">${fmtPrice(p.entry_price)}</td>
            <td class="mono-num font-medium text-slate-100">${fmtPrice(p.current_price)}</td>
            <td class="mono-num text-slate-200">${fmtUsd(p.margin_usd)} <span class="text-slate-400">· ${Number(p.leverage).toFixed(1)}x</span></td>
            <td class="mono-num text-xs text-slate-300">
              <div>SL: ${fmtPrice(p.stop_loss)}</div>
              <div>TP: ${fmtPrice(p.take_profit)}</div>
              <div class="text-[11px] text-slate-500">Liq: ${fmtPrice(p.liquidation_price)}</div>
            </td>
            <td class="mono-num font-semibold ${pnlColor(p.unrealized_pnl_usd)}">
              <div>${fmtUsd(p.unrealized_pnl_usd, true)}</div>
              <div class="text-[11px] font-normal">${fmtPct(p.return_on_margin_pct)}</div>
            </td>
            <td class="mono-num text-slate-300">${Number(p.confidence || 0)}%</td>
            <td class="text-right">
              <div class="inline-flex flex-wrap justify-end gap-1.5">
                <button type="button" class="btn btn-ghost btn-xs btn-chart-asset" data-asset="${escapeHtml(p.asset)}">Chart</button>
                <button type="button" class="btn btn-secondary btn-xs btn-edit-sltp" data-pos-id="${p.id}">SL/TP</button>
                <button type="button" class="btn btn-danger btn-xs btn-close-pos" data-pos-id="${p.id}" data-asset="${escapeHtml(p.asset)}">Schließen</button>
                <button type="button" class="btn btn-ghost btn-xs btn-expand-pos" data-pos-id="${p.id}">
                  ${isOpen ? "Weniger" : "KI"}
                </button>
              </div>
            </td>
          </tr>
          <tr class="reasoning-row ${isOpen ? "" : "hidden"}" data-pos-detail="${p.id}">
            <td colspan="9">
              <div class="space-y-1 text-xs leading-relaxed text-slate-300">
                <div><span class="font-semibold text-slate-100">KI-Begründung (Eröffnung ${fmtDate(p.opened_at)}):</span> ${escapeHtml(p.ai_reasoning)}</div>
                ${p.last_sl_update_reason ? `<div class="text-[11px] text-emerald-400">Letztes SL/TP-Update (${p.sl_tp_updates_count || 0}x): ${escapeHtml(p.last_sl_update_reason)}</div>` : ""}
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  function renderTrades() {
    const body = $("trades-history-body");
    const clsFilter = $("filter-history-class").value;
    const sideFilter = $("filter-history-side").value;

    const filtered = state.trades.filter((t) => {
      if (clsFilter !== "ALL" && t.asset_class !== clsFilter) return false;
      if (sideFilter !== "ALL" && t.side !== sideFilter) return false;
      return true;
    });

    if (!filtered.length) {
      body.innerHTML = `<tr><td colspan="9" class="py-8 text-center text-slate-400">Keine passenden Trades gefunden.</td></tr>`;
      return;
    }

    body.innerHTML = filtered
      .map((t) => {
        const isOpen = state.expandedTradeIds.has(t.id);
        const sideCls = t.side === "LONG" ? "side-long" : "side-short";
        const totalCosts = Number(t.fees_usd || 0) + Number(t.slippage_usd || 0);
        return `
          <tr class="data-row">
            <td class="mono-num text-xs text-slate-400">${fmtDate(t.closed_at)}</td>
            <td>
              <div class="font-semibold text-slate-100">${escapeHtml(t.asset)}</div>
              <div class="text-[11px] text-slate-400">${escapeHtml(t.asset_class)}</div>
            </td>
            <td><span class="side-badge ${sideCls}">${escapeHtml(t.side)}</span></td>
            <td class="mono-num text-xs text-slate-200">${fmtPrice(t.entry_price)} → ${fmtPrice(t.exit_price)}</td>
            <td class="mono-num text-slate-200">${fmtUsd(t.margin_usd)} <span class="text-slate-400">· ${Number(t.leverage).toFixed(1)}x</span></td>
            <td class="mono-num text-xs text-slate-400">${fmtUsd(totalCosts)}</td>
            <td class="mono-num font-semibold ${pnlColor(t.net_pnl_usd)}">
              <div>${fmtUsd(t.net_pnl_usd, true)}</div>
              <div class="text-[11px] font-normal">${fmtPct(t.return_on_margin_pct)}</div>
            </td>
            <td><span class="meta-chip text-[11px]">${escapeHtml(t.close_reason)}</span></td>
            <td class="text-right">
              <div class="inline-flex justify-end gap-1.5">
                <button type="button" class="btn btn-ghost btn-xs btn-chart-asset" data-asset="${escapeHtml(t.asset)}">Chart</button>
                <button type="button" class="btn btn-ghost btn-xs btn-expand-trade" data-trade-id="${t.id}">
                  ${isOpen ? "Weniger" : "KI"}
                </button>
              </div>
            </td>
          </tr>
          <tr class="reasoning-row ${isOpen ? "" : "hidden"}" data-trade-detail="${t.id}">
            <td colspan="9">
              <div class="space-y-1.5 text-xs leading-relaxed text-slate-300">
                <div><span class="font-semibold text-slate-100">Einstieg (${fmtDate(t.opened_at)}, Konfidenz ${t.confidence}%):</span> ${escapeHtml(t.entry_reasoning)}</div>
                ${t.exit_reasoning ? `<div><span class="font-semibold text-slate-100">Schließung (${escapeHtml(t.close_reason)}):</span> ${escapeHtml(t.exit_reasoning)}</div>` : ""}
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  function renderAnalytics(data) {
    const classes = data.by_asset_class || [];
    const sides = data.by_side || [];
    const drag = data.cost_drag || {};
    const reviews = data.daily_reviews || [];
    const spotBm = data.spot_long_benchmark || {};
    const pal = chartPalette();

    const spotCardsEl = $("spot-long-benchmark-cards");
    if (spotCardsEl) {
      const tradesCnt = Number(spotBm.trades_count || 0);
      const winsCnt = Number(spotBm.wins || 0);
      const lossesCnt = Number(spotBm.losses || 0);
      spotCardsEl.innerHTML = `
        <div class="spot-benchmark-metric">
          <div class="kpi-label">Krypto-Long Trades</div>
          <div class="mono-num mt-1 text-lg font-bold text-slate-100">${tradesCnt}</div>
          <div class="mono-num text-[11px] text-slate-400">${winsCnt}W / ${lossesCnt}L</div>
        </div>
        <div class="spot-benchmark-metric">
          <div class="kpi-label">Spot Win-Rate</div>
          <div class="mono-num mt-1 text-lg font-bold text-slate-100">${Number(spotBm.win_rate_pct || 0).toFixed(1)}%</div>
          <div class="text-[11px] text-slate-400">nach 0,80% Roundtrip</div>
        </div>
        <div class="spot-benchmark-metric">
          <div class="kpi-label">Spot Netto-PnL (1x)</div>
          <div class="mono-num mt-1 text-lg font-bold ${pnlColor(spotBm.net_pnl_usd)}">${fmtUsd(spotBm.net_pnl_usd || 0, true)}</div>
          <div class="mono-num text-[11px] text-slate-400">Mit Hebel real: ${fmtUsd(spotBm.actual_crypto_long_pnl_usd || 0, true)}</div>
        </div>
        <div class="spot-benchmark-metric">
          <div class="kpi-label">Spot Netto-Rendite</div>
          <div class="mono-num mt-1 text-lg font-bold ${pnlColor(spotBm.net_pnl_pct)}">${fmtPct(spotBm.net_pnl_pct || 0)}</div>
          <div class="text-[11px] text-slate-400">auf Startkapital</div>
        </div>
        <div class="spot-benchmark-metric">
          <div class="kpi-label">Ø Return / Trade</div>
          <div class="mono-num mt-1 text-lg font-bold ${pnlColor(spotBm.avg_return_per_trade_pct)}">${fmtPct(spotBm.avg_return_per_trade_pct || 0)}</div>
          <div class="text-[11px] text-slate-400">je Position (1,0x)</div>
        </div>
      `;
    }
    const spotMetaEl = $("spot-benchmark-meta");
    if (spotMetaEl) {
      spotMetaEl.textContent = `0,40% Order-Gebühr (0,80% RT) · ${Number(spotBm.trades_count || 0)} Trades`;
    }

    $("cost-drag-pill").textContent = `Gebühren+Slippage: ${fmtUsd(drag.total_usd || 0)}`;

    $("analytics-class-body").innerHTML = classes
      .map(
        (c) => `
      <tr class="data-row">
        <td class="font-semibold text-slate-200">${escapeHtml(c.category)}</td>
        <td class="mono-num text-slate-300">${c.trades_count}</td>
        <td class="mono-num text-slate-300">${Number(c.win_rate_pct).toFixed(1)}%</td>
        <td class="mono-num ${pnlColor(c.avg_return_pct)}">${fmtPct(c.avg_return_pct)}</td>
        <td class="mono-num font-semibold ${pnlColor(c.net_pnl_usd)}">${fmtUsd(c.net_pnl_usd, true)}</td>
      </tr>
    `
      )
      .join("");

    const canvas = $("class-chart");
    if (canvas && typeof Chart !== "undefined") {
      const labels = classes.map((c) => c.category);
      const pnls = classes.map((c) => c.net_pnl_usd);
      const colors = pnls.map((v) => (v >= 0 ? "rgba(16, 185, 129, 0.78)" : "rgba(244, 63, 94, 0.78)"));
      if (state.classChart) {
        state.classChart.data.labels = labels;
        state.classChart.data.datasets[0].data = pnls;
        state.classChart.data.datasets[0].backgroundColor = colors;
        state.classChart.update("none");
      } else {
        state.classChart = new Chart(canvas, {
          type: "bar",
          data: {
            labels,
            datasets: [
              {
                label: "Netto-PnL (USD)",
                data: pnls,
                backgroundColor: colors,
                borderRadius: 6,
              },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: {
              x: { grid: { display: false }, ticks: { color: pal.tick, font: { size: 11 } } },
              y: {
                grid: { color: pal.grid },
                ticks: { color: pal.tick, font: { size: 11 }, callback: (v) => `$${v}` },
              },
            },
          },
        });
      }
    }

    $("analytics-side-cards").innerHTML = sides
      .map(
        (s) => `
      <div class="rounded-lg border border-slate-800 bg-slate-900/60 p-3.5">
        <div class="flex items-center justify-between">
          <span class="side-badge ${s.category === "LONG" ? "side-long" : "side-short"}">${escapeHtml(s.category)}</span>
          <span class="mono-num text-xs text-slate-400">${s.trades_count} Trades</span>
        </div>
        <div class="mono-num mt-2 text-lg font-bold ${pnlColor(s.net_pnl_usd)}">${fmtUsd(s.net_pnl_usd, true)}</div>
        <div class="mono-num mt-1 text-xs text-slate-400">Win-Rate: ${Number(s.win_rate_pct).toFixed(1)}% (${s.wins}W / ${s.losses}L)</div>
      </div>
    `
      )
      .join("");

    const lessonsContainer = $("active-lessons-list");
    if (reviews.length > 0 && Array.isArray(reviews[0].lessons_learned) && reviews[0].lessons_learned.length > 0) {
      lessonsContainer.innerHTML = reviews[0].lessons_learned
        .map(
          (l) => `
        <div class="rounded-lg border border-slate-800 bg-slate-900/65 px-3 py-2 text-xs text-slate-200">
          • ${escapeHtml(l)}
        </div>
      `
        )
        .join("");
    } else {
      lessonsContainer.innerHTML = `<div class="rounded-lg border border-slate-800 bg-slate-900/50 p-3 text-slate-400">Noch keine täglichen Lessons Learned vorhanden.</div>`;
    }

    const revList = $("reviews-history-list");
    if (!reviews.length) {
      revList.innerHTML = `<div class="text-xs text-slate-400">Das erste tägliche Fehler-Review wird um 23:55 Uhr erzeugt (oder manuell über den Button oben).</div>`;
    } else {
      revList.innerHTML = reviews
        .map(
          (r) => `
        <div class="rounded-lg border border-slate-800 bg-slate-900/55 p-3.5 text-xs">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold text-slate-100">Review ${escapeHtml(r.review_date)}</span>
            <span class="meta-chip mono-num">Bewertung: ${r.rating_score || "-"}/10</span>
          </div>
          <p class="mb-2 leading-relaxed text-slate-300">${escapeHtml(r.summary)}</p>
          ${
            r.mistakes && r.mistakes.length
              ? `<div class="mb-1 text-rose-300"><span class="font-semibold">Erkannte Fehler:</span> ${escapeHtml(r.mistakes.join(" · "))}</div>`
              : ""
          }
          ${
            r.lessons_learned && r.lessons_learned.length
              ? `<div class="text-emerald-300"><span class="font-semibold">Lessons Learned:</span> ${escapeHtml(r.lessons_learned.join(" · "))}</div>`
              : ""
          }
        </div>
      `
        )
        .join("");
    }
  }

  function renderUniverse() {
    const body = $("universe-body");
    const clsFilter = $("filter-universe-class").value;
    const rows = state.universe.filter((a) => clsFilter === "ALL" || a.asset_class === clsFilter);

    body.innerHTML = rows
      .map((a) => {
        const openBadge = a.market_open
          ? `<span class="status-pill status-ok">Offen</span>`
          : `<span class="status-pill status-neutral">Geschlossen</span>`;
        const rsi = a.rsi_14_1h !== null && a.rsi_14_1h !== undefined ? Number(a.rsi_14_1h).toFixed(1) : "—";
        const rsiCls = a.rsi_14_1h > 68 ? "text-rose-400 font-semibold" : a.rsi_14_1h < 32 && a.rsi_14_1h !== null ? "text-emerald-400 font-semibold" : "text-slate-300";
        const vol = a.volume_ratio_1h !== null && a.volume_ratio_1h !== undefined ? `${Number(a.volume_ratio_1h).toFixed(2)}x` : "—";
        const volCls = a.volume_ratio_1h > 1.5 ? "text-amber-300 font-semibold" : "text-slate-300";

        const sigTags = [];
        if (a.macd_cross_1h) {
          sigTags.push(`<span class="status-pill ${a.macd_cross_1h === "BULLISH" ? "status-ok" : "status-danger"} text-[10px]">MACD ${a.macd_cross_1h}</span>`);
        } else if (a.macd_hist_1h !== null && a.macd_hist_1h !== undefined) {
          sigTags.push(`<span class="meta-chip mono-num text-[10px]">MACD ${Number(a.macd_hist_1h) >= 0 ? "+" : ""}${Number(a.macd_hist_1h).toFixed(2)}</span>`);
        }
        if (a.bb_squeeze_1h) {
          sigTags.push(`<span class="status-pill status-warn text-[10px]">BB-Squeeze</span>`);
        }
        if (a.earnings_blackout) {
          sigTags.push(`<span class="status-pill status-danger text-[10px]">Earnings-Sperre</span>`);
        }

        return `
          <tr class="data-row">
            <td>
              <div class="font-semibold text-slate-100">${escapeHtml(a.asset)}</div>
              <div class="text-[11px] text-slate-400">${escapeHtml(a.name)}</div>
            </td>
            <td class="text-slate-300">${escapeHtml(a.asset_class)} <span class="text-slate-500">(${a.max_leverage}x)</span></td>
            <td>${openBadge}</td>
            <td class="mono-num font-medium text-slate-100">${fmtPrice(a.price_usd)}</td>
            <td class="mono-num ${pnlColor(a.change_1h_pct)}">${fmtPct(a.change_1h_pct)}</td>
            <td class="mono-num ${rsiCls}">${rsi}</td>
            <td class="mono-num text-slate-300">
              <div>${fmtPrice(a.atr_14_1h)}</div>
              <div class="text-[11px] ${volCls}">${vol}</div>
            </td>
            <td><div class="flex flex-wrap gap-1">${sigTags.join("") || "—"}</div></td>
            <td class="mono-num text-[11px] text-slate-400">
              ${fmtPrice(a.ema_20_1h)} / ${fmtPrice(a.ema_50_1h)} / ${fmtPrice(a.ema_200_1h)}
            </td>
            <td class="mono-num text-slate-300">${a.news_24h || 0}</td>
            <td class="text-right">
              <button type="button" class="btn btn-ghost btn-xs btn-chart-asset" data-asset="${escapeHtml(a.asset)}">Chart</button>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  function renderCycles(cycles) {
    const el = $("cycles-list");
    if (!cycles.length) {
      el.innerHTML = `<div class="p-6 text-center text-xs text-slate-400">Noch keine KI-Zyklen protokolliert.</div>`;
      return;
    }

    el.innerHTML = cycles
      .map((c) => {
        const rejHtml =
          c.rejected_orders && c.rejected_orders.length
            ? `<div class="mt-1.5 rounded bg-rose-950/40 px-2.5 py-1.5 text-[11px] text-rose-300">
                 Abgelehnt: ${escapeHtml(c.rejected_orders.map((r) => `${r.asset} (${r.reason})`).join(" | "))}
               </div>`
            : "";
        const errHtml = c.error_message
          ? `<div class="mt-1 text-[11px] text-amber-300">${escapeHtml(c.error_message)}</div>`
          : "";
        const shortListTxt = (c.shortlist || []).map((s) => s.asset).join(", ") || "—";
        const execTxt = (c.executed_orders || []).map((e) => `${e.action}:${e.asset}`).join(", ") || "Keine";
        return `
          <div class="p-3.5 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="font-semibold text-slate-200">Zyklus #${c.id} · ${escapeHtml(c.trigger_source)}</span>
              <div class="flex items-center gap-2">
                <span class="meta-chip">${escapeHtml(c.status)}</span>
                <span class="mono-num text-slate-400">${Number(c.cost_eur || 0).toFixed(4)} €</span>
              </div>
            </div>
            <div class="mt-1 text-[11px] text-slate-400">
              ${fmtDate(c.timestamp)} · Modell: ${escapeHtml(c.model_used)} · Tokens: ${c.input_tokens}/${c.output_tokens} (+${c.thinking_tokens} Think)
            </div>
            <div class="mt-1 text-[11px] text-slate-300">Shortlist: ${escapeHtml(shortListTxt)}</div>
            <div class="mt-0.5 text-[11px] text-slate-300">Ausgeführt: ${escapeHtml(execTxt)}</div>
            ${rejHtml}
            ${errHtml}
          </div>
        `;
      })
      .join("");
  }

  function renderNews(items) {
    const el = $("news-list");
    if (!items.length) {
      el.innerHTML = `<div class="p-6 text-center text-xs text-slate-400">Noch keine Nachrichten geladen.</div>`;
      return;
    }

    el.innerHTML = items
      .map((n) => {
        const src = String(n.source || "");
        const isX = src.startsWith("[X-SOCIAL |");
        const sourceBadge = isX
          ? `<span class="x-social-badge">${escapeHtml(src)}</span>`
          : `<span class="press-news-badge">${escapeHtml(src)}</span>`;
        const rowCls = isX ? "p-3.5 text-xs x-social-row" : "p-3.5 text-xs";
        const tags = (n.matched_assets || []).slice(0, 5).map((a) => `<span class="meta-chip text-[10px]">${escapeHtml(a)}</span>`).join(" ");
        return `
          <div class="${rowCls}">
            <div class="flex items-center justify-between gap-2 text-[11px] text-slate-400">
              <span>${sourceBadge}</span>
              <span class="mono-num">${fmtDate(n.published_at || n.first_seen_at)}</span>
            </div>
            <a href="${escapeHtml(n.url || "#")}" target="_blank" rel="noopener noreferrer" class="mt-1.5 block font-medium text-slate-200 hover:text-emerald-400">
              ${escapeHtml(n.title)}
            </a>
            <div class="mt-1.5 flex flex-wrap gap-1">${tags}</div>
          </div>
        `;
      })
      .join("");
  }

  async function openChartModal(asset) {
    const modal = $("modal-chart");
    $("modal-chart-title").textContent = `Kurschart (1h): ${asset}`;
    $("modal-chart-sub").textContent = "Lade historische Kursdaten…";
    $("modal-chart-levels").innerHTML = "";
    modal.classList.remove("hidden");

    try {
      const data = await apiGet(`api/chart/${encodeURIComponent(asset).replace(/%2F/g, "/")}`);
      const bars = data.bars || [];
      $("modal-chart-sub").textContent = `${data.name || asset} (${data.asset_class || ""}) · Aktuell: ${fmtPrice(data.price_usd)} · ${bars.length} 1h-Kerzen`;

      const labels = bars.map((b) => fmtDate(b.t));
      const closes = bars.map((b) => b.c);
      const ema20 = bars.map((b) => b.ema_20);
      const ema50 = bars.map((b) => b.ema_50);
      const datasets = [
        {
          label: "Kurs (USD)",
          data: closes,
          borderColor: "#10b981",
          backgroundColor: "rgba(16, 185, 129, 0.10)",
          borderWidth: 2,
          fill: true,
          tension: 0.2,
          pointRadius: 0,
        },
        {
          label: "EMA 20",
          data: ema20,
          borderColor: "#38bdf8",
          borderWidth: 1.4,
          fill: false,
          tension: 0.2,
          pointRadius: 0,
        },
        {
          label: "EMA 50",
          data: ema50,
          borderColor: "#f59e0b",
          borderWidth: 1.4,
          fill: false,
          tension: 0.2,
          pointRadius: 0,
        },
      ];

      const levelsHtml = [];
      const refPos = data.open_position || (data.recent_trades && data.recent_trades[0]) || null;
      if (refPos && bars.length) {
        const makeLine = (label, val, color) => ({
          label,
          data: bars.map(() => val),
          borderColor: color,
          borderWidth: 1.3,
          borderDash: [5, 4],
          fill: false,
          pointRadius: 0,
        });
        if (refPos.entry_price) {
          datasets.push(makeLine(`Entry (${fmtPrice(refPos.entry_price)})`, refPos.entry_price, "#94a3b8"));
          levelsHtml.push(`<span class="meta-chip mono-num">Entry: ${fmtPrice(refPos.entry_price)}</span>`);
        }
        if (refPos.stop_loss) {
          datasets.push(makeLine(`Stop-Loss (${fmtPrice(refPos.stop_loss)})`, refPos.stop_loss, "#f43f5e"));
          levelsHtml.push(`<span class="status-pill status-danger mono-num">SL: ${fmtPrice(refPos.stop_loss)}</span>`);
        }
        if (refPos.take_profit) {
          datasets.push(makeLine(`Take-Profit (${fmtPrice(refPos.take_profit)})`, refPos.take_profit, "#10b981"));
          levelsHtml.push(`<span class="status-pill status-ok mono-num">TP: ${fmtPrice(refPos.take_profit)}</span>`);
        }
      }
      $("modal-chart-levels").innerHTML = levelsHtml.join("");

      const canvas = $("asset-detail-chart");
      const pal = chartPalette();
      if (state.detailChart) {
        state.detailChart.destroy();
      }
      state.detailChart = new Chart(canvas, {
        type: "line",
        data: { labels, datasets },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: "index", intersect: false },
          plugins: {
            legend: { labels: { color: pal.tick, font: { size: 11 } } },
            tooltip: {
              backgroundColor: pal.tooltipBg,
              borderColor: pal.tooltipBorder,
              borderWidth: 1,
              titleColor: pal.tooltipTitle,
              bodyColor: pal.tooltipBody,
            },
          },
          scales: {
            x: {
              grid: { color: pal.grid },
              ticks: { color: pal.tick, maxTicksLimit: 8, font: { size: 11 } },
            },
            y: {
              grid: { color: pal.grid },
              ticks: { color: pal.tick, font: { size: 11 } },
            },
          },
        },
      });
    } catch (err) {
      $("modal-chart-sub").textContent = `Fehler beim Laden: ${err.message}`;
    }
  }

  function openSlTpModal(posId) {
    const pos = state.positions.find((p) => p.id === posId);
    if (!pos) return;
    $("sltp-pos-id").value = String(pos.id);
    $("sltp-context").innerHTML = `
      <div><strong>${escapeHtml(pos.asset)}</strong> (${escapeHtml(pos.side)} · ${Number(pos.leverage).toFixed(1)}x)</div>
      <div class="mono-num mt-1">Aktuell: ${fmtPrice(pos.current_price)} · Entry: ${fmtPrice(pos.entry_price)} · Liq: ${fmtPrice(pos.liquidation_price)}</div>
    `;
    $("input-stop-loss").value = String(pos.stop_loss);
    $("input-take-profit").value = String(pos.take_profit);
    $("modal-sltp").classList.remove("hidden");
  }

  async function refreshAll() {
    try {
      const [dash, posData, tradeData, analyticsData, uniData, cyclesData, newsData] =
        await Promise.all([
          apiGet("api/dashboard"),
          apiGet("api/positions"),
          apiGet("api/trades?limit=250"),
          apiGet("api/analytics"),
          apiGet("api/universe"),
          apiGet("api/cycles?limit=35"),
          apiGet("api/news?limit=35"),
        ]);

      renderDashboard(dash);
      renderPositions(posData.positions || []);
      state.trades = tradeData.trades || [];
      renderTrades();
      renderAnalytics(analyticsData);
      state.universe = uniData.assets || [];
      renderUniverse();
      renderCycles(cyclesData.cycles || []);
      renderNews(newsData.news || []);
    } catch (err) {
      console.error("Dashboard Refresh Fehler:", err);
    }
  }

  function bindEvents() {
    const on = (id, event, handler) => {
      const el = $(id);
      if (el) el.addEventListener(event, handler);
    };

    on("btn-toggle-theme", "click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        state.activeTab = tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("tab-active"));
        btn.classList.add("tab-active");
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
        const target = $(`tab-${tab}`);
        if (target) target.classList.remove("hidden");
      });
    });

    on("filter-history-class", "change", renderTrades);
    on("filter-history-side", "change", renderTrades);
    on("filter-universe-class", "change", renderUniverse);

    // Global delegated click handlers for charts, SL/TP modal, manual close & reasoning toggles
    document.body.addEventListener("click", async (ev) => {
      const chartBtn = ev.target.closest(".btn-chart-asset");
      if (chartBtn) {
        openChartModal(chartBtn.dataset.asset);
        return;
      }

      const slBtn = ev.target.closest(".btn-edit-sltp");
      if (slBtn) {
        openSlTpModal(Number(slBtn.dataset.posId));
        return;
      }

      const closeBtn = ev.target.closest(".btn-close-pos");
      if (closeBtn) {
        const posId = Number(closeBtn.dataset.posId);
        const asset = closeBtn.dataset.asset;
        closeBtn.disabled = true;
        try {
          const res = await apiSend(`api/positions/${posId}/close`, "POST");
          showToast(`${asset} manuell geschlossen (${fmtUsd(res.net_pnl_usd, true)}).`);
          await refreshAll();
        } catch (err) {
          showToast(`Schließen fehlgeschlagen: ${err.message}`, true);
          closeBtn.disabled = false;
        }
        return;
      }

      const expPosBtn = ev.target.closest(".btn-expand-pos");
      if (expPosBtn) {
        const id = Number(expPosBtn.dataset.posId);
        if (state.expandedPositionIds.has(id)) state.expandedPositionIds.delete(id);
        else state.expandedPositionIds.add(id);
        const detail = document.querySelector(`[data-pos-detail="${id}"]`);
        if (detail) detail.classList.toggle("hidden");
        expPosBtn.textContent = state.expandedPositionIds.has(id) ? "Weniger" : "KI";
        return;
      }

      const expTradeBtn = ev.target.closest(".btn-expand-trade");
      if (expTradeBtn) {
        const id = Number(expTradeBtn.dataset.tradeId);
        if (state.expandedTradeIds.has(id)) state.expandedTradeIds.delete(id);
        else state.expandedTradeIds.add(id);
        const detail = document.querySelector(`[data-trade-detail="${id}"]`);
        if (detail) detail.classList.toggle("hidden");
        expTradeBtn.textContent = state.expandedTradeIds.has(id) ? "Weniger" : "KI";
      }
    });

    on("btn-close-chart-modal", "click", () => {
      const modal = $("modal-chart");
      if (modal) modal.classList.add("hidden");
    });
    on("modal-chart", "click", (ev) => {
      if (ev.target === $("modal-chart")) $("modal-chart").classList.add("hidden");
    });

    on("btn-close-sltp-modal", "click", () => {
      const modal = $("modal-sltp");
      if (modal) modal.classList.add("hidden");
    });
    on("modal-sltp", "click", (ev) => {
      if (ev.target === $("modal-sltp")) $("modal-sltp").classList.add("hidden");
    });

    on("form-sltp", "submit", async (ev) => {
      ev.preventDefault();
      const posId = Number($("sltp-pos-id").value);
      const sl = Number($("input-stop-loss").value);
      const tp = Number($("input-take-profit").value);
      try {
        const res = await apiSend(`api/positions/${posId}/sl-tp`, "PATCH", {
          stop_loss: sl,
          take_profit: tp,
        });
        $("modal-sltp").classList.add("hidden");
        showToast(`${res.asset}: SL=${fmtPrice(res.stop_loss)}, TP=${fmtPrice(res.take_profit)} gespeichert.`);
        await refreshAll();
      } catch (err) {
        showToast(`SL/TP-Fehler: ${err.message}`, true);
      }
    });

    on("btn-toggle-pause", "click", async () => {
      const endpoint = state.isPaused ? "api/control/resume" : "api/control/pause";
      try {
        const res = await apiSend(endpoint, "POST");
        showToast(res.paused ? "Simulation pausiert." : "Simulation fortgesetzt.");
        await refreshAll();
      } catch (err) {
        showToast(`Fehler: ${err.message}`, true);
      }
    });

    on("btn-run-cycle", "click", async () => {
      const btn = $("btn-run-cycle");
      if (!btn) return;
      btn.disabled = true;
      const prev = btn.textContent;
      btn.textContent = "Analysiere Märkte…";
      try {
        const res = await apiSend("api/control/run-cycle", "POST");
        if (res.message) {
          showToast(res.message);
        } else if (Array.isArray(res.executed)) {
          const actionsCnt = res.executed.filter((e) => e.action && e.action !== "HOLD").length;
          const holdCnt = res.executed.length - actionsCnt;
          showToast(`Zyklus abgeschlossen (${res.status || "OK"}): ${actionsCnt} Order(s), ${holdCnt} HOLD.`);
        } else {
          showToast(`Zyklus abgeschlossen (${res.status || "OK"}).`);
        }
        await refreshAll();
      } catch (err) {
        showToast(`Zyklus-Fehler: ${err.message}`, true);
      } finally {
        btn.disabled = false;
        btn.textContent = prev;
      }
    });

    on("btn-run-review", "click", async () => {
      const btn = $("btn-run-review");
      if (!btn) return;
      btn.disabled = true;
      try {
        const res = await apiSend("api/control/run-review", "POST");
        showToast(`Tages-Review: ${res.status || "OK"}`);
        await refreshAll();
      } catch (err) {
        showToast(`Review-Fehler: ${err.message}`, true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  function initApp() {
    let saved = "dark";
    try {
      saved = localStorage.getItem(THEME_STORAGE_KEY) || "dark";
    } catch (_) {}
    applyTheme(saved);
    bindEvents();
    refreshAll();
    setInterval(refreshAll, 15000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initApp);
  } else {
    initApp();
  }
})();
