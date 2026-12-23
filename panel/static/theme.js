(function () {
  "use strict";
  var KEY = "panel-theme";
  function get() {
    try {
      var v = localStorage.getItem(KEY);
      return v === "dark" || v === "light" ? v : "system";
    } catch (_) {
      return "system";
    }
  }
  function apply(mode) {
    var root = document.documentElement;
    if (mode === "dark" || mode === "light") {
      root.dataset.theme = mode;
    } else {
      delete root.dataset.theme;
    }
  }
  function set(mode) {
    var m = mode === "dark" || mode === "light" ? mode : "system";
    try { localStorage.setItem(KEY, m); } catch (_) {}
    apply(m);
    return m;
  }
  apply(get());
  window.PanelTheme = { get: get, set: set };
})();
