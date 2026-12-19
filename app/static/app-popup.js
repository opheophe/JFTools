"use strict";

// ---- collapsible cards (shared by every page) -------------------------------

const CARDS_KEY = "jftools.cards";

function loadCardState() {
  try {
    const s = JSON.parse(localStorage.getItem(CARDS_KEY));
    return s && typeof s === "object" ? s : {};
  } catch (e) {
    return {};
  }
}

function saveCardState(state) {
  try { localStorage.setItem(CARDS_KEY, JSON.stringify(state)); } catch (e) {}
}

// Clicking a card's title collapses/expands it. The collapsed state is saved
// per page + card (card id when present, otherwise its document order).
function initCollapsibleCards() {
  const page = window.location.pathname;
  const state = loadCardState();

  document.querySelectorAll("section.card").forEach((card, i) => {
    const header = card.querySelector(":scope > h2");
    if (!header) return;

    const storeKey = page + "|" + (card.id || "idx" + i);
    const collapsed = !!state[storeKey];

    const apply = (on) => {
      card.classList.toggle("collapsed", on);
      header.setAttribute("aria-expanded", on ? "false" : "true");
    };
    apply(collapsed);

    header.setAttribute("role", "button");
    header.setAttribute("tabindex", "0");

    const toggle = () => {
      const now = !card.classList.contains("collapsed");
      apply(now);
      if (now) state[storeKey] = 1; else delete state[storeKey];
      saveCardState(state);
    };

    header.addEventListener("click", toggle);
    header.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggle();
      }
    });
  });
}

document.addEventListener("DOMContentLoaded", () => {
  jfNotifInit();
  highlightNav();
  bindSettings();
  initCollapsibleCards();
  window.addEventListener("resize", hidePopup);
  window.addEventListener("scroll", hidePopup, true);
  checkUpdateDot();
  startWatchDot();
  if (document.getElementById("activity-body")) {
    refreshActivity();  // always load once when the page opens
    activityLive.apply(activityLive.stored(), false);
  }
});

// ---- hover popup (shared by Users / Libraries / Movie Match) ----------------

const ITEM_CACHE = new Map();
const POPUP_ANCHORS = new Map();  // popup key -> element (current render)
const POPUP_DESCS = new Map();    // popup key -> descriptor (current render)
let popupNode = null;
let popupTimer = null;
let popupHide = null;
let popupKey = null;

function popupKeyOf(desc) {
  return desc.key || desc.itemId;
}

function fmtRuntime(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? h + "h " + m + "m" : m + "m";
}

function chip(text, cls) {
  return el("span", { class: "chip" + (cls ? " " + cls : ""), text });
}

function popImg(ref, kind, w, cls) {
  if (!ref || !ref.item_id) return null;
  let url = "/api/media/image/" + encodeURIComponent(ref.item_id) + "?kind=" + kind + "&w=" + w;
  if (ref.tag) url += "&tag=" + encodeURIComponent(ref.tag);
  return el("img", { class: cls, src: url, alt: "" });
}

function loadItem(itemId, userId) {
  if (!ITEM_CACHE.has(itemId)) {
    let url = "/api/media/item/" + encodeURIComponent(itemId);
    if (userId) url += "?user_id=" + encodeURIComponent(userId);
    ITEM_CACHE.set(itemId,
      getJSON(url)
        .then((d) => (d && d.ok ? d : null))
        .catch(() => null));
  }
  return ITEM_CACHE.get(itemId);
}

function hidePopup() {
  clearTimeout(popupTimer);
  clearTimeout(popupHide);
  if (popupNode) popupNode.hidden = true;
  popupKey = null;
}

function scheduleHide() {
  clearTimeout(popupHide);
  popupHide = setTimeout(hidePopup, 300);
}

function ensurePopup() {
  if (popupNode) return popupNode;
  popupNode = el("div", { class: "pop" });
  popupNode.hidden = true;
  popupNode.addEventListener("mouseenter", () => clearTimeout(popupHide));
  popupNode.addEventListener("mouseleave", scheduleHide);
  document.body.appendChild(popupNode);
  return popupNode;
}

function positionPopup(anchor) {
  if (!popupNode) return;
  const r = anchor.getBoundingClientRect();
  const w = popupNode.offsetWidth;
  const h = popupNode.offsetHeight;
  let left = Math.round(r.left + r.width / 2 - w / 2);
  left = Math.max(10, Math.min(left, window.innerWidth - w - 10));
  let top = Math.round(r.bottom + 8);
  if (top + h > window.innerHeight - 10) top = Math.max(10, r.top - h - 8);
  popupNode.style.left = left + "px";
  popupNode.style.top = top + "px";
}

