function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = atob(base64);
  return Uint8Array.from([...rawData].map((c) => c.charCodeAt(0)));
}

async function setupPushButton() {
  const btn = document.getElementById("push-toggle-btn");
  if (!btn) return;

  if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
    btn.textContent = "Push not supported on this browser";
    btn.disabled = true;
    return;
  }

  const registration = await navigator.serviceWorker.register("/sw.js");
  const existing = await registration.pushManager.getSubscription();
  updateButton(existing);

  btn.addEventListener("click", async () => {
    const current = await registration.pushManager.getSubscription();
    if (current) {
      await fetch("/push/unsubscribe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint: current.endpoint }),
      });
      await current.unsubscribe();
      updateButton(null);
      return;
    }

    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      alert("Notification permission was not granted.");
      return;
    }

    const keyResp = await fetch("/push/vapid-public-key");
    const { key } = await keyResp.json();
    const subscription = await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(key),
    });

    await fetch("/push/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(subscription.toJSON()),
    });
    updateButton(subscription);
  });

  function updateButton(subscription) {
    btn.textContent = subscription ? "🔕 Disable notifications" : "🔔 Enable notifications";
  }
}

function setupMenus() {
  const menus = [
    { btn: "settings-menu-btn", panel: "settings-menu-panel" },
    { btn: "profile-menu-btn", panel: "profile-menu-panel" },
  ];

  menus.forEach(({ btn, panel }) => {
    const btnEl = document.getElementById(btn);
    const panelEl = document.getElementById(panel);
    if (!btnEl || !panelEl) return;

    btnEl.addEventListener("click", (event) => {
      event.stopPropagation();
      const isOpen = panelEl.classList.contains("open");
      document.querySelectorAll(".menu-panel.open").forEach((p) => p.classList.remove("open"));
      if (!isOpen) panelEl.classList.add("open");
    });
    panelEl.addEventListener("click", (event) => event.stopPropagation());
  });

  document.addEventListener("click", () => {
    document.querySelectorAll(".menu-panel.open").forEach((p) => p.classList.remove("open"));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      document.querySelectorAll(".menu-panel.open").forEach((p) => p.classList.remove("open"));
    }
  });
}

const THEME_STORAGE_KEY = "abtracker-theme";

function applyTheme(choice) {
  if (choice === "dark" || choice === "light") {
    document.documentElement.setAttribute("data-theme", choice);
  } else {
    document.documentElement.removeAttribute("data-theme");
  }
  document.querySelectorAll(".theme-option").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.themeChoice === choice);
  });
}

function setupThemeToggle() {
  const buttons = document.querySelectorAll(".theme-option");
  if (!buttons.length) return;

  const stored = localStorage.getItem(THEME_STORAGE_KEY) || "system";
  applyTheme(stored);

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const choice = btn.dataset.themeChoice;
      localStorage.setItem(THEME_STORAGE_KEY, choice);
      applyTheme(choice);
    });
  });
}

// The search filter, the "hide acknowledged" toggle, and the library filter chips
// all hide/show the same [data-series-name] elements. They are combined here: an
// element shows only if it passes search, library filter, and acknowledged state.
let searchQuery = "";
let hideAcknowledged = true;
let watchlistLibraryFilter = "all";
let watchlistLastStateFilter = "all";
let watchlistMissing12 = false;
let watchlistMissingFirst = false;
let watchlistMaxMissing = 2;
const WATCHLIST_LIB_FILTER_KEY = "abtracker-watchlist-library-filter";
const WATCHLIST_LAST_STATE_FILTER_KEY = "abtracker-watchlist-last-state-filter";
const WATCHLIST_MISSING_1_2_KEY = "abtracker-watchlist-missing-1-2";
const WATCHLIST_MISSING_FIRST_KEY = "abtracker-watchlist-missing-first";
const WATCHLIST_MAX_MISSING_KEY = "abtracker-watchlist-max-missing";

function normalizeWatchlistFilter(filter) {
  return filter === "missing_acknowledged" ? "not_in_library_acknowledged" : filter;
}

function isWatchlistActionFilter(filter) {
  const norm = normalizeWatchlistFilter(filter);
  return norm === "in_library_unacknowledged" || norm === "not_in_library_acknowledged";
}

function rowMatchesWatchlistFilter(isInLib, isAck, hideAck, filter) {
  const ackVisible = !(hideAck && isAck);
  switch (normalizeWatchlistFilter(filter)) {
    case "in_library":
      return ackVisible && isInLib;
    case "not_in_library":
      return ackVisible && !isInLib;
    case "in_library_unacknowledged":
      return isInLib && !isAck;
    case "not_in_library_acknowledged":
      return !isInLib && isAck;
    case "all":
    default:
      return ackVisible;
  }
}

