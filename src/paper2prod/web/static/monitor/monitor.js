/*
 * The monitor's own script, beside the frame's (frame.js). Three jobs, and nothing else:
 *   1. Hold-to-confirm on button.hold-button (the kill switch page).
 *   2. A watchdog: if the monitor server stops answering, say so, so old numbers never look live.
 *   3. A refresh never undoes what you did: a table's sideways scroll, a held button, your option.
 * It talks to no URL of its own; the polling is HTMX's, declared in the templates.
 */
(function () {
  'use strict';

  // --- 1. hold-to-confirm ---------------------------------------------------------------------
  // Without this script the button is a plain submit. With it, a click only goes through after
  // the button has been held for data-hold-ms.

  function setUpHold(button) {
    var holdMs = parseInt(button.getAttribute('data-hold-ms'), 10);
    if (!(holdMs > 0)) { holdMs = 2000; }
    var form = button.form;
    var status = form ? form.querySelector('[data-hold-status]') : null;
    var seconds = Math.round(holdMs / 100) / 10;
    var timer = null;       // the running hold's timer, or null
    var confirmed = false;  // true only for the one submit a completed hold sends
    var spent = false;      // true until the click that ends a completed hold has gone by
    var heldKey = null;

    // The bar and the timer both run for exactly holdMs. The bar is a CSS transition (see
    // monitor.css) and the completion is one timer: neither is stepped frame by frame, so a
    // browser that slows scripts during a press-and-hold can't stretch the two seconds.
    button.style.setProperty('--hold-ms', holdMs + 'ms');

    function say(text) {
      if (status) { status.textContent = text; }
    }

    function stop() {
      heldKey = null;
      if (timer !== null) { window.clearTimeout(timer); timer = null; }
    }

    function cancel() {
      if (timer === null) { return; }
      stop();
      button.classList.remove('holding');  // the bar snaps back to empty
      // The click that follows this release arms the two-press way and says what to do.
    }

    function finish() {
      stop();
      button.classList.remove('holding');
      button.classList.add('held');
      say('Sending…');
      confirmed = true;
      if (form && typeof form.requestSubmit === 'function') {
        form.requestSubmit(button);
      } else {
        button.click();
      }
      confirmed = false;
      spent = true;
    }

    function start() {
      if (timer !== null || button.disabled) { return; }
      spent = false;
      button.classList.remove('held');
      // Reading a layout value makes the browser apply the empty bar before it starts growing.
      void button.offsetWidth;
      button.classList.add('holding');
      say('Keep holding…');
      timer = window.setTimeout(finish, holdMs);
    }

    button.addEventListener('pointerdown', function (event) {
      if (event.button !== 0) { return; }
      start();
    });
    ['pointerup', 'pointerleave', 'pointercancel', 'blur'].forEach(function (name) {
      button.addEventListener(name, cancel);
    });
    // Only the click that comes with this release may be ignored, never a later press.
    ['pointerup', 'pointercancel'].forEach(function (name) {
      window.addEventListener(name, function () {
        window.setTimeout(function () { spent = false; }, 300);
      });
    });
    button.addEventListener('contextmenu', function (event) {
      if (timer !== null) { event.preventDefault(); }
    });
    button.addEventListener('keydown', function (event) {
      if (event.key !== ' ' && event.key !== 'Enter') { return; }
      event.preventDefault();  // no click from the key itself; the hold decides
      if (event.repeat) { return; }
      heldKey = event.key;
      start();
    });
    button.addEventListener('keyup', function (event) {
      if (event.key !== ' ' && event.key !== 'Enter') { return; }
      event.preventDefault();
      if (heldKey === event.key) { cancel(); }
      spent = false;  // a key's release makes no click
    });
    // A click submits only after a full hold, or as the second of two presses close together.
    // The second way is for a screen reader, a switch or voice control, which can press but
    // not hold; it also means a browser whose touch events misbehave can never lock the kill.
    var armedUntil = 0;
    button.addEventListener('click', function (event) {
      if (confirmed) { return; }
      if (spent) {  // letting go after a full hold, which has already sent it
        spent = false;
        event.preventDefault();
        return;
      }
      if (Date.now() < armedUntil) {
        armedUntil = 0;
        say('Sending…');
        return;  // the second press: let the form submit
      }
      event.preventDefault();
      armedUntil = Date.now() + 5000;
      say('Nothing was sent. Hold for ' + seconds + ' seconds, or press again within 5 seconds.');
    });

    say('Hold for ' + seconds + ' seconds, or press twice.');
  }

  // --- 2. the stale watchdog ------------------------------------------------------------------

  // The longest the page may go unanswered before it says so, in seconds. The node's own limit
  // can be an hour; this is about the monitor, which is asked every second or two.
  var MAX_SILENCE = 10;
  var BACK_GRACE = 3;  // after the page was in the background, time for the first answer

  function setUpWatchdog() {
    // #live on Paper, #kill-status on the kill page: whichever this page polls.
    var live = document.getElementById('live') || document.getElementById('kill-status');
    var banner = document.getElementById('unreachable');
    if (!live || !banner) { return; }
    var when = banner.querySelector('[data-unreachable-time]');
    // The kill page asks every two seconds and skips an answer while the button is held, so a
    // very short limit would raise the banner, and move the button, on a healthy monitor.
    var floor = live.id === 'kill-status' ? 6 : 0;
    var lastOk = Date.now();
    var backAt = 0;

    function two(n) { return (n < 10 ? '0' : '') + n; }

    function root() { return live.querySelector('[data-stale-after]'); }

    function lastKnown() {
      // The time the numbers on screen were taken, as the page shows times; failing that, the
      // time of the last answer on this device's clock.
      var asOf = root() ? root().getAttribute('data-as-of') : '';
      if (asOf) { return asOf; }
      var d = new Date(lastOk);
      return two(d.getHours()) + ':' + two(d.getMinutes()) + ':' + two(d.getSeconds());
    }

    function staleAfter() {
      var s = root() ? parseFloat(root().getAttribute('data-stale-after')) : NaN;
      return s > 0 ? Math.min(Math.max(s, floor), MAX_SILENCE) : MAX_SILENCE;
    }

    function check() {
      if (!root()) { return; }
      var silent = (Date.now() - lastOk) / 1000 > staleAfter();
      // The numbers are dimmed at once. The banner waits a moment when you have just come back
      // to the page: a background page isn't refreshed, which doesn't mean nothing answers.
      document.body.classList.toggle('monitor-unreachable', silent);
      var say = silent && (Date.now() - backAt) / 1000 > BACK_GRACE;
      if (say && banner.hidden) {
        if (when) { when.textContent = lastKnown(); }
        banner.hidden = false;
      } else if (!say && !banner.hidden) {
        banner.hidden = true;
      }
    }

    document.body.addEventListener('htmx:afterSwap', function (event) {
      var target = event.detail && event.detail.target;
      if (target !== live) { return; }
      var xhr = event.detail.xhr;
      if (xhr && (xhr.status < 200 || xhr.status >= 300)) { return; }
      lastOk = Date.now();
      check();
    });
    // A failed poll never counts as an answer: lastOk stays where it was, and the check below
    // raises the banner once the silence is longer than the page allows.
    ['htmx:responseError', 'htmx:sendError', 'htmx:timeout'].forEach(function (name) {
      document.body.addEventListener(name, check);
    });
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') { backAt = Date.now(); check(); }
    });
    window.setInterval(check, 1000);
  }

  // --- 3. what a refresh must not undo --------------------------------------------------------

  function setUpRefresh() {
    var live = document.getElementById('live');
    var result = document.getElementById('kill-status');
    var scrolled = [];

    function tables() { return live ? live.querySelectorAll('.table-wrap') : []; }

    document.body.addEventListener('htmx:beforeSwap', function (event) {
      var detail = event.detail;
      if (result && detail.target === result && document.querySelector('.hold-button.holding')) {
        // Nothing on the page may move while the button is held: the hold would be lost. The
        // monitor did answer, but the next poll, two seconds later, will say so.
        detail.shouldSwap = false;
        return;
      }
      if (!live || detail.target !== live) { return; }
      scrolled = Array.prototype.map.call(tables(), function (t) { return t.scrollLeft; });
    });
    document.body.addEventListener('htmx:afterSwap', function (event) {
      if (live && event.detail.target === live) {
        Array.prototype.forEach.call(tables(), function (t, i) {
          if (scrolled[i]) { t.scrollLeft = scrolled[i]; }
        });
      }
      if (result && event.detail.target === result) { unlockOptions(); }
    });

    function unlockOptions() {
      // The options that need a node follow its state, but the one you picked is never changed
      // for you: if its node goes silent, its own line says so in red.
      var state = result.querySelector('[data-node]');
      if (!state) { return; }
      var answers = state.getAttribute('data-node') === 'yes';
      ['cancel', 'flatten'].forEach(function (value) {
        var input = document.querySelector('.kill-form input[value="' + value + '"]');
        if (input && !input.checked) { input.disabled = !answers; }
      });
    }
  }

  // What the last button did stays in the address after its page loads. Take it out once it is
  // on screen, so a reload, or a phone opening the tab again, doesn't show it as if it were new.
  function forgetNotice() {
    if (document.querySelector('.notice-region') && window.history.replaceState) {
      window.history.replaceState(null, '', window.location.pathname + window.location.hash);
    }
  }

  function init() {
    var buttons = document.querySelectorAll('button.hold-button');
    for (var i = 0; i < buttons.length; i += 1) { setUpHold(buttons[i]); }
    setUpWatchdog();
    setUpRefresh();
    forgetNotice();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
