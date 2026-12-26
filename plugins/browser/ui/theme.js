// Core opens this page with ?theme=dark|light; on its own the page follows the system setting.
(() => {
  const requested = new URLSearchParams(window.location.search).get("theme");
  const theme = requested === "dark" || requested === "light"
    ? requested
    : (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  document.documentElement.dataset.theme = theme;
})();
