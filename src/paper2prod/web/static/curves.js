/* A pair of charts over a whole run, shared by the result page and the comparison: growth on top,
 * drawdown under it, one crosshair and one zoom for both. Built with uPlot. */
(function () {
  "use strict";
  if (typeof uPlot === "undefined") return;
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  const DASH = [undefined, [7, 4], [2, 4]];
  let made = 0;

  const signed = (x, digits) =>
    x == null ? "—" : (x > 0 ? "+" : x < 0 ? "−" : "") + Math.abs(x * 100).toFixed(digits) + "%";
  const day = (t) => new Date(t * 1000).toISOString().slice(0, 10);

  /** Drawdown from the highest value so far, counting the start as the first high. */
  function drawdown(values, start) {
    let peak = start;
    return values.map(function (x) {
      if (x == null) return null;
      peak = Math.max(peak, x);
      return peak > 0 ? x / peak - 1 : 0;
    });
  }

  function span(readout, text, color, dash) {
    const el = document.createElement("span");
    if (color) {
      el.className = "key" + (dash === 1 ? " dash" : dash === 2 ? " dot" : "");
      el.style.setProperty("--c", color);
      el.append(document.createElement("i"));
    }
    el.append(text);
    readout.append(el);
  }

  /**
   * o: root (holds [data-readout] and [data-ranges]), top, bottom (elements), x (seconds at noon
   * UTC), series [{name, tag, color, values, drawdown}], axis(value) -> text, read(series, i) ->
   * text, shadeFrom (YYYY-MM-DD), mark() -> seconds of a line to draw, pick(index), heights.
   */
  function curves(o) {
    const many = o.series.length > 1;
    const key = "p2p-curves-" + ++made;
    const readout = o.root.querySelector("[data-readout]");
    const width = () => Math.max(280, o.top.clientWidth);
    const last = o.x.length - 1;

    function read(i) {
      const at = i == null ? last : i;
      readout.replaceChildren();
      span(readout, day(o.x[at]));
      o.series.forEach((s, n) => span(readout, o.read(s, at), many ? s.color : null, n));
    }

    function under(u) {
      // The period after the paper was published, shaded behind the lines.
      if (!o.shadeFrom) return;
      const from = Date.parse(o.shadeFrom + "T18:00:00Z") / 1000;
      const { left, top, width: w, height: h } = u.bbox;
      const x = Math.max(u.valToPos(from, "x", true), left);
      if (x >= left + w) return;
      u.ctx.save();
      u.ctx.fillStyle = "rgba(180,184,192,.06)";
      u.ctx.fillRect(x, top, left + w - x, h);
      u.ctx.restore();
    }

    function over(u, field) {
      const { left, top, width: w, height: h } = u.bbox;
      const at = o.mark && o.mark();
      if (at) {
        const x = u.valToPos(at, "x", true);
        if (x >= left && x <= left + w) {
          u.ctx.save();
          u.ctx.strokeStyle = v("--text");
          u.ctx.lineWidth = uPlot.pxRatio;
          u.ctx.beginPath();
          u.ctx.moveTo(x, top);
          u.ctx.lineTo(x, top + h);
          u.ctx.stroke();
          u.ctx.restore();
        }
      }
      if (!many) return;
      // Name each line where it ends, moved apart when they finish close together.
      u.ctx.save();
      u.ctx.font = "600 " + 11 * uPlot.pxRatio + "px " + v("--font-sans");
      u.ctx.textBaseline = "middle";
      const gap = 13 * uPlot.pxRatio;
      const ends = o.series
        .map((s) => {
          let i = s[field].length - 1;
          while (i > 0 && s[field][i] == null) i -= 1;
          return { s, y: u.valToPos(s[field][i], "y", true) };
        })
        .sort((a, b) => a.y - b.y);
      ends.forEach((e, n) => { if (n && e.y - ends[n - 1].y < gap) e.y = ends[n - 1].y + gap; });
      u.ctx.fillStyle = v("--text");
      ends.forEach((e) => u.ctx.fillText(e.s.tag, left + w + 5 * uPlot.pxRatio, e.y));
      u.ctx.restore();
    }

    function plot(el, field, height, values, range, xLabels) {
      const axis = { stroke: v("--text-muted"), grid: { stroke: v("--divider"), width: 1 }, ticks: { show: false }, font: "11px " + v("--font-mono") };
      return new uPlot(
        {
          width: width(),
          height,
          padding: [8, many ? 22 : 10, xLabels ? 0 : 8, 0],
          legend: { show: false },
          tzDate: (ts) => uPlot.tzDate(new Date(ts * 1000), "Etc/UTC"),
          cursor: { sync: { key }, y: false, points: { size: 6 }, drag: { x: true, y: false } },
          scales: { x: { time: true }, y: range ? { range } : {} },
          axes: [
            Object.assign({}, axis, { show: xLabels, size: 40, space: 80 }),
            Object.assign({}, axis, { size: 68, values: (u, ticks) => ticks.map(values), space: height > 200 ? 36 : 24 }),
          ],
          series: [{}].concat(
            o.series.map((s, n) => ({
              label: s.name,
              stroke: field === "drawdown" && !many ? v("--loss") : s.color,
              fill: field === "drawdown" && !many ? "rgba(255,107,107,.14)" : undefined,
              width: 1.75,
              dash: DASH[n],
              spanGaps: true,
              points: { show: false },
            })),
          ),
          hooks: { drawAxes: [under], draw: [(u) => over(u, field)], setCursor: [(u) => read(u.cursor.idx)] },
        },
        [o.x].concat(o.series.map((s) => s[field])),
        el,
      );
    }

    const heights = o.heights || [300, 110];
    const top = plot(o.top, "values", heights[0], o.axis, null, false);
    const bottom = plot(
      o.bottom, "drawdown", heights[1], (x) => +(x * 100).toFixed(2) + "%",
      (u, min) => [Math.min(min == null ? 0 : min, -0.001) * 1.08, 0], true,
    );
    const both = [top, bottom];
    read(null);

    const ranges = o.root.querySelector("[data-ranges]");
    if (ranges) {
      ranges.addEventListener("click", function (event) {
        const b = event.target.closest("[data-range]");
        if (!b) return;
        ranges.querySelectorAll("[data-range]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
        const years = Number(b.dataset.range);
        const min = years ? Math.max(o.x[0], o.x[last] - years * 365.25 * 86400) : o.x[0];
        both.forEach((u) => u.setScale("x", { min, max: o.x[last] }));
      });
    }
    if (o.pick) {
      let down = 0;
      let wait = 0; // a double click zooms back out: it must not open a session as well
      both.forEach((u) => {
        u.over.style.cursor = "pointer";
        u.over.addEventListener("mousedown", (e) => { down = e.clientX; });
        u.over.addEventListener("click", (e) => {
          const i = u.cursor.idx ?? u.posToIdx(e.offsetX); // null until the mouse moves
          clearTimeout(wait);
          if (e.detail < 2 && Math.abs(e.clientX - down) < 4 && i != null) wait = setTimeout(() => o.pick(i), 260);
        });
      });
    }
    new ResizeObserver(() => {
      if (o.top.clientWidth && Math.abs(top.width - width()) > 1) both.forEach((u) => u.setSize({ width: width(), height: u.height }));
    }).observe(o.root);
    return { redraw: () => both.forEach((u) => u.redraw(false)) };
  }

  window.P2PCurves = { curves, drawdown, signed, color: v };
})();