function applyCombinedVisibility() {
  let countAll = 0;
  let countInLib = 0;
  let countNotInLib = 0;
  let countInLibUnack = 0;
  let countMissingAck = 0;
  let countMissing12 = 0;
  let countMissingFirst = 0;

  const watchlistRows = document.querySelectorAll("#watchlist-table-wrap tbody tr");
  const isWatchlist = watchlistRows.length > 0;
  const ackTargetBookIds = [];

  const neededSet = new Set();
  if (isWatchlist) {
    watchlistRows.forEach((el) => {
      const seriesName = el.dataset.seriesName || el.getAttribute("data-series-name") || "";
      const bookTitle = el.dataset.bookTitle || el.getAttribute("data-book-title") || "";
      const searchOk = !searchQuery || Boolean(seriesName.includes(searchQuery) || bookTitle.includes(searchQuery));
      const isAck = (el.dataset.acknowledged || el.getAttribute("data-acknowledged")) === "true";
      const inLibAttr = el.getAttribute("data-in-library");
      const hasLibData = inLibAttr !== null;
      const isInLib = inLibAttr === "true";
      const baseVisible = searchOk && (hasLibData
        ? rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, watchlistLibraryFilter)
        : !(hideAcknowledged && isAck));
      if (!baseVisible) return;

      const hasOwned = el.getAttribute("data-series-has-owned") === "true";
      const isMissingFirst = el.getAttribute("data-series-missing-first") === "true";
      const neededCount = parseInt(el.getAttribute("data-series-needed-count") || "0", 10);
      if (hasOwned && neededCount >= 1 && (!watchlistMissingFirst || isMissingFirst)) {
        neededSet.add(neededCount);
      }
    });
  }
  const availableOptions = neededSet.size > 0
    ? Array.from(neededSet).sort((a, b) => a - b)
    : [2];
  const effectiveMaxMissing = availableOptions.filter((n) => n <= watchlistMaxMissing).pop() ?? availableOptions[0];
  const maxSelect = document.getElementById("series-max-missing-select");
  if (maxSelect) {
    const existing = Array.from(maxSelect.options).map((o) => Number(o.value));
    const sameOptions = existing.length === availableOptions.length
      && existing.every((v, idx) => v === availableOptions[idx]);
    if (!sameOptions) {
      maxSelect.innerHTML = "";
      for (const n of availableOptions) {
        const opt = document.createElement("option");
        opt.value = String(n);
        opt.textContent = String(n);
        maxSelect.appendChild(opt);
      }
    }
    maxSelect.value = String(effectiveMaxMissing);
  }

  document.querySelectorAll("[data-series-name]").forEach((el) => {
    const seriesName = el.dataset.seriesName || el.getAttribute("data-series-name") || "";
    const bookTitle = el.dataset.bookTitle || el.getAttribute("data-book-title") || "";
    const seriesMatch = seriesName.includes(searchQuery);
    const bookMatch = bookTitle.includes(searchQuery);
    const searchOk = !searchQuery || Boolean(seriesMatch || bookMatch);

    const isAck = (el.dataset.acknowledged || el.getAttribute("data-acknowledged")) === "true";
    const inLibAttr = el.getAttribute("data-in-library");
    const hasLibData = inLibAttr !== null;
    const isInLib = inLibAttr === "true";
    const hasOwned = el.getAttribute("data-series-has-owned") === "true";
    const neededCount = parseInt(el.getAttribute("data-series-needed-count") || "0", 10);
    const isMissing12 = hasOwned && neededCount >= 1 && neededCount <= effectiveMaxMissing;
    const isMissingFirst = el.getAttribute("data-series-missing-first") === "true";
    const isMissingOnlyFirst = el.getAttribute("data-series-missing-only-first") === "true";
    let seriesToggleOk = true;
    if (watchlistMissingFirst && watchlistMissing12) {
      seriesToggleOk = isMissingFirst && isMissing12;
    } else if (watchlistMissingFirst) {
      seriesToggleOk = isMissingOnlyFirst;
    } else if (watchlistMissing12) {
      seriesToggleOk = isMissing12;
    }

    if (isWatchlist && hasLibData && searchOk && seriesToggleOk) {
      if (rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, "all")) countAll++;
      if (rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, "in_library")) countInLib++;
      if (rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, "not_in_library")) countNotInLib++;
      if (rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, "in_library_unacknowledged")) countInLibUnack++;
      if (rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, "not_in_library_acknowledged")) countMissingAck++;
    }

    const baseVisible = searchOk && (hasLibData
      ? rowMatchesWatchlistFilter(isInLib, isAck, hideAcknowledged, watchlistLibraryFilter)
      : !(hideAcknowledged && isAck));

    if (isWatchlist && baseVisible) {
      if (watchlistMissingFirst ? (isMissingFirst && isMissing12) : isMissing12) countMissing12++;
      if (watchlistMissing12 ? (isMissingFirst && isMissing12) : isMissingOnlyFirst) countMissingFirst++;
    }

    const rowVisible = baseVisible && seriesToggleOk;
    el.style.display = rowVisible ? "" : "none";

    // Track unacknowledged books that match the active filter and search query for Acknowledge All
    if (isWatchlist && !isAck && rowVisible) {
      const bookId = el.getAttribute("data-book-id");
      if (bookId) {
        ackTargetBookIds.push(bookId);
      }
    }
  });

  const elCountAll = document.getElementById("chip-count-all");
  const elCountInLib = document.getElementById("chip-count-in-library");
  const elCountNotInLib = document.getElementById("chip-count-not-in-library");
  const elCountInLibUnack = document.getElementById("chip-count-in-lib-unack");
  const elCountMissingAck = document.getElementById("chip-count-missing-ack");
  const elCountMissing12 = document.getElementById("chip-count-missing-1-2");
  const elCountMissingFirst = document.getElementById("chip-count-missing-first");
  if (elCountAll) elCountAll.textContent = countAll;
  if (elCountInLib) elCountInLib.textContent = countInLib;
  if (elCountNotInLib) elCountNotInLib.textContent = countNotInLib;
  if (elCountInLibUnack) elCountInLibUnack.textContent = countInLibUnack;
  if (elCountMissingAck) elCountMissingAck.textContent = countMissingAck;
  if (elCountMissing12) elCountMissing12.textContent = countMissing12;
  if (elCountMissingFirst) elCountMissingFirst.textContent = countMissingFirst;

  const isActionFilter = isWatchlistActionFilter(watchlistLibraryFilter);
  const filterControls = document.getElementById("watchlist-filter-controls");
  if (filterControls && isWatchlist) {
    filterControls.classList.toggle("deemphasized", isActionFilter);
  }

  const ackAllForm = document.getElementById("acknowledge-all-form");
  const ackAllBtn = document.getElementById("acknowledge-all-btn");
  const ackAllFilterInput = document.getElementById("acknowledge-all-filter");
  const ackAllBookIdsInput = document.getElementById("acknowledge-all-book-ids");

  if (ackAllForm && ackAllBtn) {
    const ackCount = ackTargetBookIds.length;
    if (ackCount === 0) {
      ackAllForm.style.display = "none";
    } else {
      ackAllForm.style.display = "";
      if (ackAllFilterInput) {
        ackAllFilterInput.value = watchlistLibraryFilter;
      }
      if (ackAllBookIdsInput) {
        ackAllBookIdsInput.value = ackTargetBookIds.join(",");
      }

      const noun = ackCount === 1 ? "book" : "books";
      ackAllBtn.textContent = `Acknowledge all (${ackCount})`;
      ackAllForm.dataset.confirmMsg = `Acknowledge all ${ackCount} ${noun}?`;
    }
  }

  const ackToggle = document.getElementById("hide-acknowledged-toggle");
  if (ackToggle && isWatchlist) {
    ackToggle.disabled = false;
    ackToggle.checked = hideAcknowledged;
  }

  const hint = document.getElementById("recent-books-all-hidden-hint");
  const grid = document.getElementById("recent-books-grid");
  if (hint && grid) {
    const cards = grid.querySelectorAll(".card");
    const anyVisible = Array.from(cards).some((card) => card.style.display !== "none");
    if (cards.length && !anyVisible) {
      hint.textContent = searchQuery
        ? "No recently released books match your search."
        : "All caught up — every book in this window is acknowledged. Toggle “Hide acknowledged” off to see them.";
      hint.style.display = "";
    } else {
      hint.style.display = "none";
    }
  }
  const watchlistHint = document.getElementById("watchlist-all-hidden-hint");
  const watchlistWrap = document.getElementById("watchlist-table-wrap");
  if (watchlistHint && watchlistWrap) {
    const rows = watchlistWrap.querySelectorAll("tbody tr");
    const anyVisible = Array.from(rows).some((row) => row.style.display !== "none");
    if (rows.length && !anyVisible) {
      if (searchQuery) {
        watchlistHint.textContent = "No watchlist books match your search.";
      } else if (watchlistLibraryFilter === "in_library") {
        watchlistHint.textContent = hideAcknowledged
          ? "No unacknowledged library books. Toggle “Hide acknowledged” off to see library books."
          : "No library books in this view.";
      } else if (watchlistLibraryFilter === "not_in_library") {
        watchlistHint.textContent = hideAcknowledged
          ? "No unacknowledged non-library books. Toggle “Hide acknowledged” off to see non-library books."
          : "No non-library books in this view.";
      } else if (watchlistLibraryFilter === "in_library_unacknowledged") {
        watchlistHint.textContent = "You're all caught up! No unacknowledged books are in your library.";
      } else if (normalizeWatchlistFilter(watchlistLibraryFilter) === "not_in_library_acknowledged") {
        watchlistHint.textContent = "Great news! No acknowledged books are missing from your library.";
      } else if (watchlistMissing12 || watchlistMissingFirst) {
        watchlistHint.textContent = "No books match the active series filters.";
      } else {
        watchlistHint.textContent = hideAcknowledged
          ? "All caught up — every book in this view is acknowledged. Toggle “Hide acknowledged” off to see all books."
          : "No books in this view.";
      }
      watchlistHint.style.display = "";
      watchlistWrap.style.display = "none";
    } else {
      watchlistHint.style.display = "none";
      watchlistWrap.style.display = "";
    }
  }
}

