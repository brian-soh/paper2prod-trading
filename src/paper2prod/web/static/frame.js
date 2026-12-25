/* The frame's own behaviour, shared by both apps: menu button, sidebar filter, copy buttons, tabs
   and rows that unfold. Every page still works without it: all of a page's tabs then show one
   under the other. It talks to no address and stores nothing. */
(function () {
  "use strict";
  document.documentElement.classList.add("js");

  // --- tabs: the panels are all in the page; this shows one at a time -------------------------
  function tabs(box) {
    const all = Array.from(box.querySelectorAll('[role="tab"]'));
    function pick(tab, quiet) {
      all.forEach(function (t) {
        const on = t === tab;
        t.setAttribute("aria-selected", String(on));
        t.tabIndex = on ? 0 : -1;
        const panel = document.getElementById(t.getAttribute("aria-controls"));
        if (panel) panel.classList.toggle("on", on);
      });
      const name = tab.getAttribute("aria-controls");
      if (!quiet) window.history.replaceState(null, "", tab.getAttribute("href").split("#")[0]);
      document.dispatchEvent(new CustomEvent("p2p:tab", { detail: name }));
    }
    all.forEach(function (tab, n) {
      tab.addEventListener("click", function (event) {
        if (event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        pick(tab);
      });
      tab.addEventListener("keydown", function (event) {
        const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
        if (event.key === " ") { event.preventDefault(); pick(tab); }
        if (!step) return;
        const next = all[(n + step + all.length) % all.length];
        next.focus();
        pick(next);
      });
    });
    document.addEventListener("p2p:open-tab", function (event) {
      const tab = all.find((t) => t.getAttribute("aria-controls") === event.detail);
      if (tab) pick(tab);
    });
    const first = all.find((t) => t.getAttribute("aria-selected") === "true") || all[0];
    if (first) pick(first, true);
  }

  function ready() {
    document.querySelectorAll("[data-tabs]").forEach(tabs);
    // The band can take two lines: what sticks under it starts where it really ends.
    const band = document.querySelector(".band, .env-band");
    const fit = () => document.documentElement.style.setProperty("--band-h", band.offsetHeight + "px");
    if (band) { fit(); window.addEventListener("resize", fit); }
    const side = document.getElementById("side");
    if (!side) return;
    // Bring the open strategy into view when the list is longer than the window.
    const open = side.querySelector(".proj.open");
    if (open && open.offsetTop > side.clientHeight - 260) side.scrollTop = open.offsetTop - 120;

    const box = side.querySelector("[data-filter]");
    if (!box) return;
    const groups = Array.from(side.querySelectorAll("[data-filter-group]"));
    const wasOpen = groups.map((g) => g.open);
    const none = side.querySelector("[data-filter-none]");
    box.addEventListener("input", function () {
      const want = box.value.trim().toLowerCase();
      let shown = 0;
      groups.forEach(function (group, n) {
        let here = 0;
        group.querySelectorAll("[data-filter-text]").forEach(function (row) {
          const hit = !want || row.dataset.filterText.includes(want);
          row.hidden = !hit;
          if (hit) here += 1;
        });
        if (group.tagName === "DETAILS") group.open = want ? here > 0 : wasOpen[n];
        group.hidden = Boolean(want) && here === 0;
        shown += here;
      });
      if (none) none.hidden = !want || shown > 0;
    });
  }

  document.addEventListener("click", function (event) {
    const menu = event.target.closest("[data-menu]");
    if (menu) {
      const target = document.getElementById(menu.dataset.menu);
      if (target) menu.setAttribute("aria-expanded", String(target.classList.toggle("show")));
      return;
    }
    if (event.target.closest("[data-unrail]")) {
      document.body.classList.remove("rail");
      return;
    }
    const row = event.target.closest("[data-fold]");
    if (row && !event.target.closest("a")) {
      const more = row.nextElementSibling;
      more.hidden = !more.hidden;
      row.classList.toggle("unfolded", !more.hidden);
      row.querySelector(".fold").setAttribute("aria-expanded", String(!more.hidden));
      return;
    }
    const copy = event.target.closest("[data-copy]");
    if (copy) {
      const code = copy.parentElement.querySelector("code");
      const was = copy.textContent;
      const done = function (text) {
        copy.textContent = text;
        window.setTimeout(function () { copy.textContent = was; }, 1500);
      };
      if (!navigator.clipboard) { done("Select it"); return; }
      navigator.clipboard.writeText(code.textContent).then(
        function () { done("Copied"); },
        function () { done("Select it"); }
      );
    }
  });

  // Back on the Library puts a saved copy of the page in place: its filter needs wiring again.
  document.addEventListener("htmx:historyRestore", ready);

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready);
  else ready();
})();
