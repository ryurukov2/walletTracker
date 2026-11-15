// Wallet page behaviour: background-refresh polling, holdings sorting/filtering, copy-to-clipboard.
(() => {
  "use strict";

  const SMALL_BALANCE_USD = 1;
  const POLL_INTERVAL_MS = 2500;
  const config = window.WALLET || {};

  // --- Poll the status endpoint while a refresh is running -----------------
  function pollStatus() {
    const state = document.getElementById("refresh-state");
    if (!config.statusUrl || !state?.hasAttribute("data-active")) return;

    const timer = setInterval(async () => {
      let data;
      try {
        const resp = await fetch(config.statusUrl, { headers: { Accept: "application/json" } });
        data = await resp.json();
      } catch {
        return; // transient network error, try again next tick
      }
      if (data.refreshing) return;

      clearInterval(timer);
      state.removeAttribute("data-active");
      const firstLoad = config.status !== "ready";
      const hasNewData = data.last_refreshed && data.last_refreshed !== config.lastRefreshed;
      if (firstLoad || data.status === "error") {
        window.location.reload();
      } else if (hasNewData) {
        const btn = document.getElementById("reload-btn");
        btn.hidden = false;
        btn.addEventListener("click", () => window.location.reload());
      }
    }, POLL_INTERVAL_MS);
  }

  // --- Holdings table ------------------------------------------------------
  function setupHoldingsTable() {
    const table = document.getElementById("holdings-table");
    if (!table) return;
    const tbody = table.tBodies[0];
    const headers = Array.from(table.tHead.rows[0].cells);
    const hideSmall = document.getElementById("hide-small");
    const note = document.getElementById("hidden-note");

    const cellValue = (row, index, type) => {
      const raw = row.cells[index].dataset.v ?? row.cells[index].textContent;
      return type === "num" ? parseFloat(raw) || 0 : raw.trim();
    };

    headers.forEach((th, index) => {
      if (!th.dataset.sort) return;
      th.addEventListener("click", () => {
        const descending = th.getAttribute("aria-sort") !== "descending";
        headers.forEach((h) => h.removeAttribute("aria-sort"));
        th.setAttribute("aria-sort", descending ? "descending" : "ascending");

        const type = th.dataset.sort;
        const rows = Array.from(tbody.rows);
        rows.sort((a, b) => {
          const x = cellValue(a, index, type);
          const y = cellValue(b, index, type);
          const cmp = type === "num" ? x - y : x.localeCompare(y);
          return descending ? -cmp : cmp;
        });
        tbody.append(...rows);
      });
    });

    const applySmallFilter = () => {
      let hidden = 0;
      for (const row of tbody.rows) {
        const small = parseFloat(row.dataset.value) < SMALL_BALANCE_USD;
        row.classList.toggle("is-small", hideSmall.checked && small);
        if (hideSmall.checked && small) hidden++;
      }
      note.hidden = hidden === 0;
      note.textContent = `${hidden} token${hidden === 1 ? "" : "s"} worth less than $${SMALL_BALANCE_USD} hidden.`;
      try { localStorage.setItem("hideSmallBalances", hideSmall.checked ? "1" : "0"); } catch {}
    };

    try {
      const saved = localStorage.getItem("hideSmallBalances");
      if (saved !== null) hideSmall.checked = saved === "1";
    } catch {}
    hideSmall.addEventListener("change", applySmallFilter);

    // Clicking anywhere on a row opens that token's transactions.
    tbody.addEventListener("click", (event) => {
      const row = event.target.closest("tr[data-href]");
      if (row && !event.target.closest("a")) window.location.href = row.dataset.href;
    });
    applySmallFilter();
  }

  // --- Copy buttons --------------------------------------------------------
  function setupCopyButtons() {
    document.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(btn.dataset.copy);
          const original = btn.textContent;
          btn.textContent = "✓";
          setTimeout(() => (btn.textContent = original), 1200);
        } catch {}
      });
    });
  }

  pollStatus();
  setupHoldingsTable();
  setupCopyButtons();
})();
