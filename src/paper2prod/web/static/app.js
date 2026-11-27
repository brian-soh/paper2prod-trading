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
