/* The comparison's two charts. The data is in the page: growth on the days the runs share. */
(function () {
  "use strict";
  const root = document.getElementById("compare");
  const json = document.getElementById("compare-data");
  if (!root || !json || !window.P2PCurves) return;
  const P = window.P2PCurves;
  const data = JSON.parse(json.textContent);
  const colors = [P.color("--series-1"), P.color("--line-2"), P.color("--line-3")];
  P.curves({
    root,
    top: document.getElementById("compare-growth"),
    bottom: document.getElementById("compare-drawdown"),
    heights: [300, 130],
    x: data.days.map((d) => Date.parse(d + "T12:00:00Z") / 1000),
    series: data.series.map((values, i) => ({
      name: "Run " + "ABC"[i], tag: "ABC"[i], color: colors[i], values, drawdown: P.drawdown(values, 1),
    })),
    axis: (x) => x.toFixed(2),
    read: (s, i) => s.tag + " " + s.values[i].toFixed(3) + "  " + P.signed(s.drawdown[i], 1),
  });
})();
