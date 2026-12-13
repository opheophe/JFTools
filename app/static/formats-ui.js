"use strict";

// ---- rendering -------------------------------------------------------------

function foBadge(cls, text, title) {
  return el("span", { class: "fmt-badge " + cls, text: text, title: title });
}

function foPlaybackCell(r) {
  const td = el("td", { class: "fmt-playback" });
  const v = foVideo(r);
  const a = foAudio(r);
  td.appendChild(foBadge("fmt-v-" + v.key, "V " + v.label, v.title));
  td.appendChild(foBadge("fmt-a-" + a.key, "A " + a.label, a.title));
  if (foRemux(r)) {
    const f = foFmt(r);
    td.appendChild(foBadge("fmt-remux", "Remux",
      "Container " + ((f && f.c) || "?") + " is not in the profile; remux only."));
  }
  foCorruptReasons(r)
    .filter((reason) => !FO_CORRUPT_QUIET.has(reason))
    .forEach((reason) => {
      td.appendChild(foBadge("fmt-corrupt", "⚠ " + reason, foCorruptTitle(reason, r)));
    });
  return td;
}

function renderFoTable() {
  const body = document.getElementById("fo-body");
  const countEl = document.getElementById("fo-count");
  const visible = foApplySort(foVisible());
  body.innerHTML = "";
  foUpdateSortIndicators();

  if (!FO.fetched) {
    body.appendChild(el("tr", {}, [el("td", { class: "muted", colspan: "9", text: "Not fetched yet — click Fetch." })]));
    countEl.textContent = "";
    renderFoPager(0);
    return;
  }
  if (!FO.rows.some((r) => foFmt(r))) {
    body.appendChild(el("tr", {}, [el("td", { class: "muted", colspan: "9", text: "No format data yet — click Fetch to request Jellyfin's media info." })]));
    countEl.textContent = "";
    renderFoPager(0);
    return;
  }
  if (visible.length === 0) {
    body.appendChild(el("tr", {}, [el("td", { class: "muted", colspan: "9", text: "No items match the filters." })]));
    countEl.textContent = "";
    renderFoPager(0);
    return;
  }

  const pages = Math.max(1, Math.ceil(visible.length / FO_PAGE_SIZE));
  if (FO.page > pages) FO.page = pages;
  if (FO.page < 1) FO.page = 1;
  const start = (FO.page - 1) * FO_PAGE_SIZE;
  const pageRows = visible.slice(start, start + FO_PAGE_SIZE);

  countEl.textContent = visible.length + " / " + FO.rows.length + " shown";

  pageRows.forEach((r) => {
    const tr = el("tr");
    const f = foFmt(r);
    const v = foVideoStream(r);

    tr.appendChild(el("td", { text: r.type }));
    const parent = r.path ? r.path.replace(/[\\/][^\\/]*$/, "") : "";
    tr.appendChild(el("td", { class: "muted", text: parent, title: parent }));
    tr.appendChild(el("td", { text: r.file, title: r.file }));
    const nameTd = el("td", { title: r.display || r.name });
    nameTd.appendChild(el("div", { text: r.display || r.name }));
    const episodeLine = episodeSubLine(r);
    if (episodeLine) {
      nameTd.appendChild(el("div", { class: "muted name-sub", text: episodeLine }));
    }
    tr.appendChild(nameTd);

    tr.appendChild(el("td", { class: "muted", text: (f && f.c) || "—", title: (f && f.c) || "" }));
    tr.appendChild(el("td", {
      class: "muted",
      text: foVideoText(v) || "—",
      title: foVideoText(v) || (f ? (foNoInfo(r) ? "No stream info — click Probe missing" : "No video stream") : "No format data"),
    }));
    tr.appendChild(el("td", {
      class: "muted",
      text: foAudioText(r) || "—",
      title: foAudioText(r) || (f ? (foNoInfo(r) ? "No stream info — click Probe missing" : "No audio stream") : "No format data"),
    }));
    tr.appendChild(foPlaybackCell(r));
    tr.appendChild(rowActions(r, {
      urls: { jellyfin: FO.jellyfin, radarr: FO.radarr, sonarr: FO.sonarr },
      arr: FO.arr,
      fileMgmt: FO.fileMgmt,
      google: true,
    }));
    body.appendChild(tr);
    if (r.id) registerPopup(nameTd, { key: r.id, itemId: r.id });
  });

  renderFoPager(visible.length);
}