function setupTopbarSearchFilter() {
  const input = document.getElementById("topbar-search-input");
  if (!input) return;
  input.addEventListener("input", () => {
    searchQuery = input.value.trim().toLowerCase();
    applyCombinedVisibility();
  });
}

function setupSortableTables() {
  document.querySelectorAll("table.sortable").forEach((table) => {
    const headers = Array.from(table.querySelectorAll("thead th[data-sort-index]"));
    if (!headers.length) return;

    const storageKey = table.id ? `abtracker-table-sort-${table.id}` : null;

    function applySort(th, dir, persist = true) {
      const index = parseInt(th.dataset.sortIndex, 10);
      headers.forEach((h) => {
        delete h.dataset.sortDir;
        h.querySelector(".sort-indicator")?.remove();
      });
      th.dataset.sortDir = dir;
      const indicator = document.createElement("span");
      indicator.className = "sort-indicator";
      indicator.textContent = dir === "asc" ? " ▲" : " ▼";
      th.appendChild(indicator);

      const tbody = table.querySelector("tbody");
      const rows = Array.from(tbody.querySelectorAll("tr"));
      rows.sort((a, b) => {
        const av = a.children[index]?.textContent.trim() || "";
        const bv = b.children[index]?.textContent.trim() || "";
        const cmp = av.localeCompare(bv, undefined, { numeric: true, sensitivity: "base" });
        return dir === "asc" ? cmp : -cmp;
      });
      rows.forEach((row) => tbody.appendChild(row));

      if (persist && storageKey) {
        safeSetStorage(storageKey, JSON.stringify({ sortIndex: th.dataset.sortIndex, dir }));
      }
    }

    headers.forEach((th) => {
      th.classList.add("sortable-col");
      th.addEventListener("click", () => {
        const dir = th.dataset.sortDir === "asc" ? "desc" : "asc";
        applySort(th, dir, true);
      });
    });

    if (storageKey) {
      const savedRaw = safeGetStorage(storageKey);
      if (savedRaw) {
        try {
          const saved = JSON.parse(savedRaw);
          const matchingTh = headers.find((h) => h.dataset.sortIndex === String(saved.sortIndex));
          if (matchingTh && (saved.dir === "asc" || saved.dir === "desc")) {
            applySort(matchingTh, saved.dir, false);
          }
        } catch (e) {}
      }
    }
  });
}

