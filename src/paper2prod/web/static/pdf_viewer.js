/*
 * PaperViewer: the one place that knows how the PDF is shown.
 *
 * Today it drives the browser's built-in PDF viewer in an <iframe> and jumps pages with
 * the #page=N fragment. A PDF.js version can replace this file later, keeping the same
 * API, and use each citation's stored quote to draw a highlight:
 *
 *   PaperViewer.goTo(page, quote)   show a page; `quote` is ignored by this version
 */
(function () {
  "use strict";

  const frame = () => document.getElementById("pdf-frame");
  let generation = 0;

  function goTo(page, quote) { // eslint-disable-line no-unused-vars
    const el = frame();
    if (!el) return false;
    const base = el.dataset.src;
    const pageLabel = document.getElementById("pdf-page");
    if (pageLabel) pageLabel.textContent = "p. " + page;
    // The built-in viewer doesn't always react to a fragment-only change, so reload the
    // frame with the new fragment. The PDF comes from the browser cache.
    generation += 1;
    el.src = base + "?v=" + generation + "#page=" + page;
    el.focus({ preventScroll: true });
    return true;
  }

  document.addEventListener("click", function (event) {
    const link = event.target.closest("[data-goto-page]");
    if (!link) return;
    if (goTo(Number(link.dataset.gotoPage), link.dataset.quote || "")) {
      event.preventDefault();
    }
  });

  window.PaperViewer = { goTo: goTo };
})();