function renderPopup(resp, desc) {
  if (!popupNode) return;
  popupNode.innerHTML = "";
  const inner = el("div", { class: "pop-inner" });

  if (!resp || !resp.item) {
    inner.appendChild(el("div", { class: "muted", text: "No details available." }));
    popupNode.appendChild(inner);
    return;
  }

  const item = resp.item;
  const imgs = item.images || {};

  // Wide banner: episode still for episodes, otherwise the backdrop.
  const wideRef = (item.type === "Episode" && imgs.thumb) || imgs.backdrop || imgs.primary;
  const wideKind = (item.type === "Episode" && imgs.thumb)
    ? "Thumb" : (imgs.backdrop ? "Backdrop" : "Primary");
  const wide = popImg(wideRef, wideKind, 800, "pop-wide");
  if (wide) inner.appendChild(wide);

  inner.appendChild(el("div", { class: "pop-title", text: item.name }));

  const sub = [];
  if (item.series) sub.push(item.series);
  if (item.season && item.episode != null) {
    sub.push("S" + String(item.season).padStart(2, "0") + "E" + String(item.episode).padStart(2, "0"));
  }
  const yr = item.year || (item.premiere ? fmtDate(item.premiere).slice(0, 10) : "");
  if (yr) sub.push(yr);
  const subline = sub.join(" · ");
  if (subline) inner.appendChild(el("div", { class: "muted pop-sub", text: subline }));

  const chips = el("div", { class: "pop-chips" });
  if (item.community_rating) chips.appendChild(chip("★ " + Number(item.community_rating).toFixed(1), "chip-rating"));
  if (item.critic_rating) chips.appendChild(chip("Critics " + item.critic_rating + "%", "chip-critics"));
  if (item.official_rating) chips.appendChild(chip(item.official_rating));
  if (item.runtime_s) chips.appendChild(chip(fmtRuntime(item.runtime_s)));
  if (item.studios && item.studios.length) chips.appendChild(chip(item.studios[0]));
  if (chips.children.length) inner.appendChild(chips);

  if (item.genres && item.genres.length) {
    inner.appendChild(el("div", { class: "muted pop-genres", text: item.genres.join(" · ") }));
  }

  if (item.overview) {
    inner.appendChild(el("div", { class: "pop-overview", text: item.overview }));
  }

  const credits = [];
  if (item.directors && item.directors.length) credits.push("Dir. " + item.directors.join(", "));
  if (item.cast && item.cast.length) credits.push(item.cast.join(", "));
  if (credits.length) inner.appendChild(el("div", { class: "muted pop-credits", text: credits.join(" — ") }));

  // Live playback position (only when the item is being watched right now).
  const a = desc.live;
  if (a) {
    const live = el("div", { class: "pop-live" });
    live.appendChild(el("div", { class: "progress" }, [
      el("div", { class: "progress-fill", style: "width:" + a.pct + "%" }),
    ]));
    live.appendChild(el("div", {
      class: "muted",
      text: (a.paused ? "Paused" : "Playing") + " · " + fmtHM(a.pos_s) + " of " + fmtHM(a.total_s),
    }));
    inner.appendChild(live);
  }

  const links = el("div", { class: "pop-links" });
  // Prefer the exact IMDb title when Jellyfin knows it; otherwise fall back to
  // an IMDb search by the series/movie name and year.
  const imdbId = String(item.imdb || "").trim();
  const imdbTitle = item.series || item.name || "";
  const imdbHref = /^tt\d+$/i.test(imdbId)
    ? "https://www.imdb.com/title/" + imdbId.toLowerCase() + "/"
    : "https://www.imdb.com/find/?q=" + encodeURIComponent(imdbTitle + (yr ? " " + yr : ""));
  links.appendChild(el("a", {
    class: "pop-link",
    href: imdbHref,
    target: "_blank",
    rel: "noopener",
    text: "IMDb",
    title: imdbId ? "Open on IMDb" : "Search IMDb for " + imdbTitle,
  }));
  if (resp.jellyfin_url && item.name) {
    const href = resp.jellyfin_url.replace(/\/+$/, "") + "/web/#/details?id=" + encodeURIComponent(desc.itemId);
    links.appendChild(el("a", { class: "pop-link", href: href, target: "_blank", rel: "noopener", text: "Open in Jellyfin" }));
  }
  if ((item.type === "Movie" || item.type === "Video") && resp.radarr_url) {
    links.appendChild(el("a", {
      class: "pop-link",
      href: resp.radarr_link || arrSearchHref(resp.radarr_url, item.name),
      target: "_blank",
      rel: "noopener",
      text: "Radarr",
    }));
  } else if ((item.type === "Series" || item.type === "Episode") && resp.sonarr_url) {
    links.appendChild(el("a", {
      class: "pop-link",
      href: resp.sonarr_link || arrSearchHref(resp.sonarr_url, item.series || item.name),
      target: "_blank",
      rel: "noopener",
      text: "Sonarr",
    }));
  }
  if (links.children.length) inner.appendChild(links);

  popupNode.appendChild(inner);
}

