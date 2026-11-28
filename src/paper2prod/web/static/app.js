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
    const ready =
      acks.every((a) => a.checked && !a.disabled) &&
      note && !note.disabled && note.value.trim() !== "" &&
      typed && typed.value.trim() === expect;
    button.disabled = !ready;
  }
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  update();
})();
