/*
 * The monitor's own script, beside the frame's (frame.js). Two jobs, and nothing else:
 *   1. Hold-to-confirm on button.hold-button (the kill sheet).
 *   2. A watchdog: if the monitor server stops answering, say so, so old numbers never look live.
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
    }

    function start() {
      if (timer !== null || button.disabled) { return; }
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
    });
    // A click submits only after a full hold, or as the second of two presses close together.
    // The second way is for a screen reader, a switch or voice control, which can press but
    // not hold; it also means a browser whose touch events misbehave can never lock the kill.
    var armedUntil = 0;
    button.addEventListener('click', function (event) {
      if (confirmed) { return; }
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

  function setUpWatchdog() {
    var live = document.getElementById('live');
    var banner = document.getElementById('unreachable');
    if (!live || !banner) { return; }
    var when = banner.querySelector('[data-unreachable-time]');
    var lastOk = Date.now();

    function two(n) { return (n < 10 ? '0' : '') + n; }

    function lastKnown() {
      // The time the numbers on screen were taken, as the page shows times; failing that, the
      // time of the last answer on this device's clock.
      var root = live.querySelector('.live-root');
      var asOf = root ? root.getAttribute('data-as-of') : '';
      if (asOf) { return asOf; }
      var d = new Date(lastOk);
      return two(d.getHours()) + ':' + two(d.getMinutes()) + ':' + two(d.getSeconds());
    }

    function staleAfter() {
      var root = live.querySelector('.live-root');
      var s = root ? parseFloat(root.getAttribute('data-stale-after')) : NaN;
      return s > 0 ? s : 10;
    }

    function check() {
      if (!live.querySelector('.live-root')) { return; }
      var silent = (Date.now() - lastOk) / 1000 > staleAfter();
      if (silent && banner.hidden) {
        if (when) { when.textContent = lastKnown(); }
        banner.hidden = false;
        document.body.classList.add('monitor-unreachable');
      } else if (!silent && !banner.hidden) {
        banner.hidden = true;
        document.body.classList.remove('monitor-unreachable');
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
    window.setInterval(check, 1000);
  }

  function init() {
    var buttons = document.querySelectorAll('button.hold-button');
    for (var i = 0; i < buttons.length; i += 1) { setUpHold(buttons[i]); }
    setUpWatchdog();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