// Player popup: one reusable window per session, so clicking Play again on
// another file (or another subtitle track) navigates that window instead of
// stacking a new one per click. Must be called straight from a click handler,
// or the browser blocks the popup.
const PLAY_WINDOW = "jftools-play";

function playVideo(path, track) {
  if (!path) return;
  let url = "/play?path=" + encodeURIComponent(path);
  if (track) url += "&track=" + encodeURIComponent(track);
  window.open(
    url,
    PLAY_WINDOW,
    "width=1180,height=720,menubar=no,toolbar=no,location=no,status=no,resizable=yes,scrollbars=no"
  );
}

// Each resync reports on its own, so the Sync pill can show which target worked.
async function resyncLibrary(path) {
  try {
    const data = await postJSON("/api/media/rescan", "path=" + encodeURIComponent(path));
    if (!data.ok) return { ok: false, text: data.error || "Rescan failed" };
    if (data.missing) {
      return { ok: false, missing: true, text: data.message || "File missing — removed" };
    }
    return { ok: true, text: "Rescan started" };
  } catch (err) {
    return { ok: false, text: "Rescan failed" };
  }
}

// Ask Jellyfin itself to re-probe the item (metadata and media streams).
async function resyncJellyfin(path, itemId) {
  try {
    const body = "path=" + encodeURIComponent(path) +
      (itemId ? "&item_id=" + encodeURIComponent(itemId) : "");
    const data = await postJSON("/api/media/sync", body);
    if (!data.ok) return { ok: false, text: data.error || "Jellyfin sync failed" };
    if (data.missing) {
      return { ok: false, missing: true, text: data.message || "File missing — removed" };
    }
    if (data.row) setTimeout(() => applyRefreshedRow(path, data.row), 4200);
    return { ok: true, text: "Jellyfin refresh started" };
  } catch (err) {
    return { ok: false, text: "Jellyfin sync failed" };
  }
}

// Merge a refreshed Jellyfin row into whichever table carries the shared rows.
function applyRefreshedRow(path, row) {
  if (!path || !row) return;
  const update = (rows) => (rows || []).filter((r) => r.path === path).map((r) => Object.assign(r, row)).length;
  if (typeof ID !== "undefined" && ID && update(ID.rows)) {
    if (typeof idBuildNameCounts === "function") idBuildNameCounts();
    if (typeof renderIdTable === "function") renderIdTable();
  }
  if (typeof SE !== "undefined" && SE && update(SE.rows)) {
    if (typeof renderSeTable === "function") renderSeTable();
  }
}

// Drop a row the server removed because its file is gone, from whichever
// table is showing the shared Movie Match rows.
function dropMissingRow(path) {
  if (!path) return;
  if (typeof ID !== "undefined" && ID) {
    const before = (ID.rows || []).length;
    ID.rows = (ID.rows || []).filter((r) => r.path !== path);
    if (ID.rows.length !== before) {
      if (typeof idBuildNameCounts === "function") idBuildNameCounts();
      if (typeof renderIdTable === "function") renderIdTable();
    }
  }
  if (typeof SE !== "undefined" && SE) {
    const before = (SE.rows || []).length;
    SE.rows = (SE.rows || []).filter((r) => r.path !== path);
    if (SE.scans) delete SE.scans[path];
    if (SE.rows.length !== before && typeof renderSeTable === "function") renderSeTable();
  }
}

// Ask Radarr or Sonarr to rescan one movie/series for a single file path.
async function resyncArr(path, kind) {
  const label = kind === "radarr" ? "Radarr" : "Sonarr";
  try {
    const body = "kind=" + encodeURIComponent(kind) + "&path=" + encodeURIComponent(path);
    const data = await postJSON("/api/arr/rescan", body);
    return data.ok
      ? { ok: true, text: label + " rescan started" }
      : { ok: false, text: data.error || (label + " rescan failed") };
  } catch (err) {
    return { ok: false, text: label + " rescan failed" };
  }
}

function resyncRadarr(path) { return resyncArr(path, "radarr"); }
function resyncSonarr(path) { return resyncArr(path, "sonarr"); }

