"use strict";

// Silences "Uncaught (in promise) TypeError: NetworkError …" console noise the
// browser emits when it aborts an in-flight fetch on refresh/navigation. Real
// errors are already caught and surfaced by their callers, so only abort /
// network-error rejections (which have no meaningful handler in that case) are
// swallowed here.
window.addEventListener("unhandledrejection", (e) => {
  const r = e.reason;
  const msg = String((r && r.message) || r || "");
  if (r && (r.name === "AbortError" || /networkerror/i.test(msg))) {
    e.preventDefault();
  }
});

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else node.setAttribute(k, v);
    }
  }
  (children || []).forEach((c) => node.appendChild(c));
  return node;
}

function renderResult(container, data) {
  container.hidden = false;
  container.innerHTML = "";

  if (data.error) {
    container.appendChild(el("p", { class: "error", text: data.error }));
    return;
  }

  if (data.title) container.appendChild(el("h3", { text: data.title }));

  if (data.type === "kv") {
    const grid = el("div", { class: "kv" });
    data.items.forEach(([k, v]) => {
      grid.appendChild(el("span", { class: "k", text: k }));
      grid.appendChild(el("span", { text: v === null || v === undefined ? "" : String(v) }));
    });
    container.appendChild(grid);
  } else {
    container.appendChild(el("p", { class: "muted", text: data.message || "Done." }));
  }
}

async function requestJSON(url, opts) {
  const resp = await fetch(url, opts);
  if (resp.status === 401) {
    window.location.href = "/login";
    throw new Error("Not authenticated");
  }
  return resp.json();
}

async function postJSON(url, body) {
  const opts = body
    ? { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body }
    : { method: "POST" };
  return requestJSON(url, opts);
}

async function getJSON(url) {
  return requestJSON(url);
}

// ---- shared utilities -------------------------------------------------------

function fmtAgo(ts) {
  if (!ts) return "never";
  const d = Math.max(0, Math.round((Date.now() / 1000) - ts));
  if (d < 60) return d + "s ago";
  const m = Math.floor(d / 60);
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  if (h < 24) return h + "h ago";
  return Math.floor(h / 24) + "d ago";
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "—";
  const p = (n) => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
         " " + p(d.getHours()) + ":" + p(d.getMinutes());
}

function fmtHM(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  const p = (n) => String(n).padStart(2, "0");
  return p(Math.floor(s / 3600)) + ":" + p(Math.floor((s % 3600) / 60));
}

// "Series S01E02" line shown under an item's name in lists. Prefers Jellyfin's
// season/episode numbers when the row carries them, otherwise parses the file
// name the way the media scan and OpenSubtitles search do (S01E02 / 1x02).
function episodeSubLine(r) {
  if (!r || r.type !== "Episode") return "";
  let season = r.season;
  let number = r.episode;
  if (season == null || number == null) {
    const text = r.file || r.path || "";
    const m = /[sS](\d{1,2})[eE](\d{1,2})/.exec(text)
      || /(?:^|[^0-9])(\d{1,2})[xX](\d{2})(?:[^0-9]|$)/.exec(text);
    if (!m) return "";
    season = m[1];
    number = m[2];
  }
  const code = "S" + String(season).padStart(2, "0") + "E" + String(number).padStart(2, "0");
  return r.series ? r.series + " " + code : code;
}

// Shared "Updated … / Refreshing… / Update failed" label (Users + Libraries).
function renderSyncLabel(elementId, opts) {
  const elU = document.getElementById(elementId);
  if (!elU) return;
  if (opts.fetching) {
    elU.textContent = "Refreshing…";
    elU.className = "muted";
    return;
  }
  if (opts.error) {
    elU.textContent = "Update failed: " + opts.error;
    elU.className = "error";
    return;
  }
  const prefix = opts.live ? "Live · " : "";
  elU.textContent = prefix + (opts.lastSync ? "Updated " + fmtAgo(opts.lastSync) : "Not updated yet");
  elU.className = "muted";
}

// Shared "Live" auto-refresh toggle: persists its state and polls onTick.
function LiveToggle(checkboxId, storageKey, interval, onTick) {
  const cb = document.getElementById(checkboxId);
  let timer = null;

  function enabled() { return !!(cb && cb.checked); }
  function stop() {
    if (timer) { clearInterval(timer); timer = null; }
  }
  function start() {
    stop();
    if (!enabled()) return;
    timer = setInterval(() => { if (!document.hidden) onTick(); }, interval);
  }
  function apply(on, persist) {
    if (cb) cb.checked = on;
    if (persist) {
      try { localStorage.setItem(storageKey, on ? "1" : "0"); } catch (e) {}
    }
    if (on) start(); else stop();
  }
  function stored() {
    try { return localStorage.getItem(storageKey) === "1"; } catch (e) { return false; }
  }

  if (cb) cb.addEventListener("change", () => apply(cb.checked, true));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && enabled()) onTick();
  });
  return { apply, stored, enabled, stop };
}

// Highlight the nav link for the current page.
function highlightNav() {
  const path = window.location.pathname;
  document.querySelectorAll(".topbar nav a").forEach((a) => {
    if (a.getAttribute("href") === path) a.classList.add("active");
  });
}

