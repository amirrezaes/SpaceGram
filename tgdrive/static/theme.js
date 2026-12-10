// Apply the saved theme before first paint (CSP forbids inline scripts).
(function () {
  var t = localStorage.getItem("tgd-theme") || "system";
  var dark = t === "dark" || (t === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
})();
