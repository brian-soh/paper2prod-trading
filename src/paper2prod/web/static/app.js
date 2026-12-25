/* Small progressive enhancements. Every form still works without JavaScript. */
(function () {
  "use strict";

  // Add and remove citation rows in the spec form.
  document.addEventListener("click", function (event) {
    const add = event.target.closest("[data-add-citation]");
    if (add) {
      const key = add.dataset.addCitation;
      const list = document.getElementById("cites-" + key);
      const tpl = document.getElementById("cite-template");
      if (!list || !tpl) return;
      const html = tpl.innerHTML.replaceAll("__KEY__", key);
      list.insertAdjacentHTML("beforeend", html);
      const inputs = list.querySelectorAll("input[type=number]");
      if (inputs.length) inputs[inputs.length - 1].focus();
      return;
    }
    const remove = event.target.closest("[data-remove-citation]");
    if (remove) {
      remove.closest(".cite-row").remove();
    }
  });

  // "Select all" per group on the import screen.
  document.addEventListener("change", function (event) {
    const all = event.target.closest("[data-select-group]");
    if (all) {
      document
        .querySelectorAll('input[data-group="' + all.dataset.selectGroup + '"]:not(:disabled)')
        .forEach(function (box) { box.checked = all.checked; });
    }
    const counter = document.getElementById("selected-count");
    if (counter) {
      const n = document.querySelectorAll("input[name=entry]:checked").length;
      counter.textContent = n === 1 ? "1 selected" : n + " selected";
      const submit = document.getElementById("import-submit");
      if (submit) submit.disabled = n === 0;
    }
  });
})();

/* Gate 1 review: the Promote button stays disabled until every acknowledgement is ticked,
   the note is written and the strategy ID is typed exactly. The server checks it all again. */
(function () {
  "use strict";
  const form = document.querySelector("form[data-promote]");
  if (!form) return;
  const button = form.querySelector("[data-promote-submit]");
  const expect = form.dataset.expect;
  function update() {
    const acks = Array.from(form.querySelectorAll('input[name="ack"]'));
    const note = form.querySelector('textarea[name="note"]');
    const typed = form.querySelector('input[name="confirm"]');
    const left = [];
    const open = acks.filter((a) => !a.checked || a.disabled).length;
    if (open) left.push("tick " + (open === 1 ? "the last box" : open + " boxes"));
    if (!note || note.disabled || note.value.trim() === "") left.push("write your note");
    if (!typed || typed.value.trim() !== expect) left.push("type the strategy's ID exactly");
    button.disabled = left.length > 0;
    const say = form.querySelector("[data-promote-left]");
    if (say) say.textContent = left.length ? "Still to do: " + left.join(", ") + "." : "Ready. Promoting records your decision; it starts nothing.";
  }
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  update();
})();

/* Choosing runs to compare: two or three. The server checks it too. */
(function () {
  "use strict";
  document.querySelectorAll("form[data-pick-runs]").forEach(function (form) {
    const button = form.querySelector("[data-pick-submit]");
    const count = form.querySelector("[data-pick-count]");
    if (!button || !count) return;
    const words = count.textContent;
    function update() {
      const n = form.querySelectorAll('input[name="run"]:checked').length;
      button.disabled = n < 2 || n > 3;
      count.textContent = n === 0 ? words : n === 1 ? "1 ticked: tick one or two more." : n > 3 ? n + " ticked: at most three." : n + " ticked.";
    }
    form.addEventListener("change", update);
    update();
  });
  document.querySelectorAll("form[data-autosubmit]").forEach(function (form) {
    form.addEventListener("change", function () { form.submit(); });
  });
})();