function updateWatchlistHeaderCounts() {
  const tbody = document.querySelector("#watchlist-table-wrap tbody");
  if (!tbody) return;
  const rows = Array.from(tbody.querySelectorAll("tr"));
  const unackCount = rows.filter((r) => r.getAttribute("data-acknowledged") !== "true").length;
  const totalCount = rows.length;

  const headerCount = document.getElementById("watchlist-header-count");
  if (headerCount) {
    headerCount.textContent = `(${unackCount} / ${totalCount})`;
  }
}

function setupWatchlistRowActions() {
  const wrap = document.getElementById("watchlist-table-wrap");
  if (!wrap) return;

  wrap.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form || !form.action) return;

    const isAck = form.action.includes("/acknowledge");
    const isUnack = form.action.includes("/unacknowledge");
    if (!isAck && !isUnack) return;

    event.preventDefault();

    const row = form.closest("tr");
    const submitBtn = form.querySelector("button[type=submit]");
    if (submitBtn) submitBtn.disabled = true;

    try {
      const resp = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json" },
        // Encode as the same application/x-www-form-urlencoded a native form submit
        // would use. A raw FormData body forces multipart/form-data, and a form with
        // no fields (e.g. an unfiltered watchlist row, which has no series_id input)
        // then serializes to a zero-part multipart body that python-multipart can't
        // parse, so every click 400s and falls back to a full-page submit.
        body: new URLSearchParams(new FormData(form)),
      });

      if (!resp.ok || resp.redirected) {
        if (resp.redirected && (resp.url.includes("/login") || !resp.headers.get("content-type")?.includes("application/json"))) {
          window.location.href = resp.url || "/login";
          return;
        }
        form.submit();
        return;
      }

      const data = await resp.json();
      if (!data.ok) {
        form.submit();
        return;
      }

      if (row) {
        if (isAck) {
          row.setAttribute("data-acknowledged", "true");
          row.dataset.acknowledged = "true";
          row.classList.add("row-acknowledged");
          form.action = form.action.replace("/acknowledge", "/unacknowledge");
          if (submitBtn) {
            submitBtn.textContent = "Watch";
            submitBtn.disabled = false;
          }
        } else if (watchlistMissing12 || watchlistMissingFirst) {
        watchlistHint.textContent = "No books match the active series filters.";
      } else {
          row.setAttribute("data-acknowledged", "false");
          row.dataset.acknowledged = "false";
          row.classList.remove("row-acknowledged");
          form.action = form.action.replace("/unacknowledge", "/acknowledge");
          if (submitBtn) {
            submitBtn.textContent = "Acknowledge";
            submitBtn.disabled = false;
          }
        }

        applyCombinedVisibility();
        updateWatchlistHeaderCounts();
      }
    } catch (err) {
      form.submit();
    }
  });

  const ackAllForm = document.getElementById("acknowledge-all-form");
  if (ackAllForm) {
    ackAllForm.removeAttribute("onsubmit");
    ackAllForm.addEventListener("submit", async (event) => {
      const confirmMsg = ackAllForm.dataset.confirmMsg;
      if (confirmMsg && !window.confirm(confirmMsg)) {
        event.preventDefault();
        return;
      }

      event.preventDefault();

      const submitBtn = ackAllForm.querySelector("button[type=submit]");
      if (submitBtn) submitBtn.disabled = true;

      try {
        const resp = await fetch(ackAllForm.action, {
          method: "POST",
          headers: { "Accept": "application/json" },
          body: new URLSearchParams(new FormData(ackAllForm)),
        });

        if (!resp.ok || resp.redirected) {
          if (resp.redirected && (resp.url.includes("/login") || !resp.headers.get("content-type")?.includes("application/json"))) {
            window.location.href = resp.url || "/login";
            return;
          }
          HTMLFormElement.prototype.submit.call(ackAllForm);
          return;
        }

        const data = await resp.json();
        if (!data.ok) {
          HTMLFormElement.prototype.submit.call(ackAllForm);
          return;
        }
        const ackedSet = new Set((data.acknowledged_ids || []).map(String));

        const tbody = wrap.querySelector("tbody");
        if (tbody) {
          tbody.querySelectorAll("tr").forEach((row) => {
            const bId = row.getAttribute("data-book-id");
            if (ackedSet.has(bId)) {
              row.setAttribute("data-acknowledged", "true");
              row.dataset.acknowledged = "true";
              row.classList.add("row-acknowledged");
              const form = row.querySelector("form");
              if (form) {
                form.action = form.action.replace("/acknowledge", "/unacknowledge");
                const btn = form.querySelector("button[type=submit]");
                if (btn) {
                  btn.textContent = "Watch";
                  btn.disabled = false;
                }
              }
            }
          });
        }

        applyCombinedVisibility();
        updateWatchlistHeaderCounts();
      } catch (err) {
        HTMLFormElement.prototype.submit.call(ackAllForm);
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }
}

function safeGetStorage(key) {
  try {
    return localStorage.getItem(key);
  } catch (e) {
    return null;
  }
}

function safeSetStorage(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {}
}

function setupWatchlistFilterChips() {
  const stateIsland = document.getElementById("state-chip-island");
  const actionIsland = document.getElementById("action-chip-island");
  const seriesIsland = document.getElementById("series-chip-island");
  if (!stateIsland && !actionIsland && !seriesIsland) return;

  watchlistMissing12 = safeGetStorage(WATCHLIST_MISSING_1_2_KEY) === "true";
  watchlistMissingFirst = safeGetStorage(WATCHLIST_MISSING_FIRST_KEY) === "true";
  const storedMax = parseInt(safeGetStorage(WATCHLIST_MAX_MISSING_KEY) || "2", 10);
  watchlistMaxMissing = Number.isFinite(storedMax) && storedMax >= 1 ? storedMax : 2;

  const validState = ["all", "in_library", "not_in_library"];

  const storedLastState = safeGetStorage(WATCHLIST_LAST_STATE_FILTER_KEY);
  if (storedLastState && validState.includes(storedLastState)) {
    watchlistLastStateFilter = storedLastState;
  }

  const stored = safeGetStorage(WATCHLIST_LIB_FILTER_KEY);
  if (stored) {
    if (validState.includes(stored)) {
      watchlistLibraryFilter = stored;
      watchlistLastStateFilter = stored;
      safeSetStorage(WATCHLIST_LAST_STATE_FILTER_KEY, watchlistLastStateFilter);
    } else if (isWatchlistActionFilter(stored)) {
      watchlistLibraryFilter = normalizeWatchlistFilter(stored);
    }
  }

  function updateActiveChip() {
    const isActionFilter = isWatchlistActionFilter(watchlistLibraryFilter);

    const filterControls = document.getElementById("watchlist-filter-controls");
    if (filterControls) {
      filterControls.classList.toggle("deemphasized", isActionFilter);
    }

    if (stateIsland) {
      stateIsland.querySelectorAll(".filter-chip").forEach((btn) => {
        const f = btn.getAttribute("data-filter");
        btn.classList.toggle("active", !isActionFilter && f === watchlistLibraryFilter);
      });
    }

    if (actionIsland) {
      actionIsland.querySelectorAll(".filter-chip").forEach((btn) => {
        const f = btn.getAttribute("data-filter");
        const match = normalizeWatchlistFilter(f) === normalizeWatchlistFilter(watchlistLibraryFilter);
        btn.classList.toggle("active", match);
      });
    }

    if (seriesIsland) {
      seriesIsland.querySelectorAll(".filter-chip").forEach((btn) => {
        const f = btn.getAttribute("data-series-filter");
        const isActive = (f === "missing_1_2" && watchlistMissing12) || (f === "missing_first" && watchlistMissingFirst);
        btn.classList.toggle("active", isActive);
        btn.setAttribute("aria-pressed", isActive ? "true" : "false");
      });
    }
  }

  updateActiveChip();

  function handleFilterClick(filter) {
    const isClickedAction = isWatchlistActionFilter(filter);

    if (isClickedAction) {
      const isAlreadyActive = normalizeWatchlistFilter(watchlistLibraryFilter) === normalizeWatchlistFilter(filter);
      if (isAlreadyActive) {
        // Toggle off back to last state filter
        watchlistLibraryFilter = watchlistLastStateFilter;
      } else if (watchlistMissing12 || watchlistMissingFirst) {
        watchlistHint.textContent = "No books match the active series filters.";
      } else {
        watchlistLibraryFilter = normalizeWatchlistFilter(filter);
      }
    } else {
      // Clicked a state filter in the upper island
      watchlistLibraryFilter = filter;
      watchlistLastStateFilter = filter;
      safeSetStorage(WATCHLIST_LAST_STATE_FILTER_KEY, watchlistLastStateFilter);
    }

    safeSetStorage(WATCHLIST_LIB_FILTER_KEY, watchlistLibraryFilter);
    updateActiveChip();
    applyCombinedVisibility();
  }

  if (stateIsland) {
    stateIsland.addEventListener("click", (event) => {
      const btn = event.target.closest(".filter-chip");
      if (!btn) return;
      const filter = btn.getAttribute("data-filter");
      if (filter) handleFilterClick(filter);
    });
  }

  if (actionIsland) {
    actionIsland.addEventListener("click", (event) => {
      const btn = event.target.closest(".filter-chip");
      if (!btn) return;
      const filter = btn.getAttribute("data-filter");
      if (filter) handleFilterClick(filter);
    });
  }

  if (seriesIsland) {
    const maxSelect = document.getElementById("series-max-missing-select");
    if (maxSelect) {
      maxSelect.addEventListener("mousedown", (event) => event.stopPropagation());
      maxSelect.addEventListener("click", (event) => event.stopPropagation());
      maxSelect.addEventListener("change", (event) => {
        event.stopPropagation();
        const val = parseInt(maxSelect.value, 10);
        if (Number.isFinite(val) && val >= 1) {
          watchlistMaxMissing = val;
          safeSetStorage(WATCHLIST_MAX_MISSING_KEY, String(watchlistMaxMissing));
          applyCombinedVisibility();
        }
      });
    }

    seriesIsland.addEventListener("click", (event) => {
      if (event.target.closest("#series-max-missing-select")) return;
      const btn = event.target.closest(".filter-chip");
      if (!btn) return;
      const filter = btn.getAttribute("data-series-filter");
      if (filter === "missing_1_2") {
        watchlistMissing12 = !watchlistMissing12;
        safeSetStorage(WATCHLIST_MISSING_1_2_KEY, watchlistMissing12 ? "true" : "false");
      } else if (filter === "missing_first") {
        watchlistMissingFirst = !watchlistMissingFirst;
        safeSetStorage(WATCHLIST_MISSING_FIRST_KEY, watchlistMissingFirst ? "true" : "false");
      } else {
        return;
      }
      updateActiveChip();
      applyCombinedVisibility();
    });
  }
}

// Dashboard and Watchlist each have their own "Hide acknowledged" checkbox,
// with independent remembered preferences — toggling one shouldn't silently
// change what the other page shows. Each template's checkbox carries its own
// data-storage-key; the two pages never render at the same time, so a single
// module-level hideAcknowledged variable is still fine at runtime.
function setupAcknowledgedToggle() {
  const checkbox = document.getElementById("hide-acknowledged-toggle");
  if (!checkbox) return;

  const storageKey = checkbox.dataset.storageKey;
  const stored = safeGetStorage(storageKey);
  hideAcknowledged = stored === null ? true : stored === "true";
  checkbox.checked = hideAcknowledged;
  applyCombinedVisibility();

  checkbox.addEventListener("change", () => {
    hideAcknowledged = checkbox.checked;
    safeSetStorage(storageKey, hideAcknowledged ? "true" : "false");

    const isActionFilter = isWatchlistActionFilter(watchlistLibraryFilter);
    if (isActionFilter) {
      watchlistLibraryFilter = "all";
      watchlistLastStateFilter = "all";
      safeSetStorage(WATCHLIST_LIB_FILTER_KEY, "all");
      safeSetStorage(WATCHLIST_LAST_STATE_FILTER_KEY, "all");
      const filterControls = document.getElementById("watchlist-filter-controls");
      if (filterControls) filterControls.classList.remove("deemphasized");
      const stateIsland = document.getElementById("state-chip-island");
      if (stateIsland) {
        stateIsland.querySelectorAll(".filter-chip").forEach((btn) => {
          btn.classList.toggle("active", btn.getAttribute("data-filter") === "all");
        });
      }
      const actionIsland = document.getElementById("action-chip-island");
      if (actionIsland) {
        actionIsland.querySelectorAll(".filter-chip").forEach((btn) => {
          btn.classList.remove("active");
        });
      }
    }

    applyCombinedVisibility();
  });
}

function setupAbsScanStatus() {
  const scanBtn = document.getElementById("abs-scan-btn");
  const progressContainer = document.getElementById("abs-progress-container");
  const progressBar = document.getElementById("abs-progress-bar");
  const progressMsg = document.getElementById("abs-progress-msg");
  const lastScanned = document.getElementById("abs-last-scanned");
  const lastScannedTime = document.getElementById("abs-last-scanned-time");
  const scanForm = document.getElementById("abs-scan-form");

  if (!scanBtn || !progressContainer) return;

  let pollInterval = null;

  function setButtonScanning(scanning) {
    scanBtn.disabled = scanning;
    scanBtn.style.opacity = scanning ? "0.6" : "";
    scanBtn.style.cursor = scanning ? "not-allowed" : "";
    scanBtn.textContent = scanning ? "⏳ Scan in progress..." : "🔄 Scan library now";
  }

  function updateProgressUI(data) {
    const isScanning = Boolean(data.scanning);
    const progress = data.progress || {};

    setButtonScanning(isScanning);

    if (isScanning) {
      progressContainer.style.display = "";
      if (lastScanned) lastScanned.style.display = "none";
      const pct = typeof progress.percent === "number" ? progress.percent : 15;
      if (progressBar) progressBar.style.width = pct + "%";
      if (progressMsg) progressMsg.textContent = progress.message || "Library scan in progress...";
    } else {
      if (progressBar) progressBar.style.width = "100%";
      if (progressMsg && progress.message) progressMsg.textContent = progress.message;

      setTimeout(() => {
        progressContainer.style.display = "none";
      }, 1500);

      if (data.last_scanned_at) {
        if (lastScannedTime) lastScannedTime.textContent = data.last_scanned_at;
        if (lastScanned) lastScanned.style.display = "";
      }
      stopPolling();
    }
  }

  async function pollStatus() {
    try {
      const resp = await fetch("/account/library-status/progress", {
        headers: { "Accept": "application/json" },
      });
      if (!resp.ok) {
        stopPolling();
        return;
      }
      const data = await resp.json();
      updateProgressUI(data);
    } catch (e) {
      // Network hiccup; keep polling
    }
  }

  function startPolling() {
    if (pollInterval) return;
    pollStatus();
    pollInterval = setInterval(pollStatus, 1500);
  }

  function stopPolling() {
    if (pollInterval) {
      clearInterval(pollInterval);
      pollInterval = null;
    }
  }

  if (scanBtn.disabled) {
    startPolling();
  }

  if (scanForm) {
    scanForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      setButtonScanning(true);
      progressContainer.style.display = "";
      if (progressBar) progressBar.style.width = "5%";
      if (progressMsg) progressMsg.textContent = "Connecting to Audiobookshelf...";
      if (lastScanned) lastScanned.style.display = "none";

      try {
        const resp = await fetch(scanForm.action, {
          method: "POST",
          headers: { "Accept": "application/json" },
        });
        if (!resp.ok && resp.status !== 303) {
          throw new Error(`HTTP ${resp.status}`);
        }
      } catch (err) {
        scanForm.submit();
        return;
      }
      startPolling();
    });
  }
}