function renderFoPager(total) {
  const box = document.getElementById("fo-pager");
  if (!box) return;
  box.innerHTML = "";
  if (!total) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const pages = Math.max(1, Math.ceil(total / FO_PAGE_SIZE));

  const mkBtn = (label, disabled, onClick) => {
    const b = el("button", { type: "button", class: "page-btn", text: label });
    b.disabled = disabled;
    b.addEventListener("click", onClick);
    return b;
  };

  box.appendChild(mkBtn("« First", FO.page === 1, () => { FO.page = 1; renderFoTable(); }));
  box.appendChild(mkBtn("‹ Prev", FO.page === 1, () => { FO.page -= 1; renderFoTable(); }));
  box.appendChild(el("span", {
    class: "muted page-info",
    text: "Page " + FO.page + " of " + pages,
  }));
  box.appendChild(mkBtn("Next ›", FO.page === pages, () => { FO.page += 1; renderFoTable(); }));
  box.appendChild(mkBtn("Last »", FO.page === pages, () => { FO.page = pages; renderFoTable(); }));
}

// ---- suggestion chips ------------------------------------------------------

function foChip(label, count, active, onClick) {
  const b = el("button", {
    type: "button",
    class: "fmt-chip" + (active ? " fmt-chip-on" : ""),
    text: label + " (" + count + ")",
  });
  b.addEventListener("click", onClick);
  return b;
}

function foSetSuggest(key) {
  FO.filters.suggest = FO.filters.suggest === key ? "" : key;
  FO.page = 1;
  foSaveFilters();
  renderFoSuggestions();
  renderFoTable();
}

function foRenderChips(hostId, items) {
  const host = document.getElementById(hostId);
  if (!host) return;
  host.innerHTML = "";
  items.forEach((item) => host.appendChild(item));
}

function renderFoSuggestions() {
  const active = FO.filters.suggest;
  const count = (fn) => FO.rows.filter(fn).length;
  const preset = (key, label) => foChip(label, count(FO_SUGGEST[key]), active === key,
    () => foSetSuggest(key));

  foRenderChips("fo-sug-video", [
    preset("av1", "AV1"),
    preset("av1_4k", "AV1 4K"),
    preset("h264_10", "10-bit H.264"),
    preset("dovi", "Dolby Vision"),
    preset("legacy", "Legacy codecs"),
  ]);
  foRenderChips("fo-sug-audio", [
    preset("opus", "Opus"),
    preset("dts_truehd", "DTS/TrueHD"),
  ]);
  foRenderChips("fo-sug-combined", [
    preset("corrupt", "Corrupt"),
    preset("av1_opus", "AV1 + Opus"),
    preset("wont", "Won't direct-play"),
    preset("direct", "Direct play"),
    preset("novideo", "No video stream"),
    preset("needsprobe", "Needs probe"),
  ]);

  // The most common container|video|audio combinations in this library. Unlike
  // a hard-coded list these follow the data, so they stay honest as it changes.
  const counts = new Map();
  FO.rows.forEach((r) => {
    const key = foComboKey(r);
    if (!key) return;
    counts.set(key, (counts.get(key) || 0) + 1);
  });
  const combos = [...counts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 10)
    .map(([key, n]) => {
      const [c, v, a] = key.split("|");
      const label = [c, v, a.replace(/,/g, "+")].join(" · ");
      return foChip(label, n, active === "combo:" + key, () => foSetSuggest("combo:" + key));
    });
  foRenderChips("fo-sug-combos", combos);
}

