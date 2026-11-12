"use strict";

// Polls while an agent works, keeps elapsed times ticking, shows the model check, and stops double submits.
(() => {
  const progress = document.querySelector("[data-progress-url]");
  if (progress) {
    const poll = async () => {
      try {
        const response = await fetch(progress.dataset.progressUrl, { cache: "no-store" });
        if (response.ok) {
          progress.innerHTML = await response.text();
          if (progress.querySelector("[data-done]")) {
            window.location.reload();
            return;
          }
        }
      } catch {
        // The server may be restarting; try again.
      }
      window.setTimeout(poll, 1000);
    };
    window.setTimeout(poll, 700);
  }

  const tick = () => {
    for (const element of document.querySelectorAll("[data-started]")) {
      const seconds = Math.max(0, (Date.now() - Number(element.dataset.started)) / 1000);
      element.textContent = `${Math.floor(seconds)} s`;
    }
  };
  tick();
  window.setInterval(tick, 500);

  const pill = document.querySelector("[data-model-pill]");
  if (pill && pill.classList.contains("model-checking")) {
    const check = async () => {
      try {
        const response = await fetch("/healthz", { cache: "no-store" });
        const { model } = await response.json();
        pill.className = `pill model model-${model.state}`;
        pill.textContent = model.label;
        pill.title = model.title;
        if (model.state === "checking") window.setTimeout(check, 1500);
      } catch {
        window.setTimeout(check, 3000);
      }
    };
    window.setTimeout(check, 1500);
  }

  for (const form of document.querySelectorAll("form[data-once]")) {
    form.addEventListener("submit", () => {
      // After the browser has read the clicked button's value, so the submission keeps it.
      window.setTimeout(() => form.querySelectorAll("button").forEach((button) => { button.disabled = true; }), 0);
    });
  }

  const persona = document.querySelector("form[data-persona]");
  if (persona) {
    persona.querySelector("[data-persona-switch]").hidden = true;
    persona.querySelector("select").addEventListener("change", () => persona.submit());
  }

  // The light/dark switch. Without a choice the browser's preference applies; a choice is kept in a cookie, so the
  // server renders the next page in it. The form posts to /theme only when this script does not run.
  const theme = document.querySelector("form[data-theme-form]");
  if (theme) {
    const root = document.documentElement;
    const button = theme.querySelector("button");
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");
    const current = () => root.dataset.theme || (prefersDark.matches ? "dark" : "light");
    const show = () => button.setAttribute("aria-checked", String(current() === "dark"));
    show();
    prefersDark.addEventListener("change", show);
    theme.addEventListener("submit", (event) => {
      event.preventDefault();
      const next = current() === "dark" ? "light" : "dark";
      root.classList.add("theme-changing");
      root.dataset.theme = next;
      document.querySelector('meta[name="color-scheme"]')?.setAttribute("content", next);
      document.cookie = `gca_theme=${next}; path=/; max-age=31536000; samesite=lax`;
      show();
      window.setTimeout(() => root.classList.remove("theme-changing"), 400);
    });
  }
})();