function setupSeriesAbsWatcher() {
  const statusWrap = document.getElementById("abs-series-status-wrap");
  if (!statusWrap) return;

  const returnTo = window.location.pathname;
  const initialLastScanned = statusWrap.getAttribute("data-last-scanned") || "";
  let wasScanning = statusWrap.getAttribute("data-scanning") === "true";
  let pollTimer = null;
  let isChecking = false;

  async function checkStatus() {
    if (isChecking) return;
    isChecking = true;
    try {
      const resp = await fetch("/account/library-status/progress", {
        headers: { "Accept": "application/json" },
        cache: "no-store",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      const isScanning = Boolean(data.scanning);
      const actionWrap = document.getElementById("abs-series-action-wrap");

      if (isScanning) {
        wasScanning = true;
        if (actionWrap) {
          const pct = data.progress && typeof data.progress.percent === "number" ? ` (${data.progress.percent}%)` : "";
          actionWrap.innerHTML = `<a href="/account/integrations?return_to=${encodeURIComponent(returnTo)}">⏳ ABS scanning${pct}...</a>`;
        }
        if (!pollTimer) {
          pollTimer = setInterval(checkStatus, 3000);
        }
      } else if (watchlistMissing12 || watchlistMissingFirst) {
        watchlistHint.textContent = "No books match the active series filters.";
      } else {
        if (pollTimer) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
        if (wasScanning || (data.last_scanned_at && data.last_scanned_at !== initialLastScanned && initialLastScanned !== "")) {
          window.location.reload();
        }
      }
    } catch (e) {
      // Keep checking
    } finally {
      isChecking = false;
    }
  }

  if (wasScanning) {
    pollTimer = setInterval(checkStatus, 3000);
  } else {
    checkStatus();
  }

  window.addEventListener("pageshow", function () {
    checkStatus();
  });
}

function setupIntegrationsMenuLink() {
  const link = document.getElementById("integrations-menu-link");
  if (!link) return;
  if (window.location.pathname !== "/account/integrations") {
    const currentLoc = window.location.pathname + window.location.search;
    link.href = `/account/integrations?return_to=${encodeURIComponent(currentLoc)}`;
  }
}

function initApp() {
  setupPushButton();
  setupMenus();
  setupThemeToggle();
  setupWatchlistFilterChips();
  setupAcknowledgedToggle();
  setupTopbarSearchFilter();
  setupSortableTables();
  setupWatchlistRowActions();
  setupAbsScanStatus();
  setupSeriesAbsWatcher();
  setupIntegrationsMenuLink();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initApp);
} else {
  initApp();
}