// ---- device profiles -------------------------------------------------------

function foProfileHint() {
  const p = FO.profile || {};
  const bits = [];
  if ((p.containers || []).length) bits.push((p.containers || []).join("/"));
  const video = Object.entries(p.video || {}).map(([c, d]) => c + "≤" + d);
  if (video.length) bits.push(video.join(", "));
  if ((p.audio || []).length) bits.push((p.audio || []).join("/"));
  const hint = document.getElementById("fo-device-hint");
  if (hint) hint.textContent = bits.join(" · ");
}

function foPopulateDevices() {
  const sel = document.getElementById("fo-device");
  if (!sel) return;
  sel.innerHTML = "";
  const names = Object.keys(FO.profiles)
    .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
  names.forEach((name) => {
    const opt = el("option", { value: name, text: name });
    if (name === FO.device) opt.selected = true;
    sel.appendChild(opt);
  });
  if (!names.includes(FO.device)) FO.device = names[0] || "";
  sel.value = FO.device;
  FO.profile = FO.profiles[FO.device] || {};
  foProfileHint();
}

function foSetDevice(name) {
  FO.device = name;
  FO.profile = FO.profiles[name] || {};
  try { localStorage.setItem(FO_DEVICE_KEY, name); } catch (e) {}
  foProfileHint();
  renderFoTable();
}

