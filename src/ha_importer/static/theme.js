// Light/dark theme. With no choice saved the page follows the system setting
// (prefers-color-scheme, handled in style.css). The toggle flips what is shown;
// flipping back to whatever the system prefers clears the saved choice, so the
// page follows the system again from then on.
// Loaded in <head> without defer so a saved choice applies before first paint.
(function () {
  "use strict";
  var KEY = "ha-importer-theme";
  var root = document.documentElement;
  var system = window.matchMedia("(prefers-color-scheme: dark)");

  function saved() {
    try {
      var value = localStorage.getItem(KEY);
      return value === "light" || value === "dark" ? value : null;
    } catch (e) {
      // Storage blocked (private mode, a policy): no saved choice, follow the system.
      return null;
    }
  }

  function store(value) {
    try {
      if (value) localStorage.setItem(KEY, value);
      else localStorage.removeItem(KEY);
    } catch (e) {
      // Storage blocked: the choice lasts until the page is left.
    }
  }

  function current() {
    return saved() || (system.matches ? "dark" : "light");
  }

  function apply() {
    var choice = saved();
    if (choice) root.dataset.theme = choice;
    else delete root.dataset.theme;
    var button = document.getElementById("theme-toggle");
    if (!button) return;
    var next = current() === "dark" ? "light" : "dark";
    button.textContent = next === "dark" ? "Dark mode" : "Light mode";
    button.setAttribute("aria-label", "Switch to " + next + " mode");
    button.setAttribute("aria-pressed", String(current() === "dark"));
  }

  apply();

  document.addEventListener("DOMContentLoaded", function () {
    var button = document.getElementById("theme-toggle");
    if (!button) return;
    button.hidden = false;
    button.addEventListener("click", function () {
      var next = current() === "dark" ? "light" : "dark";
      var systemTheme = system.matches ? "dark" : "light";
      store(next === systemTheme ? null : next);
      apply();
    });
    apply();
  });

  // Follow live system changes while no choice is saved.
  if (system.addEventListener) system.addEventListener("change", apply);
  // Keep other open tabs in step.
  window.addEventListener("storage", function (event) {
    if (event.key === KEY) apply();
  });
})();
