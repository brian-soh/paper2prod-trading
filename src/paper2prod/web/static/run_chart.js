/* The run page's chart: one session's 1-minute close with each fill marked, the strategy's
 * recorded signals, and the run's daily equity. Data comes from /runs/<id>/chart(/<session>).
 * Built with uPlot (static/vendor/uplot, MIT). One y-axis per chart, as the UI spec asks. */
(function () {
  "use strict";

  const root = document.getElementById("run-chart");
  if (!root || typeof uPlot === "undefined") return;

  const runId = root.dataset.run;
  const $ = (id) => document.getElementById(id);
  const status = $("chart-status");
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  const C = {
    price: v("--series-1"),
    overlays: [v("--series-2"), v("--reference"), v("--accent"), v("--env-paper")],
    buy: v("--gain"),
    sell: v("--loss"),
    axis: v("--text-muted"),
    grid: v("--divider"),
    flatten: v("--reference"),
    text: v("--text"),
    mono: v("--font-mono"),
  };
  const SYNC = "p2p-session";
  let overview = null;
  let current = null;
  let plots = []; // the session's plots; resized together
  let daily = null;

  function setStatus(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function width() {
    return Math.max(320, $("chart-price").clientWidth || root.clientWidth - 32);
  }

  function axes(fmt) {
    const a = { stroke: C.axis, grid: { stroke: C.grid, width: 1 }, ticks: { stroke: C.grid }, font: "11px " + C.mono };
    return [Object.assign({}, a), Object.assign({ size: 64, values: fmt }, a)];
  }

  const num = (digits) => (u, val) => (val == null ? "—" : val.toFixed(digits));

  function money(s) {
    const n = Number(s);
    return Number.isFinite(n) ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 }) : s;
  }

  function timeOf(t) {
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: overview.timezone, hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    }).format(new Date(t * 1000));
  }

  // --- fill markers and the flatten line, drawn on the price chart's canvas ---------------
  function markers(session) {
    return function (u) {
      const ctx = u.ctx;
      const dpr = uPlot.pxRatio;
      const { left, top, width: w, height: h } = u.bbox;
      ctx.save();
      ctx.beginPath();
      ctx.rect(left, top, w, h);
      ctx.clip();

      const fx = u.valToPos(session.flatten, "x", true);
      ctx.setLineDash([4 * dpr, 4 * dpr]);
      ctx.strokeStyle = C.flatten;
      ctx.lineWidth = dpr;
      ctx.beginPath();
      ctx.moveTo(fx, top);
      ctx.lineTo(fx, top + h);
      ctx.stroke();
      ctx.setLineDash([]);

      const s = 7 * dpr;
      const labels = [];
      for (const f of session.fills) {
        const x = u.valToPos(f.t, "x", true);
        const y = u.valToPos(Number(f.price), "y", true);
        const buy = f.side === "buy";
        // Buys sit under the price, pointing up; sells above it, pointing down.
        const tip = buy ? y + 3 * dpr : y - 3 * dpr;
        const base = buy ? tip + s * 1.4 : tip - s * 1.4;
        ctx.fillStyle = buy ? C.buy : C.sell;
        ctx.beginPath();
        ctx.moveTo(x, tip);
        ctx.lineTo(x - s, base);
        ctx.lineTo(x + s, base);
        ctx.closePath();
        ctx.fill();
        labels.push({ x, y: buy ? base + 3 * dpr : base - 3 * dpr, buy, text: (buy ? "BUY " : "SELL ") + f.shares });
      }
      ctx.restore(); // labels may sit outside the plot area, but stay on the canvas

      ctx.save();
      ctx.font = 11 * dpr + "px " + C.mono;
      ctx.fillStyle = C.text;
      ctx.textAlign = "center";
      const lineH = 13 * dpr;
      for (const l of labels) {
        const half = ctx.measureText(l.text).width / 2;
        const x = Math.min(Math.max(l.x, left + half), left + w - half);
        const y = l.buy ? Math.min(l.y, top + h - lineH) : Math.max(l.y, top + lineH);
        ctx.textBaseline = l.buy ? "top" : "bottom";
        ctx.fillText(l.text, x, y);
      }
      ctx.restore();
    };
  }

  function sessionTz(ts) {
    return uPlot.tzDate(new Date(ts * 1000), overview.timezone);
  }

  function priceRange(session) {
    const fillPrices = session.fills.map((f) => Number(f.price));
    return function (u, min, max) {
      const vals = fillPrices.concat([min, max]).filter((x) => x != null && Number.isFinite(x));
      if (!vals.length) return [0, 1];
      let lo = Math.min(...vals), hi = Math.max(...vals);
      // Room above and below for the fill markers and their labels.
      const pad = Math.max((hi - lo) * 0.2, hi * 0.0005, 0.05);
      return [lo - pad, hi + pad];
    };
  }

  // A signal recorded on every bar draws as a line; one recorded a few times a day (say once,
  // at 10:00) would vanish as a line, so it's drawn as dots.
  function signalSeries(sig, color, digits) {
    const n = sig.values.reduce((k, x) => k + (x == null ? 0 : 1), 0);
    const sparse = n <= 30;
    return {
      label: sig.name,
      stroke: color,
      width: sparse ? 0 : 1.25,
      spanGaps: !sparse,
      points: { show: sparse, size: 8, fill: color, stroke: color },
      value: num(digits),
    };
  }

  function clearSession() {
    plots.forEach((p) => p.destroy());
    plots = [];
    $("chart-panels").replaceChildren();
    $("chart-notes").replaceChildren();
  }

  function renderSession(session) {
    clearSession();
    current = session;
    $("chart-title").textContent =
      (session.symbol || "?") + " · " + session.session + (session.early_close ? " (early close)" : "");
    $("chart-date").value = session.session;
    $("chart-prev").disabled = !session.prev_traded;
    $("chart-next").disabled = !session.next_traded;
    for (const note of session.notes) {
      const div = document.createElement("div");
      div.className = "banner banner-warn";
      div.setAttribute("role", "status");
      const icon = document.createElement("span");
      icon.className = "icon";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = "!";
      const body = document.createElement("div");
      body.textContent = note;
      div.append(icon, body);
      $("chart-notes").append(div);
    }

    const xRange = () => [session.open, session.close];
    const base = {
      width: width(),
      tzDate: sessionTz,
      cursor: { sync: { key: SYNC }, drag: { x: false, y: false } },
      scales: { x: { time: true, range: xRange } },
    };

    const series = [{}, { label: "Close", stroke: C.price, width: 1.5, spanGaps: true, value: num(2) }];
    const data = [session.x, session.price];
    session.overlays.forEach((o, i) => {
      series.push(signalSeries(o, C.overlays[i % C.overlays.length], 2));
      data.push(o.values);
    });
    const price = new uPlot(
      Object.assign({}, base, {
        height: 300,
        scales: { x: base.scales.x, y: { range: priceRange(session) } },
        series,
        axes: axes((u, ticks) => ticks.map((t) => t.toFixed(2))),
        hooks: { draw: [markers(session)] },
      }),
      data,
      $("chart-price"),
    );
    plots.push(price);

    session.panels.forEach((p, i) => {
      const name = document.createElement("p");
      name.className = "chart-panel-name";
      name.textContent = "Signal: " + p.name;
      const el = document.createElement("div");
      el.className = "chart-plot";
      $("chart-panels").append(name, el);
      plots.push(
        new uPlot(
          Object.assign({}, base, {
            height: 130,
            series: [{}, signalSeries(p, C.overlays[(session.overlays.length + i) % C.overlays.length], 4)],
            axes: axes(),
          }),
          [session.x, p.values],
          el,
        ),
      );
    });

    const table = $("chart-fills");
    const body = table.querySelector("tbody");
    body.replaceChildren();
    for (const f of session.fills) {
      const tr = document.createElement("tr");
      const cells = [
        [timeOf(f.t), "mono"],
        [f.side === "buy" ? "▲ Buy" : "▼ Sell", f.side === "buy" ? "key-buy" : "key-sell"],
        [String(f.shares), "num mono"],
        [money(f.price), "num mono"],
        [money(f.value), "num mono"],
        [money(f.total_cost), "num mono"],
        [f.tag === "forced_flatten" ? "platform (flatten time)" : f.tag, ""],
      ];
      for (const [text, cls] of cells) {
        const td = document.createElement("td");
        td.textContent = text;
        if (cls) td.className = cls;
        tr.append(td);
      }
      body.append(tr);
    }
    table.hidden = session.fills.length === 0;
    setStatus(session.fills.length ? "" : "No fills in this session.");
    if (daily) daily.redraw(false);
  }

  async function getJSON(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    const body = await res.json().catch(() => ({ error: "The server sent something that isn't JSON." }));
    if (!res.ok) throw new Error(body.error || res.statusText);
    return body;
  }

  async function loadSession(day) {
    if (!day) return;
    setStatus("Loading " + day + " …");
    try {
      renderSession(await getJSON("/runs/" + encodeURIComponent(runId) + "/chart/" + encodeURIComponent(day)));
    } catch (err) {
      setStatus(err.message);
    }
  }

  // --- the run's daily equity ---------------------------------------------------------------
  function renderDaily() {
    const d = overview.daily;
    if (!d.x.length) return;
    const noon = (day) => Date.UTC(+day.slice(0, 4), +day.slice(5, 7) - 1, +day.slice(8, 10), 12) / 1000;
    daily = new uPlot(
      {
        width: width(),
        height: 160,
        tzDate: (ts) => uPlot.tzDate(new Date(ts * 1000), "Etc/UTC"),
        cursor: { drag: { x: false, y: false } },
        scales: { x: { time: true } },
        series: [{}, { label: "Equity", stroke: C.price, width: 1.5, value: num(2) }],
        axes: axes((u, ticks) => ticks.map((t) => t.toLocaleString("en-US", { maximumFractionDigits: 0 }))),
        hooks: {
          draw: [
            (u) => {
              if (!current) return;
              const x = u.valToPos(noon(current.session), "x", true);
              const { top, height } = u.bbox;
              u.ctx.save();
              u.ctx.strokeStyle = C.text;
              u.ctx.lineWidth = uPlot.pxRatio;
              u.ctx.beginPath();
              u.ctx.moveTo(x, top);
              u.ctx.lineTo(x, top + height);
              u.ctx.stroke();
              u.ctx.restore();
            },
          ],
        },
      },
      [d.x, d.equity],
      $("chart-daily"),
    );
    daily.over.addEventListener("click", () => {
      const i = daily.cursor.idx;
      if (i != null) loadSession(overview.sessions[i]);
    });
  }

  $("chart-prev").addEventListener("click", () => current && loadSession(current.prev_traded));
  $("chart-next").addEventListener("click", () => current && loadSession(current.next_traded));
  $("chart-date").addEventListener("change", (e) => loadSession(e.target.value));

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const w = width();
      plots.concat(daily ? [daily] : []).forEach((p) => p.setSize({ width: w, height: p.height }));
    }, 100);
  });

  (async function init() {
    try {
      overview = await getJSON("/runs/" + encodeURIComponent(runId) + "/chart");
    } catch (err) {
      setStatus(err.message);
      return;
    }
    renderDaily();
    if (overview.default_session) await loadSession(overview.default_session);
    else setStatus("This run has no sessions to chart.");
  })();
})();