// The profile editor reuses the Tracks/Subfind dialog shell (``subdl-*``).
function foOpenEditor(name, isNew) {
  const existing = FO.profiles[name];
  const seed = isNew ? JSON.parse(JSON.stringify(FO.profile || {})) : (existing || {});
  const saved = FO.saved.includes(name);

  const back = el("div", { class: "subdl-back" });
  const box = el("div", { class: "subdl fmt-editor" });
  const close = () => back.remove();

  box.appendChild(el("h3", { text: isNew ? "New device profile" : "Device profile" }));
  box.appendChild(el("p", { class: "muted", text: "What this device can decode without transcoding." }));

  const nameRow = el("label", { class: "fmt-editor-name" });
  nameRow.appendChild(el("span", { text: "Name" }));
  const nameInput = el("input", { type: "text", value: isNew ? "" : name, placeholder: "e.g. Bedroom TV" });
  nameRow.appendChild(nameInput);
  box.appendChild(nameRow);

  // Offer every format present in the library plus whatever the profile already
  // has, so a saved profile never loses an entry just because it is rare. The
  // small base list keeps the editor usable before a fetch has run.
  const containers = [...new Set([
    "mkv", "mp4", "avi", "mov", "webm",
    ...FO.rows.map((r) => { const f = foFmt(r); return (f && f.c) || ""; }).filter(Boolean),
    ...(seed.containers || []),
  ])].sort();
  const videoCodecs = [...new Set([
    "h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2video",
    ...FO.rows.map((r) => foCodec(r)).filter(Boolean),
    ...Object.keys(seed.video || {}),
  ])].sort();
  const audioCodecs = [...new Set([
    "aac", "ac3", "eac3", "mp3", "opus", "dts", "truehd", "flac",
    ...FO.rows.flatMap((r) => foAudioCodecs(r)),
    ...(seed.audio || []),
  ])].sort();

  const containersBox = el("div", { class: "fmt-editor-grid" });
  const containerChecks = {};
  containers.forEach((c) => {
    const label = el("label", { class: "fmt-check" });
    const cb = el("input", { type: "checkbox" });
    cb.checked = (seed.containers || []).includes(c);
    containerChecks[c] = cb;
    label.appendChild(cb);
    label.appendChild(el("span", { text: c }));
    containersBox.appendChild(label);
  });

  const videoBox = el("div", { class: "fmt-editor-grid" });
  const videoChecks = {};
  videoCodecs.forEach((c) => {
    const label = el("label", { class: "fmt-check" });
    const cb = el("input", { type: "checkbox" });
    const has = Object.prototype.hasOwnProperty.call(seed.video || {}, c);
    cb.checked = has;
    const depth = el("input", { type: "number", class: "fmt-depth", min: "1", max: "16" });
    depth.value = has ? seed.video[c] : (["hevc", "vp9", "av1"].includes(c) ? 10 : 8);
    depth.disabled = !has;
    cb.addEventListener("change", () => { depth.disabled = !cb.checked; });
    videoChecks[c] = { cb, depth };
    label.appendChild(cb);
    label.appendChild(el("span", { text: c }));
    label.appendChild(depth);
    label.appendChild(el("span", { class: "muted", text: "bit" }));
    videoBox.appendChild(label);
  });

  const audioBox = el("div", { class: "fmt-editor-grid" });
  const audioChecks = {};
  audioCodecs.forEach((c) => {
    const label = el("label", { class: "fmt-check" });
    const cb = el("input", { type: "checkbox" });
    cb.checked = (seed.audio || []).includes(c);
    audioChecks[c] = cb;
    label.appendChild(cb);
    label.appendChild(el("span", { text: c }));
    audioBox.appendChild(label);
  });

  [["Containers", containersBox], ["Video (max bit depth)", videoBox], ["Audio", audioBox]]
    .forEach(([title, node]) => {
      box.appendChild(el("h4", { text: title }));
      box.appendChild(node);
    });

  const status = el("div", { class: "fmt-editor-status muted" });
  const collect = () => {
    const profile = { containers: [], video: {}, audio: [] };
    Object.entries(containerChecks).forEach(([c, cb]) => { if (cb.checked) profile.containers.push(c); });
    Object.entries(videoChecks).forEach(([c, pair]) => {
      if (!pair.cb.checked) return;
      const depth = parseInt(pair.depth.value, 10);
      if (depth > 0) profile.video[c] = depth;
    });
    Object.entries(audioChecks).forEach(([c, cb]) => { if (cb.checked) profile.audio.push(c); });
    return profile;
  };

  const buttons = el("div", { class: "fmt-editor-buttons" });
  const saveBtn = el("button", { type: "button", class: "primary", text: "Save" });
  const deleteBtn = el("button", { type: "button", class: "prof-del", text: "Delete" });
  const closeBtn = el("button", { type: "button", text: "Close" });
  deleteBtn.hidden = isNew || !saved;
  buttons.appendChild(saveBtn);
  buttons.appendChild(deleteBtn);
  buttons.appendChild(closeBtn);
  box.appendChild(status);
  box.appendChild(buttons);

  const save = async (deleted) => {
    const target = nameInput.value.trim();
    if (!target) { status.textContent = "Give the profile a name."; status.classList.add("error"); return; }
    status.classList.remove("error");
    status.textContent = deleted ? "Deleting…" : "Saving…";
    const body = "name=" + encodeURIComponent(target) +
      (deleted ? "" : "&profile=" + encodeURIComponent(JSON.stringify(collect())));
    try {
      const data = await postJSON("/api/formats/profiles", body);
      if (!data.ok) throw new Error(data.error || "Save failed");
      FO.profiles = data.profiles || {};
      FO.builtin = data.builtin || [];
      FO.saved = data.saved || [];
      FO.device = target;
      FO.profile = FO.profiles[target] || {};
      foPopulateDevices();
      renderFoTable();
      close();
    } catch (err) {
      status.textContent = String(err.message || err);
      status.classList.add("error");
    }
  };

  saveBtn.addEventListener("click", () => save(false));
  deleteBtn.addEventListener("click", () => save(true));
  closeBtn.addEventListener("click", close);
  back.addEventListener("click", (e) => { if (e.target === back) close(); });
  box.addEventListener("click", (e) => e.stopPropagation());

  back.appendChild(box);
  document.body.appendChild(back);
  nameInput.focus();
}

// ---- load / fetch ----------------------------------------------------------

