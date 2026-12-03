(() => {
  "use strict";

  const PALETTE = [
    "#38bdf8", // cyan
    "#10b981", // emerald
    "#f59e0b", // amber
    "#c084fc", // purple
    "#fb7185", // rose
    "#2dd4bf", // teal
    "#60a5fa", // blue
    "#facc15", // yellow
  ];

  const STRATEGY_LABELS = {
    buy_hold: "买入持有 (buy_hold)",
    sma_cross: "均线交叉 (sma_cross)",
    cash: "空仓基准 (cash)",
    donchian_breakout: "唐奇安突破 (donchian)",
    ema_trend: "EMA 趋势 (ema_trend)",
    rsi_reversion: "RSI 超卖反转 (rsi_rev)",
    llm_signal: "LLM 信号 (llm_signal)",
  };

  const state = {
    runs: [],
    currentRunId: null,
    summary: null,
    seriesData: null,
    candlesData: null,
    orders: [],
    events: [],
    modelCalls: { available: false, items: [] },
    ledger: { total: 0, limit: 100, offset: 0, items: [] },
    selectedStrategy: "",
    activeTab: "orders",
    equityMode: "pct", // 'pct' | 'equity'
    hiddenStrategies: new Set(),
    showFills: true,
    showIntents: false,
    rangeDays: 0,
    colorMap: new Map(),
    refreshTimer: null,
    selectedOrderId: null,
  };

  const charts = {
    equity: null,
    drawdown: null,
    candle: null,
    candleSeries: null,
    equityLines: new Map(),
    drawdownLines: new Map(),
    syncing: false,
  };

  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function colorFor(strategy) {
    if (!state.colorMap.has(strategy)) {
      const idx = state.colorMap.size % PALETTE.length;
      state.colorMap.set(strategy, PALETTE[idx]);
    }
    return state.colorMap.get(strategy);
  }

  function labelFor(strategy) {
    return STRATEGY_LABELS[strategy] || strategy;
  }

  function fmtNum(val, digits = 2, signed = false) {
    if (val === null || val === undefined || val === "") return "—";
    const n = Number(val);
    if (!Number.isFinite(n)) return esc(val);
    const sign = signed && n > 0 ? "+" : "";
    return sign + n.toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtPct(val, digits = 2, signed = true) {
    if (val === null || val === undefined || val === "") return "—";
    const n = Number(val);
    if (!Number.isFinite(n)) return "—";
    const sign = signed && n > 0 ? "+" : "";
    return `${sign}${n.toFixed(digits)}%`;
  }

  function fmtTimeCN(epochSec) {
    if (!epochSec && epochSec !== 0) return "—";
    const d = new Date(Number(epochSec) * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    // Render UTC+8 explicitly so charts and tables agree
    const cn = new Date(d.getTime() + 8 * 3600 * 1000);
    return `${cn.getUTCFullYear()}-${pad(cn.getUTCMonth() + 1)}-${pad(cn.getUTCDate())} ${pad(cn.getUTCHours())}:${pad(cn.getUTCMinutes())}`;
  }

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  async function apiGet(url) {
    const resp = await fetch(url, { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  async function apiPost(url, payload) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  function chartBaseOptions(height) {
    return {
      height,
      layout: {
        background: { color: "#111822" },
        textColor: "#8b9bb0",
        fontFamily: 'ui-monospace, "SF Mono", Menlo, monospace',
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "rgba(148, 163, 184, 0.08)" },
        horzLines: { color: "rgba(148, 163, 184, 0.08)" },
      },
      rightPriceScale: {
        borderColor: "rgba(148, 163, 184, 0.16)",
      },
      timeScale: {
        borderColor: "rgba(148, 163, 184, 0.16)",
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: {
        vertLine: { color: "rgba(56, 189, 248, 0.35)", labelBackgroundColor: "#1e293b" },
        horzLine: { color: "rgba(56, 189, 248, 0.35)", labelBackgroundColor: "#1e293b" },
      },
      localization: {
        timeFormatter: (ts) => fmtTimeCN(ts),
      },
    };
  }

  function initCharts() {
    if (!window.LightweightCharts) {
      toast("图表库加载失败");
      return;
    }
    const LWC = window.LightweightCharts;
    const eqEl = $("equity-chart");
    const ddEl = $("drawdown-chart");
    const caEl = $("candle-chart");

    charts.equity = LWC.createChart(eqEl, chartBaseOptions(290));
    charts.drawdown = LWC.createChart(ddEl, chartBaseOptions(150));
    charts.candle = LWC.createChart(caEl, chartBaseOptions(390));
    charts.candleSeries = charts.candle.addCandlestickSeries({
      upColor: "#10b981",
      downColor: "#ef4444",
      borderUpColor: "#10b981",
      borderDownColor: "#ef4444",
      wickUpColor: "#10b981",
      wickDownColor: "#ef4444",
    });

    // Synchronize time scales between equity and drawdown charts
    charts.equity.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (charts.syncing || !range) return;
      charts.syncing = true;
      charts.drawdown.timeScale().setVisibleLogicalRange(range);
      charts.syncing = false;
    });
    charts.drawdown.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (charts.syncing || !range) return;
      charts.syncing = true;
      charts.equity.timeScale().setVisibleLogicalRange(range);
      charts.syncing = false;
    });

    // Candle hover inspector
    charts.candle.subscribeCrosshairMove((param) => {
      if (!param || !param.time || !charts.candleSeries) return;
      const bar = param.seriesData.get(charts.candleSeries);
      if (!bar) return;
      const t = Number(param.time);
      const markersAtT = (state.candlesData?.markers || []).filter(
        (m) =>
          m.time === t &&
          (!state.selectedStrategy || m.strategy === state.selectedStrategy) &&
          ((m.kind === "fill" && state.showFills) || (m.kind === "intent" && state.showIntents))
      );
      let extra = "";
      if (markersAtT.length > 0) {
        const desc = markersAtT
          .map((m) => `${m.strategy} ${m.kind === "fill" ? "成交" : "意图"} ${m.side} ${m.qty}${m.price ? " @" + m.price : ""}`)
          .join(" | ");
        extra = `<span class="badge badge-warn">${esc(desc)}</span>`;
      }
      $("candle-inspector").innerHTML = `
        <span>时刻 <strong>${esc(fmtTimeCN(t))}</strong></span>
        <span>O <strong>${fmtNum(bar.open, 4)}</strong></span>
        <span>H <strong>${fmtNum(bar.high, 4)}</strong></span>
        <span>L <strong>${fmtNum(bar.low, 4)}</strong></span>
        <span>C <strong>${fmtNum(bar.close, 4)}</strong></span>
        ${extra}
      `;
    });

    const resize = () => {
      if (charts.equity) charts.equity.applyOptions({ width: eqEl.clientWidth });
      if (charts.drawdown) charts.drawdown.applyOptions({ width: ddEl.clientWidth });
      if (charts.candle) charts.candle.applyOptions({ width: caEl.clientWidth });
    };
    window.addEventListener("resize", resize);
    resize();
  }

  function renderTopbarStatus(summary) {
    const killed = Boolean(summary.kill_switch);
    $("kill-banner").classList.toggle("hidden", !killed);
    const killBtn = $("kill-btn");
    killBtn.className = killed ? "btn btn-kill-active" : "btn btn-kill-safe";
    killBtn.textContent = killed ? "已触发急停 · 点击解除" : "全局急停";

    const run = summary.run;
    const mode = String(run.execution_mode || run.run_mode || "replay").toUpperCase();
    const badge = $("mode-badge");
    badge.textContent = mode;
    badge.className =
      mode === "SHADOW"
        ? "badge badge-shadow"
        : "badge badge-neutral";
    $("symbol-badge").textContent = `${run.symbol} · ${Math.round(run.period_seconds / 60)}m`;

    const hb = summary.heartbeat;
    const dot = $("heartbeat-dot");
    const txt = $("heartbeat-text");
    if (hb) {
      const ok = hb.status === "RUNNING";
      dot.className = ok ? "status-dot" : hb.status === "KILLED" ? "status-dot danger" : "status-dot warn";
      txt.textContent = `守护 ${hb.status} · 同步 ${fmtTimeCN(hb.last_sync_at)}`;
    } else {
      dot.className = killed ? "status-dot danger" : "status-dot";
      txt.textContent = `Schema ${summary.schema_level} · ${mode === "REPLAY" ? "离线回放库" : "就绪"}`;
    }
  }

  function renderKPIs(summary) {
    const board = summary.leaderboard || [];
    const leader = board[0];
    const bh = board.find((r) => r.strategy === "buy_hold");

    if (leader) {
      const net = Number(leader.net_pct);
      $("kpi-leader-val").innerHTML = `<span class="${net >= 0 ? "pos" : "neg"}">${fmtPct(leader.net_pct)}</span>`;
      $("kpi-leader-meta").textContent = `${labelFor(leader.strategy)} · 净值 ${fmtNum(leader.equity)} USD · MDD ${fmtPct(leader.mdd_pct, 2, false)}`;
    } else {
      $("kpi-leader-val").textContent = "—";
      $("kpi-leader-meta").textContent = "暂无策略数据";
    }

    if (bh) {
      const net = Number(bh.net_pct);
      $("kpi-bh-val").innerHTML = `<span class="${net >= 0 ? "pos" : "neg"}">${fmtPct(bh.net_pct)}</span>`;
      $("kpi-bh-meta").textContent = `期末 ${fmtNum(bh.equity)} USD · MDD ${fmtPct(bh.mdd_pct, 2, false)} · 费用 ${fmtNum(bh.fees)}`;
    } else {
      $("kpi-bh-val").textContent = "—";
      $("kpi-bh-meta").textContent = "本批未包含 buy_hold 基准";
    }

    const enabledCount = board.filter((r) => r.enabled).length;
    const frozenCount = board.filter((r) => r.day_frozen || r.drawdown_frozen).length;
    $("kpi-activity-val").textContent = `${enabledCount}/${board.length} 策略 · ${summary.counts.fills} 成交`;
    $("kpi-activity-meta").textContent = `熔断策略 ${frozenCount} 个 · 风控/系统事件 ${summary.counts.events} 条`;

    const missingTotal = board.reduce((acc, r) => acc + (Number(r.missing_marks) || 0), 0);
    const totalDecisions = board.reduce((acc, r) => acc + (Number(r.decisions) || 0), 0);
    $("kpi-health-val").textContent = missingTotal === 0 ? "100% 完整" : `缺值 ${missingTotal}`;
    $("kpi-health-meta").textContent = `累计决策 ${totalDecisions.toLocaleString()} 次 · 模型日志 ${summary.counts.model_calls} 条`;

    $("cnt-orders").textContent = String(summary.counts.fills);
    $("cnt-models").textContent = String(summary.counts.model_calls);
    $("cnt-events").textContent = String(summary.counts.events);
  }

  function renderLeaderboard(summary) {
    const tbody = $("leaderboard-body");
    const board = summary.leaderboard || [];
    if (!board.length) {
      tbody.innerHTML = '<tr><td colspan="12" class="empty-cell">当前批次没有策略记录</td></tr>';
      return;
    }

    tbody.innerHTML = board
      .map((r) => {
        const col = colorFor(r.strategy);
        const net = Number(r.net_pct);
        const pnl = Number(r.pnl);
        const vs = r.vs_hold_pp !== null ? Number(r.vs_hold_pp) : null;
        const selected = state.selectedStrategy === r.strategy;
        const statusBadges = [];
        if (summary.kill_switch) statusBadges.push('<span class="badge badge-danger">急停</span>');
        if (r.drawdown_frozen) statusBadges.push('<span class="badge badge-danger">回撤熔断</span>');
        if (r.day_frozen) statusBadges.push('<span class="badge badge-warn">日损熔断</span>');
        if (!r.enabled) statusBadges.push('<span class="badge badge-neutral">已暂停</span>');
        if (!statusBadges.length) statusBadges.push('<span class="badge badge-ok">正常</span>');

        const rtText = r.round_trips > 0 ? `${r.round_trips} / ${fmtPct(r.win_pct, 1, false)}` : "0 / —";
        return `
          <tr class="clickable ${selected ? "row-selected" : ""}" data-strategy="${esc(r.strategy)}">
            <td class="num">#${r.rank}</td>
            <td>
              <span class="strat-cell">
                <span class="swatch" style="background:${col}"></span>
                ${esc(labelFor(r.strategy))}
              </span>
            </td>
            <td>${statusBadges.join(" ")}</td>
            <td class="num ${net >= 0 ? "pos" : "neg"}">${fmtPct(r.net_pct)}</td>
            <td class="num ${vs !== null ? (vs >= 0 ? "pos" : "neg") : ""}">${vs !== null ? fmtNum(vs, 2, true) + "pp" : "—"}</td>
            <td class="num ${pnl >= 0 ? "pos" : "neg"}">${fmtNum(r.pnl, 2, true)}</td>
            <td class="num">${fmtNum(r.equity, 2)}</td>
            <td class="num neg">${fmtPct(r.mdd_pct, 2, false)}</td>
            <td class="num">${rtText}</td>
            <td class="num">${fmtNum(r.fees, 2)}</td>
            <td class="num">${fmtNum(r.qty, 4)}</td>
            <td class="center" data-no-select="1">
              <label class="switch" title="暂停或恢复该策略（写入 strategy_controls）">
                <input type="checkbox" class="strat-toggle" data-strategy="${esc(r.strategy)}" ${r.enabled ? "checked" : ""} />
                <span class="slider"></span>
              </label>
            </td>
          </tr>
        `;
      })
      .join("");

    // Bind row click & strategy switch
    tbody.querySelectorAll("tr[data-strategy]").forEach((tr) => {
      tr.addEventListener("click", (e) => {
        if (e.target.closest('[data-no-select="1"]')) return;
        const name = tr.dataset.strategy;
        setStrategyFilter(state.selectedStrategy === name ? "" : name);
      });
    });

    tbody.querySelectorAll(".strat-toggle").forEach((input) => {
      input.addEventListener("change", async (e) => {
        const strat = input.dataset.strategy;
        const enabled = input.checked;
        input.disabled = true;
        try {
          await apiPost("/api/controls/strategy", {
            run_id: state.currentRunId,
            strategy: strat,
            enabled,
          });
          toast(`策略 ${strat} 已${enabled ? "恢复启用" : "暂停"}`);
          await loadRun(state.currentRunId);
        } catch (err) {
          input.checked = !enabled;
          toast(`操作失败：${err.message}`);
        } finally {
          input.disabled = false;
        }
      });
    });
  }

  function renderSeriesCharts() {
    if (!charts.equity || !charts.drawdown || !state.seriesData) return;

    // Clear existing series
    for (const s of charts.equityLines.values()) charts.equity.removeSeries(s);
    for (const s of charts.drawdownLines.values()) charts.drawdown.removeSeries(s);
    charts.equityLines.clear();
    charts.drawdownLines.clear();

    const entries = Object.entries(state.seriesData.series || {});
    const legend = $("series-legend");
    legend.innerHTML = entries
      .map(([name]) => {
        const off = state.hiddenStrategies.has(name);
        return `
          <button type="button" class="legend-chip ${off ? "off" : ""}" data-legend="${esc(name)}">
            <span class="swatch" style="background:${colorFor(name)}"></span>
            <span>${esc(labelFor(name))}</span>
          </button>
        `;
      })
      .join("");

    legend.querySelectorAll("[data-legend]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const name = btn.dataset.legend;
        if (state.hiddenStrategies.has(name)) state.hiddenStrategies.delete(name);
        else state.hiddenStrategies.add(name);
        renderSeriesCharts();
      });
    });

    for (const [name, points] of entries) {
      if (state.hiddenStrategies.has(name)) continue;
      const col = colorFor(name);
      const eqSeries = charts.equity.addLineSeries({
        color: col,
        lineWidth: name === state.selectedStrategy ? 3 : 2,
        title: name,
        priceFormat:
          state.equityMode === "pct"
            ? { type: "custom", formatter: (p) => `${p >= 0 ? "+" : ""}${p.toFixed(2)}%` }
            : { type: "price", precision: 2, minMove: 0.01 },
      });
      eqSeries.setData(
        points.map((pt) => ({
          time: pt.time,
          value: state.equityMode === "pct" ? pt.net_pct : pt.equity,
        }))
      );
      charts.equityLines.set(name, eqSeries);

      const ddSeries = charts.drawdown.addAreaSeries({
        lineColor: col,
        topColor: "rgba(239, 68, 68, 0.02)",
        bottomColor: "rgba(239, 68, 68, 0.16)",
        lineWidth: name === state.selectedStrategy ? 2 : 1.5,
        priceFormat: { type: "custom", formatter: (p) => `${p.toFixed(2)}%` },
      });
      ddSeries.setData(points.map((pt) => ({ time: pt.time, value: pt.drawdown_pct })));
      charts.drawdownLines.set(name, ddSeries);
    }

    charts.equity.timeScale().fitContent();
    charts.drawdown.timeScale().fitContent();
  }

  function renderCandles() {
    if (!charts.candle || !charts.candleSeries || !state.candlesData) return;
    const candles = state.candlesData.candles || [];
    charts.candleSeries.setData(candles);

    const markers = (state.candlesData.markers || [])
      .filter((m) => {
        if (state.selectedStrategy && m.strategy !== state.selectedStrategy) return false;
        if (m.kind === "fill" && !state.showFills) return false;
        if (m.kind === "intent" && !state.showIntents) return false;
        return true;
      })
      .map((m) => {
        const isBuy = m.side === "BUY";
        const isFill = m.kind === "fill";
        return {
          time: m.time,
          position: isBuy ? "belowBar" : "aboveBar",
          color: isFill ? (isBuy ? "#10b981" : "#ef4444") : "#f59e0b",
          shape: isFill ? (isBuy ? "arrowUp" : "arrowDown") : "circle",
          text: isFill ? `${m.strategy}:${isBuy ? "B" : "S"}` : `${m.strategy}:I`,
        };
      });

    charts.candleSeries.setMarkers(markers);
    applyCandleRange(state.rangeDays);
  }

  function applyCandleRange(days) {
    state.rangeDays = days;
    document.querySelectorAll(".range-btn").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.days) === days);
    });
    const candles = state.candlesData?.candles || [];
    if (!candles.length || !charts.candle) return;
    if (!days) {
      charts.candle.timeScale().fitContent();
      return;
    }
    const last = candles[candles.length - 1].time;
    const first = Math.max(candles[0].time, last - days * 86400);
    charts.candle.timeScale().setVisibleRange({ from: first, to: last });
  }

  function focusCandleAt(epochSec, order) {
    if (!charts.candle || !state.candlesData?.candles?.length) return;
    const span = 72 * 3600;
    charts.candle.timeScale().setVisibleRange({ from: epochSec - span, to: epochSec + span });
    $("candle-inspector").innerHTML = `
      <span class="badge badge-ok">已定位订单</span>
      <span>策略 <strong>${esc(order.strategy)}</strong></span>
      <span>方向 <strong class="${order.side === "BUY" ? "pos" : "neg"}">${esc(order.side)}</strong></span>
      <span>成交时刻 <strong>${esc(fmtTimeCN(epochSec))}</strong></span>
      <span>成交价 <strong>${esc(order.fill_price || "未成交")}</strong></span>
      <span>原因 <strong>${esc(order.reason || "—")}</strong></span>
    `;
    $("candle-chart").scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function renderOrders() {
    const tbody = $("orders-body");
    const items = state.orders.filter(
      (o) => !state.selectedStrategy || o.strategy === state.selectedStrategy
    );
    $("cnt-orders").textContent = String(items.length);
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty-cell">暂无订单记录</td></tr>';
      return;
    }
    tbody.innerHTML = items
      .map((o) => {
        const badgeCls =
          o.status === "FILLED"
            ? "badge-ok"
            : o.status === "PENDING"
            ? "badge-warn"
            : "badge-danger";
        const targetTime = o.fill_slot ?? o.intent_slot;
        const selected = state.selectedOrderId === o.order_id;
        return `
          <tr class="clickable ${selected ? "row-selected" : ""}" data-order-id="${esc(o.order_id)}" data-time="${targetTime}">
            <td class="num">${esc(fmtTimeCN(o.intent_slot))}</td>
            <td><span class="strat-cell"><span class="swatch" style="background:${colorFor(o.strategy)}"></span>${esc(o.strategy)}</span></td>
            <td class="${o.side === "BUY" ? "pos" : "neg"}"><strong>${esc(o.side)}</strong></td>
            <td><span class="badge ${badgeCls}">${esc(o.status)}</span></td>
            <td class="num">${fmtNum(o.fill_qty || o.intent_qty, 6)}</td>
            <td class="num">${o.fill_price ? fmtNum(o.fill_price, 4) : "—"}</td>
            <td class="num">${o.fill_fee ? fmtNum(o.fill_fee, 4) : "—"}</td>
            <td>${esc(o.reason || "—")}</td>
            <td class="center"><button type="button" class="btn btn-ghost btn-sm locate-btn">看图</button></td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll("tr[data-order-id]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const oid = tr.dataset.orderId;
        state.selectedOrderId = oid;
        const order = items.find((x) => x.order_id === oid);
        renderOrders();
        if (order) focusCandleAt(Number(tr.dataset.time), order);
      });
    });
  }

  function renderModelCalls() {
    const notice = $("model-calls-notice");
    const tbody = $("model-calls-body");
    if (!state.modelCalls.available) {
      notice.classList.remove("hidden");
      notice.textContent = "当前数据库为 M1 离线回放 Schema，尚未创建 model_calls 表。接入 M2 大模型策略后，本面板将自动展示每次模型调用耗时、动作、置信度、理由与超时降级审计。";
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">等待 M2 模型接入</td></tr>';
      return;
    }
    notice.classList.add("hidden");
    const items = (state.modelCalls.items || []).filter(
      (x) => !state.selectedStrategy || x.strategy === state.selectedStrategy
    );
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">暂无模型调用记录</td></tr>';
      return;
    }
    tbody.innerHTML = items
      .map((m) => {
        const cls = m.status === "OK" ? "badge-ok" : m.status === "FALLBACK_HOLD" ? "badge-warn" : "badge-danger";
        return `
          <tr>
            <td class="num">${esc(fmtTimeCN(m.slot))}</td>
            <td>${esc(m.strategy)}</td>
            <td>${esc(m.model)}</td>
            <td><span class="badge ${cls}">${esc(m.status)}</span></td>
            <td><strong>${esc(m.parsed_action || "HOLD")}</strong></td>
            <td class="num">${esc(m.latency_ms)} ms</td>
            <td>${esc(m.error || m.reason || "—")}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderEvents() {
    const tbody = $("events-body");
    const items = state.events.filter(
      (e) => !state.selectedStrategy || !e.strategy || e.strategy === state.selectedStrategy
    );
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">暂无风控或系统事件（一切正常运行）</td></tr>';
      return;
    }
    tbody.innerHTML = items
      .map((e) => {
        const danger = ["KILL_ON", "CIRCUIT", "REJECTED", "FAIL_SAFE"].includes(e.kind);
        const ok = ["KILL_OFF", "STRATEGY_RESUMED"].includes(e.kind);
        const cls = danger ? "badge-danger" : ok ? "badge-ok" : "badge-warn";
        return `
          <tr>
            <td class="num">${e.id}</td>
            <td class="num">${esc(fmtTimeCN(e.slot))}</td>
            <td>${esc(e.run_id || "GLOBAL")}</td>
            <td>${esc(e.strategy || "ALL")}</td>
            <td><span class="badge ${cls}">${esc(e.kind)}</span></td>
            <td>${esc(e.detail || "—")}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderLedger() {
    const tbody = $("ledger-body");
    const { items, total, limit, offset } = state.ledger;
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="9" class="empty-cell">暂无账本记录</td></tr>';
    } else {
      tbody.innerHTML = items
        .map(
          (l) => `
          <tr>
            <td class="num">${esc(fmtTimeCN(l.slot))}</td>
            <td>${esc(l.strategy)}</td>
            <td><strong>${esc(l.action || "—")}</strong></td>
            <td>${esc(l.reason || "—")}</td>
            <td class="num">${fmtNum(l.cash, 4)}</td>
            <td class="num">${fmtNum(l.qty, 6)}</td>
            <td class="num">${l.mark ? fmtNum(l.mark, 4) : "—"}</td>
            <td class="num">${l.equity ? fmtNum(l.equity, 4) : "—"}</td>
            <td class="num">${fmtNum(l.fees, 4)}</td>
          </tr>
        `
        )
        .join("");
    }
    const start = total ? offset + 1 : 0;
    const end = Math.min(total, offset + limit);
    $("ledger-pager-info").textContent = `显示第 ${start}–${end} 条 / 共 ${total.toLocaleString()} 条`;
    $("ledger-prev-btn").disabled = offset <= 0;
    $("ledger-next-btn").disabled = offset + limit >= total;
  }

  function populateStrategySelects(board) {
    const options =
      '<option value="">全部策略</option>' +
      board.map((r) => `<option value="${esc(r.strategy)}">${esc(labelFor(r.strategy))}</option>`).join("");
    $("candle-strategy-select").innerHTML = options;
    $("audit-strategy-select").innerHTML = options;
    $("candle-strategy-select").value = state.selectedStrategy;
    $("audit-strategy-select").value = state.selectedStrategy;
    $("clear-filter-btn").classList.toggle("hidden", !state.selectedStrategy);
  }

  function setStrategyFilter(name) {
    state.selectedStrategy = name || "";
    state.ledger.offset = 0;
    $("candle-strategy-select").value = state.selectedStrategy;
    $("audit-strategy-select").value = state.selectedStrategy;
    $("clear-filter-btn").classList.toggle("hidden", !state.selectedStrategy);
    if (state.summary) renderLeaderboard(state.summary);
    renderSeriesCharts();
    renderCandles();
    renderOrders();
    renderModelCalls();
    renderEvents();
    loadLedger();
  }

  async function loadLedger() {
    if (!state.currentRunId) return;
    const q = new URLSearchParams({
      limit: String(state.ledger.limit),
      offset: String(state.ledger.offset),
    });
    if (state.selectedStrategy) q.set("strategy", state.selectedStrategy);
    state.ledger = await apiGet(`/api/runs/${encodeURIComponent(state.currentRunId)}/ledger?${q}`);
    renderLedger();
  }

  async function loadRun(runId) {
    state.currentRunId = runId;
    const enc = encodeURIComponent(runId);
    const [summary, seriesData, candlesData, ordersData, eventsData, modelCalls] = await Promise.all([
      apiGet(`/api/runs/${enc}/summary`),
      apiGet(`/api/runs/${enc}/series`),
      apiGet(`/api/runs/${enc}/candles`),
      apiGet(`/api/runs/${enc}/orders?limit=500`),
      apiGet(`/api/runs/${enc}/events?limit=200`),
      apiGet(`/api/runs/${enc}/model-calls?limit=100`),
    ]);

    state.summary = summary;
    state.seriesData = seriesData;
    state.candlesData = candlesData;
    state.orders = ordersData.items || [];
    state.events = eventsData.items || [];
    state.modelCalls = modelCalls;

    // Ensure current strategy filter still exists in this run
    const names = new Set((summary.leaderboard || []).map((r) => r.strategy));
    if (state.selectedStrategy && !names.has(state.selectedStrategy)) {
      state.selectedStrategy = "";
    }

    renderTopbarStatus(summary);
    renderKPIs(summary);
    populateStrategySelects(summary.leaderboard || []);
    renderLeaderboard(summary);
    renderSeriesCharts();
    renderCandles();
    renderOrders();
    renderModelCalls();
    renderEvents();
    await loadLedger();
  }

  async function bootstrap() {
    initCharts();
    try {
      const data = await apiGet("/api/runs");
      state.runs = data.runs || [];
      const sel = $("run-select");
      if (!state.runs.length) {
        sel.innerHTML = '<option value="">无可用批次</option>';
        toast("数据库中尚无运行批次");
        return;
      }
      sel.innerHTML = state.runs
        .map((r) => `<option value="${esc(r.run_id)}">${esc(r.run_id)} (${esc(r.execution_mode)})</option>`)
        .join("");
      const initial = state.runs.find((r) => r.run_id === "holdout")?.run_id || state.runs[0].run_id;
      sel.value = initial;
      await loadRun(initial);
    } catch (err) {
      toast(`加载失败：${err.message}`);
    }
  }

  // Event bindings
  $("run-select").addEventListener("change", (e) => {
    state.selectedStrategy = "";
    state.ledger.offset = 0;
    loadRun(e.target.value);
  });

  $("refresh-btn").addEventListener("click", () => {
    if (state.currentRunId) loadRun(state.currentRunId).then(() => toast("数据已刷新"));
  });

  $("autorefresh-chk").addEventListener("change", (e) => {
    clearInterval(state.refreshTimer);
    if (e.target.checked) {
      state.refreshTimer = setInterval(() => {
        if (state.currentRunId) loadRun(state.currentRunId);
      }, 15000);
      toast("已开启每 15 秒自动刷新");
    }
  });

  $("clear-filter-btn").addEventListener("click", () => setStrategyFilter(""));
  $("candle-strategy-select").addEventListener("change", (e) => setStrategyFilter(e.target.value));
  $("audit-strategy-select").addEventListener("change", (e) => setStrategyFilter(e.target.value));

  $("mode-pct-btn").addEventListener("click", () => {
    state.equityMode = "pct";
    $("mode-pct-btn").classList.add("active");
    $("mode-eq-btn").classList.remove("active");
    renderSeriesCharts();
  });

  $("mode-eq-btn").addEventListener("click", () => {
    state.equityMode = "equity";
    $("mode-eq-btn").classList.add("active");
    $("mode-pct-btn").classList.remove("active");
    renderSeriesCharts();
  });

  $("fit-equity-btn").addEventListener("click", () => {
    if (charts.equity) charts.equity.timeScale().fitContent();
    if (charts.drawdown) charts.drawdown.timeScale().fitContent();
  });

  $("show-fills-chk").addEventListener("change", (e) => {
    state.showFills = e.target.checked;
    renderCandles();
  });

  $("show-intents-chk").addEventListener("change", (e) => {
    state.showIntents = e.target.checked;
    renderCandles();
  });

  document.querySelectorAll(".range-btn").forEach((btn) => {
    btn.addEventListener("click", () => applyCandleRange(Number(btn.dataset.days)));
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      state.activeTab = tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${tab}`));
    });
  });

  $("ledger-prev-btn").addEventListener("click", () => {
    state.ledger.offset = Math.max(0, state.ledger.offset - state.ledger.limit);
    loadLedger();
  });

  $("ledger-next-btn").addEventListener("click", () => {
    state.ledger.offset += state.ledger.limit;
    loadLedger();
  });

  // Kill Switch modal flow
  let pendingKillTarget = true;
  $("kill-btn").addEventListener("click", () => {
    const currentlyKilled = Boolean(state.summary?.kill_switch);
    pendingKillTarget = !currentlyKilled;
    $("kill-modal-title").textContent = pendingKillTarget ? "确认激活全局急停（Kill Switch）？" : "确认解除全局急停？";
    $("kill-modal-desc").textContent = pendingKillTarget
      ? "激活后将立即持久化写入 controls 表并记录 KILL_ON 事件，风控层会拦截所有策略的新下单与结算，直到人工再次显式解除。"
      : "解除后将写入 KILL_OFF 事件，处于启用状态的策略将在下一确认 K 线周期恢复正常决策。";
    $("kill-confirm-btn").textContent = pendingKillTarget ? "确认激活急停" : "确认解除急停";
    $("kill-modal").classList.remove("hidden");
  });

  $("kill-cancel-btn").addEventListener("click", () => $("kill-modal").classList.add("hidden"));
  $("kill-modal").addEventListener("click", (e) => {
    if (e.target === $("kill-modal")) $("kill-modal").classList.add("hidden");
  });

  $("kill-confirm-btn").addEventListener("click", async () => {
    $("kill-confirm-btn").disabled = true;
    try {
      await apiPost("/api/controls/kill", { enabled: pendingKillTarget, confirm: true });
      $("kill-modal").classList.add("hidden");
      toast(pendingKillTarget ? "已激活全局急停" : "已解除全局急停");
      await loadRun(state.currentRunId);
    } catch (err) {
      toast(`急停操作失败：${err.message}`);
    } finally {
      $("kill-confirm-btn").disabled = false;
    }
  });

  bootstrap();
})();
