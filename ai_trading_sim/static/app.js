(() => {
  "use strict";

  const state = {
    activeTab: "overview",
    equityChart: null,
    classChart: null,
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
      throw new Error(`HTTP ${res.status}`);
    }
    return res.json();
  }

  async function apiPost(path) {
    const res = await fetch(path, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  function renderDashboard(data) {
    const s = data.summary || {};
    const k = data.kpis || {};
    const api = data.api_costs || {};
    const sys = data.system || {};

    state.isPaused = Boolean(s.is_paused);

    // Header badges
    const badge = $("status-badge");
    const pauseBtn = $("btn-toggle-pause");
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
    } else {
      badge.textContent = sys.cycle_running ? "KI analysiert…" : "Aktiv (20m)";
      badge.className = "status-pill status-ok";
    }

    pauseBtn.dataset.paused = String(state.isPaused);
    pauseBtn.textContent = state.isPaused ? "Simulation fortsetzen" : "Simulation pausieren";

    $("sim-day-badge").textContent = `Tag ${sys.simulation_day || 1} / ${sys.simulation_days || 30}`;
    $("model-badge").textContent = `${sys.gemini_model || "Gemini Pro"} (${sys.thinking_level || "HIGH"})`;
    $("last-market-update").textContent = fmtDate(sys.last_market_update);
    $("eurusd-rate").textContent = sys.eurusd_rate ? Number(sys.eurusd_rate).toFixed(4) : "—";

    // Banner alerts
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

    // KPI Cards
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

    $("kpi-sharpe-dd").textContent = `${Number(k.sharpe_ratio || 0).toFixed(2)} / ${Number(k.max_drawdown_pct || 0).toFixed(2)}%`;

    const todayEur = Number(api.today_eur || 0);
    const monthEur = Number(api.month_eur || 0);
    const limitEur = Math.max(0.01, Number(api.daily_limit_eur || 1.5));
    $("kpi-api-cost").textContent = `${todayEur.toFixed(2)} € / ${monthEur.toFixed(2)} €`;
    $("kpi-api-sub").textContent = `Tageslimit: ${limitEur.toFixed(2)} € (${((todayEur / limitEur) * 100).toFixed(0)}%)`;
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
            backgroundColor: "#0f172a",
            borderColor: "rgba(148,163,184,0.28)",
            borderWidth: 1,
            titleColor: "#f8fafc",
            bodyColor: "#cbd5e1",
            callbacks: {
              label: (ctx) => `${ctx.dataset.label}: ${fmtUsd(ctx.parsed.y)}`,
            },
          },
        },
        scales: {
          x: {
            grid: { color: "rgba(148, 163, 184, 0.08)" },
            ticks: { color: "#94a3b8", maxTicksLimit: 8, font: { size: 11 } },
          },
          y: {
            grid: { color: "rgba(148, 163, 184, 0.08)" },
            ticks: {
              color: "#94a3b8",
              font: { size: 11 },
              callback: (v) => `$${Number(v).toLocaleString("en-US")}`,
            },
          },
        },
      },
    });
  }

  function renderPositions(positions) {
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
        return `
          <tr class="data-row">
            <td>
              <div class="font-semibold text-slate-100">${escapeHtml(p.asset)}</div>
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
              <button type="button" class="btn btn-ghost text-xs btn-expand-pos" data-pos-id="${p.id}">
                ${isOpen ? "Ausblenden" : "Begründung"}
              </button>
            </td>
          </tr>
          <tr class="reasoning-row ${isOpen ? "" : "hidden"}" data-pos-detail="${p.id}">
            <td colspan="9">
              <div class="text-xs leading-relaxed text-slate-300">
                <span class="font-semibold text-slate-100">KI-Begründung (Eröffnung ${fmtDate(p.opened_at)}):</span>
                ${escapeHtml(p.ai_reasoning)}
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
              <button type="button" class="btn btn-ghost text-xs btn-expand-trade" data-trade-id="${t.id}">
                ${isOpen ? "Ausblenden" : "Begründung"}
              </button>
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

    // Class PnL Bar Chart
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
              x: { grid: { display: false }, ticks: { color: "#94a3b8", font: { size: 11 } } },
              y: {
                grid: { color: "rgba(148, 163, 184, 0.08)" },
                ticks: { color: "#94a3b8", font: { size: 11 }, callback: (v) => `$${v}` },
              },
            },
          },
        });
      }
    }

    // Long vs Short Cards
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

    // Active Lessons Learned (from newest review)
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

    // Review History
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
            <td class="mono-num text-slate-300">${fmtPrice(a.atr_14_1h)}</td>
            <td class="mono-num ${volCls}">${vol}</td>
            <td class="mono-num text-[11px] text-slate-400">
              ${fmtPrice(a.ema_20_1h)} / ${fmtPrice(a.ema_50_1h)} / ${fmtPrice(a.ema_200_1h)}
            </td>
            <td class="mono-num text-slate-300">${a.news_24h || 0}</td>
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
        const tags = (n.matched_assets || []).slice(0, 5).map((a) => `<span class="meta-chip text-[10px]">${escapeHtml(a)}</span>`).join(" ");
        return `
          <div class="p-3.5 text-xs">
            <div class="flex items-center justify-between gap-2 text-[11px] text-slate-400">
              <span>${escapeHtml(n.source)}</span>
              <span>${fmtDate(n.first_seen_at)}</span>
            </div>
            <a href="${escapeHtml(n.url || "#")}" target="_blank" rel="noopener noreferrer" class="mt-1 block font-medium text-slate-200 hover:text-emerald-400">
              ${escapeHtml(n.title)}
            </a>
            <div class="mt-1.5 flex flex-wrap gap-1">${tags}</div>
          </div>
        `;
      })
      .join("");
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

    $("filter-history-class").addEventListener("change", renderTrades);
    $("filter-history-side").addEventListener("change", renderTrades);
    $("filter-universe-class").addEventListener("change", renderUniverse);

    // Event delegation for expandable AI reasoning rows
    $("open-positions-body").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".btn-expand-pos");
      if (!btn) return;
      const id = Number(btn.dataset.posId);
      if (state.expandedPositionIds.has(id)) {
        state.expandedPositionIds.delete(id);
      } else {
        state.expandedPositionIds.add(id);
      }
      const detail = document.querySelector(`[data-pos-detail="${id}"]`);
      if (detail) detail.classList.toggle("hidden");
      btn.textContent = state.expandedPositionIds.has(id) ? "Ausblenden" : "Begründung";
    });

    $("trades-history-body").addEventListener("click", (ev) => {
      const btn = ev.target.closest(".btn-expand-trade");
      if (!btn) return;
      const id = Number(btn.dataset.tradeId);
      if (state.expandedTradeIds.has(id)) {
        state.expandedTradeIds.delete(id);
      } else {
        state.expandedTradeIds.add(id);
      }
      const detail = document.querySelector(`[data-trade-detail="${id}"]`);
      if (detail) detail.classList.toggle("hidden");
      btn.textContent = state.expandedTradeIds.has(id) ? "Ausblenden" : "Begründung";
    });

    $("btn-toggle-pause").addEventListener("click", async () => {
      const endpoint = state.isPaused ? "api/control/resume" : "api/control/pause";
      try {
        const res = await apiPost(endpoint);
        showToast(res.paused ? "Simulation pausiert." : "Simulation fortgesetzt.");
        await refreshAll();
      } catch (err) {
        showToast(`Fehler: ${err.message}`, true);
      }
    });

    $("btn-run-cycle").addEventListener("click", async () => {
      const btn = $("btn-run-cycle");
      btn.disabled = true;
      const prev = btn.textContent;
      btn.textContent = "Analysiere Märkte…";
      try {
        const res = await apiPost("api/control/run-cycle");
        showToast(`Zyklus abgeschlossen (${res.status || "OK"}).`);
        await refreshAll();
      } catch (err) {
        showToast(`Zyklus-Fehler: ${err.message}`, true);
      } finally {
        btn.disabled = false;
        btn.textContent = prev;
      }
    });

    $("btn-run-review").addEventListener("click", async () => {
      const btn = $("btn-run-review");
      btn.disabled = true;
      try {
        const res = await apiPost("api/control/run-review");
        showToast(`Tages-Review: ${res.status || "OK"}`);
        await refreshAll();
      } catch (err) {
        showToast(`Review-Fehler: ${err.message}`, true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    refreshAll();
    setInterval(refreshAll, 15000);
  });
})();
