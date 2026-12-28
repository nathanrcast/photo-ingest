// Classic script in <head>, so the theme is set before the first paint.
(() => {
  const KEY = "photo-ingest-theme";
  const dark = matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  const stored = () => {
    try {
      const value = localStorage.getItem(KEY);
      return value === "hacker" || value === "corporate" ? value : null;
    } catch {
      return null;
    }
  };
  const apply = () => {
    root.dataset.theme = stored() ?? (dark.matches ? "hacker" : "corporate");
    const button = document.getElementById("theme-toggle");
    if (button) button.textContent = root.dataset.theme === "hacker" ? "Light" : "Dark";
  };
  apply();
  dark.addEventListener("change", apply);
  document.addEventListener("DOMContentLoaded", () => {
    apply();
    const button = document.getElementById("theme-toggle");
    button?.setAttribute("title", "Switch between light and dark");
    button?.addEventListener("click", () => {
      const next = root.dataset.theme === "hacker" ? "corporate" : "hacker";
      try {
        localStorage.setItem(KEY, next);
      } catch {
        // private window: the choice lasts until the next load
      }
      root.dataset.theme = next;
      button.textContent = next === "hacker" ? "Light" : "Dark";
    });
  });
})();