function foApplyFilterUI() {
  FO.ms.lib.setValues(FO.filters.lib);
  FO.ms.type.setValues(FO.filters.type);
  FO.ms.container.setValues(FO.filters.container);
  FO.ms.vcodec.setValues(FO.filters.vcodec);
  FO.ms.depth.setValues(FO.filters.depth);
  FO.ms.hdr.setValues(FO.filters.hdr);
  FO.ms.acodec.setValues(FO.filters.acodec);
  FO.ms.channels.setValues(FO.filters.channels);
  FO.ms.playback.setValues(FO.filters.playback);
  FO.ms.corrupt.setValues(FO.filters.corrupt);
  document.getElementById("fo-search-file").value = FO.filters.file;
  document.getElementById("fo-search-jf").value = FO.filters.jf;
}

function foPopulateOptions() {
  const libs = [...new Set(FO.rows.map((r) => r.library).filter(Boolean))].sort();
  const types = [...new Set(FO.rows.map((r) => r.type).filter(Boolean))].sort();
  const containers = [...new Set(FO.rows.map((r) => { const f = foFmt(r); return (f && f.c) || ""; }).filter(Boolean))].sort();
  const vcodecs = [...new Set(FO.rows.map((r) => foCodec(r)).filter(Boolean))].sort();
  const depths = [...new Set(FO.rows.map((r) => {
    const d = foDepth(r);
    return d ? d + "-bit" : "";
  }).filter(Boolean))].sort((a, b) => parseInt(a, 10) - parseInt(b, 10));
  const hdrs = [...new Set(FO.rows.map((r) => foRange(r)).filter(Boolean))].sort();
  const acodecs = [...new Set(FO.rows.flatMap((r) => foAudioCodecs(r)))].sort();
  const channels = [...new Set(FO.rows.flatMap((r) => foAudioStreams(r).map((t) => foChannels(t.ch))).filter(Boolean))]
    .sort((a, b) => parseFloat(a) - parseFloat(b));

  const opts = (list) => list.map((v) => ({ value: v, label: v }));
  FO.ms.lib.setOptions(opts(libs));
  FO.ms.type.setOptions(opts(types));
  FO.ms.container.setOptions(opts(containers));
  FO.ms.vcodec.setOptions(opts(vcodecs));
  FO.ms.depth.setOptions(opts(depths));
  FO.ms.hdr.setOptions(opts(hdrs));
  FO.ms.acodec.setOptions(opts(acodecs));
  FO.ms.channels.setOptions(opts(channels));
  FO.ms.playback.setOptions(FO_PLAYBACK_OPTIONS);
  FO.ms.corrupt.setOptions(FO_CORRUPT_OPTIONS);
}

function foUpdateProbeButton() {
  const btn = document.getElementById("fo-probe");
  if (!btn) return;
  // An older cache has no format blobs at all: Fetch is the right action then,
  // not probing 26k files 500 at a time.
  const anyFormat = FO.rows.some((r) => !!foFmt(r));
  const n = anyFormat ? FO.rows.filter(foNeedsProbe).length : 0;
  btn.disabled = !n;
  btn.textContent = n ? "Probe missing (" + n + ")" : "Probe missing";
  btn.title = n
    ? n + " file(s) have no stream info in Jellyfin; read them with ffprobe."
    : anyFormat
      ? "Every file has Jellyfin stream info."
      : "Fetch first, then probe any file Jellyfin has no stream info for.";
}