// A media rescan updates the server-side store, so mirror the fresh entry into
// the page's data: the Subtitles and Audio columns then show it straight away
// instead of waiting for a reload (SE comes from search.js and is absent on the
// Movie Match page, which has no scan columns).
function applyScanEntry(path, entry) {
  if (!entry || typeof SE === "undefined" || !SE.scans) return;
  SE.scans[path] = entry;
  renderSeTable();
}

async function resyncTracks(path) {
  try {
    const data = await postJSON("/api/subtitles/rescan", "path=" + encodeURIComponent(path));
    if (!data.ok) return { ok: false, text: data.error || "Rescan failed" };
    const e = data.entry || {};
    applyScanEntry(path, data.entry);
    if (e.folder) return { ok: true, text: "series folder, nothing to probe" };
    if (e.error) return { ok: false, text: e.error };
    const subs = (e.subs || []).length;
    const audio = (e.audio || []).length;
    const subsLabel = subs + (subs === 1 ? " sub" : " subs");
    const audioLabel = audio + (audio === 1 ? " audio track" : " audio tracks");
    return { ok: true, text: subsLabel + ", " + audioLabel };
  } catch (err) {
    return { ok: false, text: "Rescan failed" };
  }
}

// One target at a time, from the Sync menu: the item reports its own result.
async function resyncOne(node, path, run, busyText) {
  if (node.dataset.busy) return;
  node.dataset.busy = "1";
  const prev = node.textContent;
  node.textContent = busyText;
  const result = await run(path);
  node.textContent = (result.ok ? "✓ " : "✗ ") + result.text;
  node.title = result.text;
  if (result.missing) setTimeout(() => dropMissingRow(path), 1500);
  setTimeout(() => {
    node.textContent = prev;
    node.title = "";
    delete node.dataset.busy;
  }, 2500);
}

// The Sync pill: every target, each marked so a failure is visible.
async function resyncBoth(node, r, arr) {
  const path = r && r.path;
  if (!path || node.dataset.busy) return;
  node.dataset.busy = "1";
  const prev = node.textContent;
  node.textContent = "Syncing…";
  const targets = [
    ["Library", resyncLibrary(path)],
    ["Jellyfin", resyncJellyfin(path, r.id)],
    ["Tracks", resyncTracks(path)],
  ];
  const isMovie = r.type === "Movie" || r.type === "Video";
  const isTv = r.type === "Series" || r.type === "Episode";
  if (isMovie && arr.radarr) targets.push(["Radarr", resyncRadarr(path)]);
  if (isTv && arr.sonarr) targets.push(["Sonarr", resyncSonarr(path)]);
  const results = await Promise.all(targets.map((t) => t[1]));
  const mark = (res) => (res.ok ? "✓" : "✗");
  node.textContent = results.map((res, i) => mark(res) + " " + targets[i][0]).join(" · ");
  node.title = targets.map((t, i) => t[0] + ": " + results[i].text).join(" · ");
  if (results.some((res) => res && res.missing)) {
    setTimeout(() => dropMissingRow(path), 1500);
  }
  setTimeout(() => {
    node.textContent = prev;
    node.title = "";
    delete node.dataset.busy;
  }, 4000);
}

function showPopup(desc, anchor) {
  const node = ensurePopup();
  const key = popupKeyOf(desc);
  popupKey = key;
  node.hidden = false;
  node.innerHTML = "";
  node.appendChild(el("div", { class: "pop-inner muted", text: "Loading…" }));
  positionPopup(anchor);
  loadItem(desc.itemId, desc.userId).then((resp) => {
    if (popupKey !== key) return;
    renderPopup(resp, desc);
    positionPopup(anchor);
  });
}

function registerPopup(anchor, desc) {
  const key = popupKeyOf(desc);
  POPUP_ANCHORS.set(key, anchor);
  POPUP_DESCS.set(key, desc);
  anchor.addEventListener("mouseenter", () => {
    clearTimeout(popupHide);
    clearTimeout(popupTimer);
    popupTimer = setTimeout(() => showPopup(desc, anchor), 220);
  });
  anchor.addEventListener("mouseleave", () => {
    clearTimeout(popupTimer);
    scheduleHide();
  });
}

// Re-anchor an open popup after a table re-render (call from render code, after
// the new rows are built, so the popup survives live refreshes).
function reattachOpenPopup() {
  if (!popupKey) return;
  const anchor = POPUP_ANCHORS.get(popupKey);
  const desc = POPUP_DESCS.get(popupKey);
  if (anchor && desc) showPopup(desc, anchor);
  else hidePopup();
}
