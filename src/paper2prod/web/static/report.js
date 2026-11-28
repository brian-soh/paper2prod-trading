/* The report in the app: a crosshair on the growth-of-$1 chart. The saved file has no script. */
(function () {
  "use strict";
  const wrap = document.getElementById("growth");
  const json = document.getElementById("growth-data");
  if (!wrap || !json) return;
  const data = JSON.parse(json.textContent);
  const svg = wrap.querySelector("svg");
  const cross = svg && svg.querySelector(".cross");
  const tip = wrap.querySelector(".r-tip");
  if (!svg || !cross || !tip || !data.dates) return;
  const g = data.geometry;
  const ord = data.dates.map((d) => Date.parse(d + "T00:00:00Z") / 86400000 + 719163); // to proleptic ordinals
  const fmt = (v) => (v == null ? "—" : v.toFixed(2));

  function nearest(xView) {
    const target = g.d0 + ((xView - g.left) / g.width) * g.span;
    let lo = 0, hi = ord.length - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (ord[mid] < target) lo = mid; else hi = mid;
    }
    return Math.abs(ord[lo] - target) <= Math.abs(ord[hi] - target) ? lo : hi;
  }

  function show(evt) {
    const box = svg.getBoundingClientRect();
    const vb = svg.viewBox.baseVal;
    const xView = ((evt.clientX - box.left) / box.width) * vb.width;
    if (xView < g.left || xView > g.left + g.width) return hide();
    const i = nearest(xView);
    const x = g.left + ((ord[i] - g.d0) / g.span) * g.width;
    cross.setAttribute("x1", x);
    cross.setAttribute("x2", x);
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren();
    const head = document.createElement("div");
    head.textContent = data.dates[i];
    tip.append(head);
    for (const s of data.series) {
      const row = document.createElement("div");
      row.className = "tip-row";
      const sw = document.createElement("span");
      sw.className = "swatch " + s.css;
      const label = document.createElement("span");
      label.textContent = fmt(s.values[i]) + " · " + s.name;
      row.append(sw, label);
      tip.append(row);
    }
    tip.hidden = false;
    const px = (x / vb.width) * box.width;
    tip.style.left = (px > box.width * 0.6 ? px - tip.offsetWidth - 12 : px + 12) + "px";
  }

  function hide() {
    cross.setAttribute("visibility", "hidden");
    tip.hidden = true;
  }

  svg.addEventListener("mousemove", show);
  svg.addEventListener("mouseleave", hide);
})();