async function foLoad() {
  const errEl = document.getElementById("fo-error");
  FO.loading = true;
  try {
    const data = await getJSON("/api/formats/items");
    FO.rows = data.rows || [];
    FO.jellyfin = data.jellyfin_url || "";
    FO.radarr = data.radarr_url || "";
    FO.sonarr = data.sonarr_url || "";
    FO.arr = { radarr: !!data.radarr_ready, sonarr: !!data.sonarr_ready };
    FO.fileMgmt = !!data.file_mgmt;
    FO.fetched = !!data.fetched;
    FO.profiles = data.profiles || {};
    FO.builtin = data.builtin || [];
    FO.saved = data.saved || [];
    try {
      const savedDevice = localStorage.getItem(FO_DEVICE_KEY);
      if (savedDevice) FO.device = savedDevice;
    } catch (e) {}
    if (!FO.profiles[FO.device]) {
      FO.device = FO.profiles["Vardagsrum TV"] ? "Vardagsrum TV" : (Object.keys(FO.profiles)[0] || "");
    }
    document.getElementById("fo-sync-age").textContent = fmtAgo(data.last_sync);
    foPopulateDevices();
    foPopulateOptions();
    foApplyFilterUI();
    renderFoSuggestions();
    renderFoTable();
    foUpdateProbeButton();
    errEl.hidden = true;
    FO.loadedAt = Date.now();
  } catch (err) {
    errEl.textContent = String(err);
    errEl.hidden = false;
  } finally {
    FO.loading = false;
  }
}

// The list is a snapshot fetched when the page opens. A remux or media scan can
// finish in another tab while this one stays open, so refetch when the tab is
// shown again. The throttle keeps ordinary window switching from reloading the
// whole list over and over.
const FO_REFRESH_MS = 30000;

function foRefreshIfStale() {
  if (document.visibilityState !== "visible" || FO.loading) return;
  if (!FO.loadedAt || Date.now() - FO.loadedAt < FO_REFRESH_MS) return;
  foLoad();
}

async function foFetch() {
  const btn = document.getElementById("fo-fetch");
  const prog = document.getElementById("fo-progress");
  const fill = document.getElementById("fo-progress-fill");
  const statusEl = document.getElementById("fo-status");
  btn.disabled = true;
  prog.hidden = false;
  let res;
  try {
    res = await postJSON("/api/jellyfin-id/refresh", null);
  } catch (e) {
    prog.hidden = true;
    btn.disabled = false;
    statusEl.textContent = String(e);
    return;
  }
  if (res && res.started === false) {
    prog.hidden = true;
    btn.disabled = false;
    statusEl.textContent = res.message || "Busy.";
    return;
  }
  startStatusPoll(
    "/api/jellyfin-id/status",
    (s) => {
      if (s.status === "running") {
        const pct = s.total ? Math.round(100 * s.fetched / s.total) : 0;
        fill.style.width = pct + "%";
        statusEl.textContent = "Fetching… " + s.fetched + "/" + (s.total || "?") + " (" + pct + "%)";
      } else {
        statusEl.textContent = s.status === "error" ? "Fetch failed: " + (s.error || "") : "Fetched.";
      }
    },
    async (s) => {
      prog.hidden = true;
      btn.disabled = false;
      if (s.status !== "error") await foLoad();
    },
    600
  );
}

async function foProbe() {
  const btn = document.getElementById("fo-probe");
  const statusEl = document.getElementById("fo-status");
  if (btn) btn.disabled = true;
  statusEl.textContent = "Probing files Jellyfin has no stream info for…";
  try {
    const res = await postJSON("/api/formats/probe", null);
    if (!res || !res.ok) throw new Error((res && res.error) || "Probe failed");
    const bits = ["Probed " + res.probed + " file(s)"];
    if (res.failed) bits.push(res.failed + " failed");
    if (res.remaining) bits.push(res.remaining + " still need probing — click again");
    statusEl.textContent = bits.join("; ") + ".";
    await foLoad();
  } catch (e) {
    statusEl.textContent = String(e.message || e);
    if (btn) btn.disabled = false;
  }
}

// ---- init ------------------------------------------------------------------

function foBindControls() {
  const onFilter = () => { FO.page = 1; foSaveFilters(); renderFoTable(); };

  FO.ms.lib = MultiSelect(document.getElementById("fo-lib"), [], (vals) => {
    FO.filters.lib = vals; onFilter();
  });
  FO.ms.type = MultiSelect(document.getElementById("fo-type"), [], (vals) => {
    FO.filters.type = vals; onFilter();
  });
  FO.ms.container = MultiSelect(document.getElementById("fo-container"), [], (vals) => {
    FO.filters.container = vals; onFilter();
  });
  FO.ms.vcodec = MultiSelect(document.getElementById("fo-vcodec"), [], (vals) => {
    FO.filters.vcodec = vals; onFilter();
  });
  FO.ms.depth = MultiSelect(document.getElementById("fo-depth"), [], (vals) => {
    FO.filters.depth = vals; onFilter();
  });
  FO.ms.hdr = MultiSelect(document.getElementById("fo-hdr"), [], (vals) => {
    FO.filters.hdr = vals; onFilter();
  });
  FO.ms.acodec = MultiSelect(document.getElementById("fo-acodec"), [], (vals) => {
    FO.filters.acodec = vals; onFilter();
  });
  FO.ms.channels = MultiSelect(document.getElementById("fo-channels"), [], (vals) => {
    FO.filters.channels = vals; onFilter();
  });
  FO.ms.playback = MultiSelect(document.getElementById("fo-playback"), FO_PLAYBACK_OPTIONS, (vals) => {
    FO.filters.playback = vals; onFilter();
  });
  FO.ms.corrupt = MultiSelect(document.getElementById("fo-corrupt"), FO_CORRUPT_OPTIONS, (vals) => {
    FO.filters.corrupt = vals; onFilter();
  });

  document.getElementById("fo-search-file").addEventListener("input", () => {
    FO.filters.file = document.getElementById("fo-search-file").value;
    onFilter();
  });
  document.getElementById("fo-search-jf").addEventListener("input", () => {
    FO.filters.jf = document.getElementById("fo-search-jf").value;
    onFilter();
  });

  document.getElementById("fo-fetch").addEventListener("click", foFetch);
  document.getElementById("fo-probe").addEventListener("click", foProbe);
  document.getElementById("fo-device").addEventListener("change", (e) => foSetDevice(e.target.value));
  document.getElementById("fo-edit-profile").addEventListener("click", () => foOpenEditor(FO.device, false));
  document.getElementById("fo-new-profile").addEventListener("click", () => foOpenEditor(FO.device, true));
}

document.addEventListener("DOMContentLoaded", () => {
  foLoadFilters();
  foLoadSort();
  foBindControls();
  foBindSortHeaders();
  window.audioRefresh = () => { /* Formats shows cached Jellyfin info, not scans. */ };
  FilterProfiles(document.getElementById("fo-profiles"),
    "formats",
    () => ({ filters: FO.filters, sort: FO.sort }),
    (p) => {
      const f = (p && p.filters) ? p.filters : (p || {});
      FO.filters = {
        lib: Array.isArray(f.lib) ? f.lib : [],
        type: Array.isArray(f.type) ? f.type : [],
        container: Array.isArray(f.container) ? f.container : [],
        vcodec: Array.isArray(f.vcodec) ? f.vcodec : [],
        depth: Array.isArray(f.depth) ? f.depth : [],
        hdr: Array.isArray(f.hdr) ? f.hdr : [],
        acodec: Array.isArray(f.acodec) ? f.acodec : [],
        channels: Array.isArray(f.channels) ? f.channels : [],
        playback: Array.isArray(f.playback) ? f.playback : [],
        corrupt: Array.isArray(f.corrupt) ? f.corrupt : [],
        file: typeof f.file === "string" ? f.file : "",
        jf: typeof f.jf === "string" ? f.jf : "",
        suggest: typeof f.suggest === "string" ? f.suggest : "",
      };
      const s = (p && p.sort) || {};
      if (SORTABLE[s.col]) FO.sort = { col: s.col, dir: s.dir === -1 ? -1 : 1 };
      FO.page = 1;
      foSaveFilters();
      foSaveSort();
      foApplyFilterUI();
      renderFoSuggestions();
      renderFoTable();
    });
  foLoad();
  document.addEventListener("visibilitychange", foRefreshIfStale);
  window.addEventListener("focus", foRefreshIfStale);
});
