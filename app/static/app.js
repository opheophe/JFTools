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

// ---- task notifications -----------------------------------------------------
// Long-running server work publishes an event when it finishes. The browser
// polls /api/notifications, shows each new event as a toast, and keeps the
// recent history in the bell menu. Nothing here is page-specific: app.js is
// loaded by every page, so a result is still delivered after closing a dialog
// or navigating away from the page that started the task.

const JF_NOTIF_POLL_MS = 10000;
const JF_NOTIF_LAST_SEEN_KEY = "jftools.notifications.lastSeen";
const JF_NOTIF_LAST_READ_KEY = "jftools.notifications.lastRead";

const jfNotifState = {
  lastSeen: null,
  lastRead: null,
  unread: 0,
  checking: false,
  initialized: false,
  history: [],
  toastKeys: new Map(),
  shownIds: new Set(),
  panelOpen: false,
  detailOpen: false,
  detailFocus: null,
};

function jfNotifStored(key) {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null || raw === "") return null;
    const value = Number(raw);
    return Number.isFinite(value) ? value : null;
  } catch (_) {
    return null;
  }
}

function jfNotifRemember(key, value) {
  try {
    window.localStorage.setItem(key, String(value));
  } catch (_) {
    /* private mode can reject storage; notifications still work this session */
  }
}

function jfNotifAgo(ts) {
  return ts ? fmtAgo(ts) : "";
}

function jfNotifKind(kind) {
  return ["success", "error", "warning", "info"].includes(kind) ? kind : "info";
}

function jfNotifIcon(kind) {
  if (kind === "success") return "✓";
  if (kind === "error") return "!";
  if (kind === "warning") return "!";
  return "i";
}

function jfNotifKindLabel(kind) {
  if (kind === "success") return "Success";
  if (kind === "error") return "Error";
  if (kind === "warning") return "Warning";
  return "Info";
}

// Log lines carry an epoch timestamp; show wall-clock time in the reader's zone.
function jfNotifClock(ts) {
  const date = new Date(Number(ts) * 1000);
  if (isNaN(date.getTime())) return "";
  const p = (n) => String(n).padStart(2, "0");
  return p(date.getHours()) + ":" + p(date.getMinutes()) + ":" + p(date.getSeconds());
}

function jfNotifWhen(ts) {
  const date = new Date(Number(ts) * 1000);
  if (isNaN(date.getTime())) return "";
  const p = (n) => String(n).padStart(2, "0");
  return date.getFullYear() + "-" + p(date.getMonth() + 1) + "-" + p(date.getDate()) +
         " " + p(date.getHours()) + ":" + p(date.getMinutes()) + ":" + p(date.getSeconds());
}

function jfNotifCounts(event) {
  const details = Array.isArray(event.details) ? event.details : null;
  const warnings = Number(event.warning_count || 0);
  const errors = Number(event.error_count || 0);
  const lines = Number(
    details ? details.length : (event.detail_count || 0),
  );
  return { lines: lines, warnings: warnings, errors: errors };
}

function jfNotifCountLabel(counts) {
  if (counts.errors && counts.warnings > counts.errors) {
    return counts.warnings + " warnings";
  }
  if (counts.errors) return counts.errors === 1 ? "1 error" : counts.errors + " errors";
  if (counts.warnings) {
    return counts.warnings === 1 ? "1 warning" : counts.warnings + " warnings";
  }
  return "";
}

function jfNotifHost() {
  let host = document.getElementById("jf-toasts");
  if (!host) {
    host = el("div", {
      id: "jf-toasts",
      class: "jf-toasts",
      role: "region",
      "aria-label": "Task notifications",
      "aria-live": "polite",
    });
    document.body.appendChild(host);
  }
  return host;
}

function jfNotify(options) {
  const opts = typeof options === "string" ? { message: options } : (options || {});
  const kind = jfNotifKind(opts.kind);
  const id = opts.id === undefined || opts.id === null ? null : Number(opts.id);
  if (id !== null && jfNotifState.shownIds.has(id)) return null;
  const key = opts.key || (id !== null ? "id:" + id : null);
  if (key && jfNotifState.toastKeys.has(key)) return jfNotifState.toastKeys.get(key);

  const sticky = opts.sticky === undefined ? kind === "error" : !!opts.sticky;
  const timeout = sticky
    ? 0
    : (opts.timeout === undefined ? (kind === "warning" ? 10000 : 7000) : Number(opts.timeout));

  const toast = el("div", {
    class: "jf-toast jf-toast-" + kind,
    role: kind === "error" ? "alert" : "status",
    "data-kind": kind,
  });
  if (id !== null) toast.dataset.notificationId = String(id);

  toast.appendChild(el("div", {
    class: "jf-toast-icon",
    "aria-hidden": "true",
    text: jfNotifIcon(kind),
  }));

  const body = el("div", { class: "jf-toast-body" });
  body.appendChild(el("div", {
    class: "jf-toast-title",
    text: String(opts.title || (kind === "error" ? "Something went wrong" : "Task finished")),
  }));
  if (opts.message) {
    body.appendChild(el("div", { class: "jf-toast-message", text: String(opts.message) }));
  }

  const meta = el("div", { class: "jf-toast-meta" });
  if (opts.source) meta.appendChild(el("span", { text: String(opts.source) }));
  if (opts.ts) meta.appendChild(el("span", { text: jfNotifAgo(opts.ts) }));
  const counts = jfNotifCounts(opts);
  const countLabel = jfNotifCountLabel(counts);
  if (countLabel) meta.appendChild(el("span", { class: "jf-notif-flag", text: countLabel }));
  if (opts.url && opts.link_label) {
    const link = el("a", {
      class: "jf-toast-link",
      href: String(opts.url),
      text: String(opts.link_label),
    });
    link.addEventListener("click", (event) => event.stopPropagation());
    link.addEventListener("keydown", (event) => event.stopPropagation());
    meta.appendChild(link);
  }
  meta.appendChild(el("span", { class: "jf-notif-hint", text: "View details" }));
  body.appendChild(meta);
  toast.appendChild(body);

  let remaining = Number.isFinite(timeout) ? Math.max(0, timeout) : 7000;
  let timer = null;
  let started = 0;
  const dismiss = () => {
    if (timer) window.clearTimeout(timer);
    timer = null;
    toast.remove();
    if (key) jfNotifState.toastKeys.delete(key);
  };
  const arm = () => {
    if (!remaining || !toast.isConnected || document.hidden) return;
    started = Date.now();
    timer = window.setTimeout(dismiss, remaining);
  };
  toast._jfPause = () => {
    if (!timer) return;
    window.clearTimeout(timer);
    timer = null;
    remaining = Math.max(0, remaining - (Date.now() - started));
  };
  toast._jfResume = () => {
    if (!timer && remaining > 0 && !document.hidden) arm();
  };

  const close = el("button", {
    type: "button",
    class: "jf-toast-close",
    "aria-label": "Dismiss notification",
    title: "Dismiss",
    text: "×",
  });
  close.addEventListener("click", dismiss);
  toast.appendChild(close);

  const openDetails = (event) => {
    if (event) event.stopPropagation();
    dismiss();
    jfNotifOpenDetail(Object.assign({}, opts, { id: id }));
  };
  body.classList.add("jf-toast-open");
  body.tabIndex = 0;
  body.setAttribute("role", "button");
  body.setAttribute("aria-label", "View details: " + String(opts.title || "task"));
  body.addEventListener("click", openDetails);
  body.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openDetails(event);
    }
  });

  if (key) jfNotifState.toastKeys.set(key, toast);
  if (id !== null) jfNotifState.shownIds.add(id);
  jfNotifHost().prepend(toast);
  arm();
  return toast;
}

function jfNotifyEvent(event) {
  if (!event || event.id === undefined || event.id === null) return null;
  return jfNotify({
    id: event.id,
    kind: event.kind,
    title: event.title,
    message: event.message,
    source: event.source,
    url: event.url,
    link_label: event.link_label,
    ts: event.ts,
    detail_count: event.detail_count,
    warning_count: event.warning_count,
    error_count: event.error_count,
  });
}

function jfNotifBadge() {
  const badge = document.getElementById("notif-badge");
  if (!badge) return;
  const count = Math.max(0, jfNotifState.unread);
  badge.hidden = count === 0;
  badge.textContent = count > 99 ? "99+" : String(count);
  const bell = document.getElementById("notif-bell");
  if (bell) {
    bell.setAttribute(
      "aria-label",
      count ? "Notifications (" + count + " unread)" : "Notifications",
    );
  }
}

function jfNotifRenderHistory() {
  const list = document.getElementById("notif-list");
  if (!list) return;
  list.innerHTML = "";
  if (!jfNotifState.history.length) {
    list.appendChild(el("div", {
      class: "notif-empty muted",
      text: "No notifications yet.",
    }));
    return;
  }
  [...jfNotifState.history].reverse().forEach((event) => {
    const kind = jfNotifKind(event.kind);
    const item = el("div", {
      class: "notif-item notif-item-" + kind + " notif-item-clickable",
      tabindex: "0",
      role: "button",
      "aria-label": "View details: " + String(event.title || "Notification"),
    });
    item.appendChild(el("span", { class: "notif-item-dot", "aria-hidden": "true" }));
    const body = el("div", { class: "notif-item-body" });
    body.appendChild(el("div", {
      class: "notif-item-title",
      text: String(event.title || "Notification"),
    }));
    if (event.message) {
      body.appendChild(el("div", { class: "notif-item-message", text: String(event.message) }));
    }
    const meta = el("div", { class: "notif-item-meta" });
    if (event.ts) meta.appendChild(el("span", { text: jfNotifAgo(event.ts) }));
    if (event.source) meta.appendChild(el("span", { text: String(event.source) }));
    const countLabel = jfNotifCountLabel(jfNotifCounts(event));
    if (countLabel) meta.appendChild(el("span", { class: "jf-notif-flag", text: countLabel }));
    if (event.url && event.link_label) {
      const link = el("a", {
        href: String(event.url),
        text: String(event.link_label),
      });
      link.addEventListener("click", (keyEvent) => keyEvent.stopPropagation());
      link.addEventListener("keydown", (keyEvent) => keyEvent.stopPropagation());
      meta.appendChild(link);
    }
    meta.appendChild(el("span", { class: "jf-notif-hint", text: "View details" }));
    if (meta.childNodes.length) body.appendChild(meta);
    item.appendChild(body);
    item.addEventListener("click", () => jfNotifOpenDetail(event));
    item.addEventListener("keydown", (keyEvent) => {
      if (keyEvent.key === "Enter" || keyEvent.key === " ") {
        keyEvent.preventDefault();
        jfNotifOpenDetail(event);
      }
    });
    list.appendChild(item);
  });
}

function jfNotifCloseDetail() {
  const dialog = document.getElementById("notif-detail");
  if (!dialog || dialog.hidden) return;
  dialog.hidden = true;
  jfNotifState.detailOpen = false;
  const previous = jfNotifState.detailFocus;
  jfNotifState.detailFocus = null;
  if (previous && typeof previous.focus === "function") previous.focus();
}

function jfNotifRenderDetail(event) {
  const dialog = document.getElementById("notif-detail");
  if (!dialog) return;
  const kind = jfNotifKind(event.kind);
  dialog.dataset.kind = kind;

  const title = document.getElementById("notif-detail-title");
  if (title) title.textContent = String(event.title || "Notification");

  const dot = document.getElementById("notif-detail-dot");
  if (dot) dot.className = "notif-detail-dot notif-detail-dot-" + kind;

  const meta = document.getElementById("notif-detail-meta");
  if (meta) {
    meta.innerHTML = "";
    meta.appendChild(el("span", {
      class: "jf-notif-flag notif-kind-" + kind,
      text: jfNotifKindLabel(kind),
    }));
    if (event.source) meta.appendChild(el("span", { text: String(event.source) }));
    if (event.ts) meta.appendChild(el("span", { text: jfNotifWhen(event.ts) }));
    if (event.ts) meta.appendChild(el("span", { text: jfNotifAgo(event.ts) }));
    if (typeof event.duration === "number" && event.duration >= 0) {
      meta.appendChild(el("span", { text: "Took " + event.duration.toFixed(1) + "s" }));
    }
  }

  const message = document.getElementById("notif-detail-message");
  if (message) {
    message.textContent = String(event.message || "");
    message.hidden = !event.message;
  }

  const details = Array.isArray(event.details) ? event.details : [];
  const section = document.getElementById("notif-detail-section");
  const log = document.getElementById("notif-detail-log");
  const countEl = document.getElementById("notif-detail-count");
  if (section) section.hidden = false;
  if (countEl) {
    countEl.textContent = details.length
      ? details.length + (details.length === 1 ? " line" : " lines")
      : "";
  }
  if (log) {
    log.innerHTML = "";
    if (!details.length) {
      log.appendChild(el("div", {
        class: "notif-detail-empty muted",
        text: "No log lines were recorded for this task.",
      }));
    } else {
      details.forEach((line) => {
        const level = String(line.level || "INFO").toUpperCase();
        const row = el("div", {
          class: "notif-log-line notif-log-" + level.toLowerCase(),
        });
        row.appendChild(el("span", {
          class: "notif-log-time",
          text: jfNotifClock(line.ts),
        }));
        row.appendChild(el("span", { class: "notif-log-level", text: level }));
        row.appendChild(el("span", {
          class: "notif-log-message",
          text: String(line.message || ""),
        }));
        log.appendChild(row);
      });
    }
  }

  const actions = document.getElementById("notif-detail-actions");
  if (actions) {
    actions.innerHTML = "";
    if (event.url && event.link_label) {
      actions.appendChild(el("a", {
        class: "notif-detail-link",
        href: String(event.url),
        text: String(event.link_label),
      }));
    }
    const close = el("button", {
      type: "button",
      class: "notif-detail-close",
      text: "Close",
    });
    close.addEventListener("click", jfNotifCloseDetail);
    actions.appendChild(close);
  }
}

async function jfNotifOpenDetail(input) {
  let event = input && typeof input === "object" ? input : null;
  const id = event ? event.id : input;
  if (id !== undefined && id !== null && (!event || !Array.isArray(event.details))) {
    try {
      const data = await getJSON("/api/notifications/" + encodeURIComponent(id));
      if (data && data.ok && data.item) event = data.item;
    } catch (_) {
      /* the local copy below still shows what we already know */
    }
  }
  if (!event) return;
  const dialog = document.getElementById("notif-detail");
  if (!dialog) return;
  jfNotifSetPanel(false);
  jfNotifState.detailFocus = document.activeElement;
  jfNotifRenderDetail(event);
  dialog.hidden = false;
  jfNotifState.detailOpen = true;
  const close = document.getElementById("notif-detail-close");
  if (close) close.focus();
}

async function jfNotifFetchHistory(markRead) {
  try {
    const data = await getJSON("/api/notifications?limit=50");
    if (!data || !data.ok) return;
    jfNotifState.history = Array.isArray(data.items) ? data.items : [];
    const latest = Number(data.latest || 0);
    if (markRead) {
      jfNotifState.lastSeen = Math.max(jfNotifState.lastSeen || 0, latest);
      jfNotifState.lastRead = latest;
      jfNotifState.unread = 0;
      jfNotifRemember(JF_NOTIF_LAST_SEEN_KEY, jfNotifState.lastSeen);
      jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
    } else {
      if (jfNotifState.lastRead === null) {
        jfNotifState.lastRead = jfNotifState.lastSeen || 0;
        jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
      }
      // Count events the user has already been shown (or had waiting before
      // this page loaded) but has not opened the bell for yet. Events newer
      // than lastSeen are counted when the poller actually toasts them.
      const seen = jfNotifState.lastSeen === null ? Infinity : jfNotifState.lastSeen;
      jfNotifState.unread = jfNotifState.history.filter((event) => {
        const eventId = Number(event.id);
        return eventId > (jfNotifState.lastRead || 0) && eventId <= seen;
      }).length;
    }
    jfNotifRenderHistory();
    jfNotifBadge();
  } catch (_) {
    /* a failed history read must not break the page */
  }
}

async function jfNotifCheck() {
  if (!jfNotifState.initialized || jfNotifState.checking || document.hidden) return;
  jfNotifState.checking = true;
  try {
    const after = jfNotifState.lastSeen === null ? 0 : jfNotifState.lastSeen;
    const data = await getJSON(
      "/api/notifications?after=" + encodeURIComponent(after) + "&limit=50",
    );
    if (!data || !data.ok) return;
    const items = Array.isArray(data.items) ? data.items : [];
    let lastFromItems = null;
    for (const event of items) {
      const eventId = Number(event.id);
      if (!Number.isFinite(eventId)) continue;
      const fresh = jfNotifyEvent(event);
      if (fresh && eventId > (jfNotifState.lastRead || 0)) {
        jfNotifState.unread += 1;
      }
      lastFromItems = eventId;
    }

    let nextSeen = jfNotifState.lastSeen || 0;
    if (lastFromItems !== null) nextSeen = Math.max(nextSeen, lastFromItems);
    if (!data.more) nextSeen = Math.max(nextSeen, Number(data.latest || 0));
    jfNotifState.lastSeen = nextSeen;
    jfNotifRemember(JF_NOTIF_LAST_SEEN_KEY, nextSeen);
    jfNotifBadge();

    // The API returns one page at a time. Drain the rest without skipping the
    // events that fell beyond the page when a lot of work finished at once.
    if (data.more && lastFromItems !== null) {
      window.setTimeout(() => { jfNotifCheck(); }, 250);
    }
  } catch (_) {
    /* polling is best-effort; the next tick retries */
  } finally {
    jfNotifState.checking = false;
  }
}

function jfNotifSetPanel(open) {
  const panel = document.getElementById("notif-panel");
  const bell = document.getElementById("notif-bell");
  if (!panel || !bell) return;
  jfNotifState.panelOpen = !!open;
  panel.hidden = !open;
  bell.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    // Opening the bell is the acknowledgement: clear the badge immediately,
    // then refresh the list and remember the newest id.
    jfNotifState.lastRead = Math.max(
      jfNotifState.lastRead || 0,
      jfNotifState.lastSeen || 0,
    );
    jfNotifState.unread = 0;
    jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
    jfNotifBadge();
    jfNotifFetchHistory(true);
  }
}

function jfNotifInit() {
  if (jfNotifState.initialized) return;
  jfNotifState.initialized = true;

  jfNotifState.lastSeen = jfNotifStored(JF_NOTIF_LAST_SEEN_KEY);
  jfNotifState.lastRead = jfNotifStored(JF_NOTIF_LAST_READ_KEY);

  const bell = document.getElementById("notif-bell");
  if (bell) {
    bell.addEventListener("click", (event) => {
      event.stopPropagation();
      jfNotifSetPanel(!jfNotifState.panelOpen);
    });
  }
  const panel = document.getElementById("notif-panel");
  if (panel) panel.addEventListener("click", (event) => event.stopPropagation());
  const panelClose = document.getElementById("notif-panel-close");
  if (panelClose) panelClose.addEventListener("click", () => jfNotifSetPanel(false));

  const dialog = document.getElementById("notif-detail");
  if (dialog) {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) jfNotifCloseDetail();
    });
  }
  const detailClose = document.getElementById("notif-detail-close");
  if (detailClose) detailClose.addEventListener("click", jfNotifCloseDetail);

  document.addEventListener("click", () => {
    if (jfNotifState.panelOpen) jfNotifSetPanel(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (jfNotifState.detailOpen) {
      jfNotifCloseDetail();
    } else if (jfNotifState.panelOpen) {
      jfNotifSetPanel(false);
    }
  });
  document.addEventListener("visibilitychange", () => {
    document.querySelectorAll(".jf-toast").forEach((toast) => {
      if (document.hidden) {
        if (toast._jfPause) toast._jfPause();
      } else if (toast._jfResume) {
        toast._jfResume();
      }
    });
    if (!document.hidden) jfNotifCheck();
  });

  window.setInterval(() => {
    if (!document.hidden) jfNotifCheck();
  }, JF_NOTIF_POLL_MS);

  if (jfNotifState.lastSeen === null) {
    // First visit with the bell: learn the current head and show the history
    // without replaying every old event as a toast.
    jfNotifFetchHistory(true);
  } else {
    if (jfNotifState.lastRead === null) {
      jfNotifState.lastRead = jfNotifState.lastSeen;
      jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
    }
    jfNotifFetchHistory(false).then(() => jfNotifCheck());
  }
}

window.jfNotify = jfNotify;
window.jfNotifications = {
  notify: jfNotify,
  checkNow: jfNotifCheck,
  refresh: () => jfNotifFetchHistory(false),
  open: () => jfNotifSetPanel(true),
  detail: jfNotifOpenDetail,
};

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

// ---- multi-select dropdown (shared by Movie Match + Search filters) ---------

function MultiSelect(container, options, onChange) {
  let opts = options || [];
  const selected = new Set();
  const btn = el("button", { type: "button", class: "ms-btn", text: "All" });
  const menu = el("div", { class: "ms-menu" });
  menu.hidden = true;
  container.appendChild(btn);
  container.appendChild(menu);

  // A section marker is {section: "Label"}; it divides the menu but is not a
  // selectable value. The same value may appear in more than one section (for
  // example "No subtitles" under Language and Quality); those checkboxes share
  // one selection.
  const isSection = (o) => o && o.section !== undefined && o.value === undefined;
  const values = () => [...new Set(opts.filter((o) => !isSection(o)).map((o) => o.value))];

  const labelFor = (v) => {
    const o = opts.find((x) => !isSection(x) && x.value === v);
    return o ? o.label : v;
  };

  function renderButton() {
    const total = values().length;
    if (selected.size === 0 || selected.size === total) {
      btn.textContent = "All";
    } else if (selected.size <= 2) {
      btn.textContent = [...selected].map(labelFor).join(", ");
    } else {
      btn.textContent = selected.size + " selected";
    }
  }

  function renderMenu() {
    menu.innerHTML = "";
    opts.forEach((o) => {
      if (isSection(o)) {
        menu.appendChild(el("div", { class: "ms-section", text: o.section }));
        return;
      }
      const row = el("label", { class: "ms-item" });
      const cb = el("input", { type: "checkbox" });
      cb.checked = selected.has(o.value);
      cb.dataset.value = String(o.value);
      cb.addEventListener("change", () => {
        if (cb.checked) selected.add(o.value); else selected.delete(o.value);
        // Duplicate values live in separate sections; keep every checkbox for
        // this value in step with the shared selection.
        menu.querySelectorAll('input[type="checkbox"]').forEach((box) => {
          if (box.dataset.value === String(o.value)) box.checked = selected.has(o.value);
        });
        renderButton();
        onChange([...selected]);
      });
      row.appendChild(cb);
      row.appendChild(el("span", { text: o.label }));
      menu.appendChild(row);
    });
  }

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    menu.hidden = !menu.hidden;
  });

  document.addEventListener("click", (e) => {
    if (!container.contains(e.target)) menu.hidden = true;
  });

  function setOptions(newOptions) {
    opts = newOptions || [];
    const valid = new Set(values());
    [...selected].forEach((v) => { if (!valid.has(v)) selected.delete(v); });
    renderButton();
    renderMenu();
  }

  function setValues(vals) {
    selected.clear();
    const valid = new Set(values());
    (vals || []).forEach((v) => { if (valid.has(v)) selected.add(v); });
    renderButton();
    renderMenu();
  }

  renderButton();
  renderMenu();
  return { setOptions, setValues, getValue: () => [...selected] };
}

// Filter profiles (Search + Movie Match): a "Save profile / Delete profile"
// row with one button per saved profile. Profiles are part of the server config
// (data/config.json) so they survive browser clears and travel with settings
// backups. getFilters() snapshots the current filter state; applyFilters()
// restores a profile into the page.
function FilterProfiles(host, page, getFilters, applyFilters) {
  let profiles = {};
  let epoch = 0;

  const row = el("div", { class: "prof-row" });
  const chips = el("div", { class: "prof-chips" });
  const status = el("span", { class: "muted prof-status", text: "" });

  const delWrap = el("div", { class: "prof-del-wrap" });
  const menu = el("div", { class: "prof-menu" });
  menu.hidden = true;

  function setStatus(text, isError) {
    status.textContent = text;
    status.classList.toggle("error", !!isError);
  }

  // Save this page's whole map; the chips change only after the server accepts
  // it, so a failed write never leaves a profile that looks saved.
  function persist(next) {
    const mine = ++epoch;
    const body = "page=" + encodeURIComponent(page) +
      "&profiles=" + encodeURIComponent(JSON.stringify(next));
    postJSON("/api/profiles", body)
      .then((data) => {
        if (mine !== epoch) return;  // a newer save superseded this one
        if (!data.ok) throw new Error(data.error || "Save failed");
        profiles = (data.profiles && data.profiles[page]) || {};
        setStatus("");
        renderChips();
      })
      .catch((err) => {
        if (mine === epoch) setStatus("Not saved: " + err.message, true);
      });
  }

  const names = () => Object.keys(profiles)
    .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));

  function renderChips() {
    chips.innerHTML = "";
    names().forEach((name) => {
      const b = el("button", { type: "button", class: "prof-btn prof-chip", text: name });
      b.title = "Load filters: " + name;
      b.addEventListener("click", () => applyFilters(profiles[name]));
      chips.appendChild(b);
    });
  }

  const saveBtn = el("button", { type: "button", class: "prof-btn prof-save", text: "Save profile" });
  saveBtn.title = "Save the current filter selections";
  saveBtn.addEventListener("click", () => {
    const name = (window.prompt("Profile name:") || "").trim();
    if (!name) return;
    setStatus("Saving…");
    const next = Object.assign({}, profiles, {
      [name]: JSON.parse(JSON.stringify(getFilters())),
    });
    persist(next);
  });

  const delBtn = el("button", { type: "button", class: "prof-btn prof-del", text: "Delete profile" });
  delBtn.title = "Delete a saved profile";
  delBtn.addEventListener("click", () => {
    menu.innerHTML = "";
    const saved = names();
    if (!saved.length) {
      menu.appendChild(el("span", { class: "muted prof-menu-empty", text: "No profiles saved." }));
    } else {
      saved.forEach((name) => {
        const item = el("button", { type: "button", class: "prof-menu-item", text: "✕ " + name });
        item.title = "Delete " + name;
        item.addEventListener("click", () => {
          const next = Object.assign({}, profiles);
          delete next[name];
          setStatus("Saving…");
          persist(next);
          menu.hidden = true;
        });
        menu.appendChild(item);
      });
    }
    menu.hidden = !menu.hidden;
  });
  document.addEventListener("click", (e) => {
    if (!row.contains(e.target)) menu.hidden = true;
  });

  delWrap.appendChild(delBtn);
  delWrap.appendChild(menu);
  row.appendChild(saveBtn);
  row.appendChild(delWrap);
  row.appendChild(chips);
  row.appendChild(status);
  host.appendChild(row);
  renderChips();

  // Ignore a slow initial load if a save already superseded it.
  getJSON("/api/profiles")
    .then((data) => {
      if (epoch) return;
      profiles = (data.profiles && data.profiles[page]) || {};
      renderChips();
    })
    .catch((err) => setStatus("Could not load profiles: " + err.message, true));
}

// A hover dropdown button (like the Google menu): shows a fixed-position menu
// of items (links or buttons) while the pointer is over the button or menu.
// ``onClick`` makes the label itself do something (the Sync pill resyncs both
// halves while its menu still offers each one on its own).
function hoverMenuButton(label, items, variant, onClick) {
  const wrap = el("span", { class: "id-google" });
  const btn = el("button", {
    type: "button",
    class: "id-google-btn" + (variant ? " id-btn-" + variant : ""),
    text: label,
  });
  wrap.appendChild(btn);
  if (!items.length) {
    if (onClick) btn.addEventListener("click", () => onClick(btn));
    else btn.disabled = true;
    return wrap;
  }
  btn.appendChild(el("span", { class: "id-google-caret", text: "▾" }));
  const menu = el("div", { class: "id-google-menu" });
  menu.hidden = true;
  items.forEach((it) => menu.appendChild(it));
  wrap.appendChild(menu);

  let hideTimer = null;
  const show = () => {
    clearTimeout(hideTimer);
    menu.hidden = false;
    const rct = wrap.getBoundingClientRect();
    const mw = menu.offsetWidth;
    const mh = menu.offsetHeight;
    let left = Math.round(rct.left);
    left = Math.max(8, Math.min(left, window.innerWidth - mw - 8));
    let top = Math.round(rct.bottom + 4);
    if (top + mh > window.innerHeight - 8) top = Math.max(8, rct.top - mh - 4);
    menu.style.left = left + "px";
    menu.style.top = top + "px";
  };
  const scheduleHide = () => {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { menu.hidden = true; }, 180);
  };
  wrap.addEventListener("mouseenter", show);
  wrap.addEventListener("mouseleave", scheduleHide);
  menu.addEventListener("mouseenter", () => clearTimeout(hideTimer));
  menu.addEventListener("mouseleave", scheduleHide);
  if (onClick) btn.addEventListener("click", () => onClick(btn));
  return wrap;
}

// A pill that acts rather than listing: same frame as the menus, no caret.
// With no handler (a row with no file on disk) it renders greyed out.
function pillButton(label, variant, onClick) {
  return hoverMenuButton(label, [], variant, onClick);
}

// A link item and a clickable button item for a hover menu.
function hoverMenuLink(href, text) {
  return el("a", { class: "id-google-item", href: href, target: "_blank", rel: "noopener", text: text });
}

function hoverMenuAction(text, onClick) {
  const item = el("button", { type: "button", class: "id-google-item id-google-item-btn", text: text });
  item.addEventListener("click", () => onClick(item));
  return item;
}

// ---- folder path dialog -----------------------------------------------------
//
// A browser cannot launch Explorer on the device viewing the page, and rows
// carry the Jellyfin path rather than the mapped one. "Show path" asks the
// server for the folder after the Media-path translation, then offers it for
// copying into Explorer on a Windows PC that can reach the share.

function copyTextFallback(text) {
  // JFTools is normally served over plain HTTP on the LAN, where the async
  // clipboard API is unavailable. execCommand still works there.
  const area = el("textarea", { class: "path-copy-area", readonly: "readonly" });
  area.value = text;
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  area.remove();
  return ok;
}

function copyText(text) {
  const value = String(text || "");
  if (!value) return Promise.resolve(false);
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(value)
      .then(() => true)
      .catch(() => copyTextFallback(value));
  }
  return Promise.resolve(copyTextFallback(value));
}

function showFolderPath(r) {
  if (!r || !r.path) return;

  const back = el("div", { class: "subdl-back" });
  const box = el("div", {
    class: "subdl path-dialog",
    role: "dialog",
    "aria-modal": "true",
    "aria-labelledby": "path-dialog-title",
    tabindex: "-1",
  });
  const close = () => {
    back.remove();
    document.removeEventListener("keydown", onKey);
  };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);

  box.appendChild(el("h3", { id: "path-dialog-title", text: "Folder path" }));
  box.appendChild(el("p", {
    class: "muted",
    text: "Copy this into Explorer on a Windows PC that can reach the share.",
  }));

  const list = el("div", { class: "path-dialog-list" });
  const status = el("div", { class: "muted path-dialog-status", text: "Resolving…" });
  box.appendChild(list);
  box.appendChild(status);

  const footer = el("div", { class: "row" });
  footer.appendChild(el("a", {
    class: "btn-link",
    href: "/files?path=" + encodeURIComponent(r.path),
    target: "_blank",
    rel: "noopener",
    text: "File browser",
  }));
  const closeBtn = el("button", { type: "button", text: "Close" });
  closeBtn.addEventListener("click", close);
  footer.appendChild(closeBtn);
  box.appendChild(footer);

  back.appendChild(box);
  document.body.appendChild(back);
  back.addEventListener("click", (e) => { if (e.target === back) close(); });
  box.focus();

  const addPath = (label, value) => {
    const row = el("div", { class: "path-dialog-row" });
    row.appendChild(el("div", { class: "path-dialog-label", text: label }));
    const line = el("div", { class: "path-dialog-line" });
    const code = el("code", { class: "path-dialog-value", text: value, title: value });
    const copy = el("button", { type: "button", class: "mini path-dialog-copy", text: "Copy" });
    copy.addEventListener("click", async () => {
      const ok = await copyText(value);
      copy.textContent = ok ? "Copied" : "Selected";
      copy.title = ok ? "Copied to the clipboard" : "Press Ctrl+C to copy the selected path";
      if (!ok) {
        const range = document.createRange();
        range.selectNodeContents(code);
        const sel = window.getSelection();
        if (sel) { sel.removeAllRanges(); sel.addRange(range); }
      }
      window.setTimeout(() => { copy.textContent = "Copy"; }, 1600);
    });
    line.appendChild(code);
    line.appendChild(copy);
    row.appendChild(line);
    list.appendChild(row);
  };

  getJSON("/api/paths/folder?path=" + encodeURIComponent(r.path) +
    "&is_dir=" + (r.type === "Series" ? "1" : "0"))
    .then((data) => {
      if (!data || !data.ok) throw new Error((data && data.error) || "Could not resolve the path.");
      const local = data.local_folder || "";
      const server = data.folder || "";
      status.hidden = true;
      if (local && local !== server) addPath("Local path", local);
      if (server) addPath(local && local !== server ? "JFTools path" : "Folder path", server);
      if (!local && !server) {
        status.hidden = false;
        status.textContent = "No folder path available.";
        status.classList.add("error");
        return;
      }
      if (!data.mapped) {
        list.appendChild(el("p", {
          class: "path-dialog-warn",
          text: "No Media path mapping matched — this is the path Jellyfin reported.",
        }));
      }
    })
    .catch((err) => {
      status.textContent = "Could not resolve the path: " + err.message;
      status.classList.add("error");
    });
}

// Remux a row's video into a fresh MKV. The server copies every stream into a
// temporary file, probes the copy and only then swaps it in (app/remux.py), so
// a failed copy leaves the original alone. Non-MKV files are renamed to .mkv.
async function remuxOne(path, node) {
  const name = String(path || "").replace(/^.*[\\/]/, "");
  if (!path || !name) return;
  const dot = name.lastIndexOf(".");
  const ext = dot > 0 ? name.slice(dot).toLowerCase() : "";
  const target = ext === ".mkv"
    ? name
    : name.slice(0, dot > 0 ? dot : name.length) + ".mkv";
  const detail = ext === ".mkv"
    ? "The container is rewritten in place; every stream is copied unchanged."
    : "The container is rewritten as " + target + "; every stream is copied unchanged.";
  if (!window.confirm(
    "Remux " + name + "?\n\n" + detail + "\n\n" +
    "It needs free space equal to the file size. The original is kept if anything fails."
  )) return;

  if (node) {
    node.disabled = true;
    node.textContent = "Remuxing…";
  }
  if (window.jfNotify) {
    window.jfNotify({
      kind: "info", title: "Remux started", message: name,
      source: "Search", timeout: 8000,
    });
  }
  let data;
  try {
    data = await requestJSON("/api/internal/remux", {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-JFTools": "1",
      },
      body: "path=" + encodeURIComponent(path),
    });
  } catch (err) {
    data = { ok: false, error: String(err) };
  } finally {
    if (node) {
      node.disabled = false;
      node.textContent = "Remux";
    }
  }
  if (window.jfNotifications) window.jfNotifications.checkNow();
  if (data && data.ok) {
    // Jellyfin learns the new path on its scan; refresh/rerender right away so
    // the row points at the remuxed file instead of the deleted one.
    if (data.renamed) {
      if (window.subdlRefresh) window.subdlRefresh();
      else window.setTimeout(() => window.location.reload(), 1200);
    } else if (window.audioRefresh && data.entry) {
      window.audioRefresh(path, data.entry);
    }
    return;
  }
  const message = (data && data.error) || "Remux failed.";
  // The server publishes a durable error before responding; only validation
  // errors (no notification id) need a toast of their own.
  if (!(data && data.notification_id) && window.jfNotify) {
    window.jfNotify({
      kind: "error", title: "Remux failed",
      message: name + " — " + message,
      source: "Search", sticky: true, url: "/logs", link_label: "View logs",
    });
  }
}

// ---- row actions -----------------------------------------------------------
//
// The action pills a row carries: Open ▾ · Sync ▾ · Play · Subfind ▾ ·
// Tracks ▾ and, where asked for, Google ▾. One builder so the Search,
// Movie Match and Libraries tables cannot drift apart; ``cfg.urls`` supplies
// the base URLs (Jellyfin/Radarr/Sonarr, empty when unconfigured) and
// ``cfg.google`` adds the trailing Google menu.

function rowActions(r, cfg) {
  cfg = cfg || {};
  const urls = cfg.urls || {};
  const enc = encodeURIComponent;
  const td = el("td", { class: "id-actions" });

  const openItems = [];
  if (r.id && urls.jellyfin) {
    openItems.push(hoverMenuLink(urls.jellyfin.replace(/\/+$/, "") + "/web/#/details?id=" + enc(r.id), "Jellyfin"));
  }
  if ((r.type === "Movie" || r.type === "Video") && urls.radarr) {
    openItems.push(hoverMenuLink(urls.radarr + enc(r.name), "Radarr"));
  } else if ((r.type === "Series" || r.type === "Episode") && urls.sonarr) {
    openItems.push(hoverMenuLink(urls.sonarr + enc(r.series || r.name), "Sonarr"));
  }
  if (r.path) {
    openItems.push(hoverMenuLink("/files?path=" + enc(r.path), "File browser"));
    openItems.push(hoverMenuAction("Show path", () => showFolderPath(r)));
  }
  td.appendChild(hoverMenuButton("Open", openItems, "open"));

  const syncItems = [];
  if (r.path) {
    syncItems.push(hoverMenuAction(
      "Jellyfin library", (node) => resyncOne(node, r.path, resyncLibrary, "Resyncing…")
    ));
    syncItems.push(hoverMenuAction(
      "Subtitles & audio", (node) => resyncOne(node, r.path, resyncTracks, "Resyncing…")
    ));
  }
  // Hover lists the two targets; clicking the pill runs both.
  td.appendChild(hoverMenuButton(
    "Sync", syncItems, "sync", r.path ? (node) => resyncBoth(node, r.path) : null
  ));

  // A series row's path is a folder: there is no file to play or probe.
  const playable = r.path && r.type !== "Series";
  td.appendChild(pillButton("Play", "play", playable ? () => playVideo(r.path) : null));
  // Clicking Subfind opens the dialog; hovering it offers Subber. The link is a
  // plain anchor (no target) so subber:// reaches the OS handler. Subber can
  // only open the path from its own view of the share, so the item appears only
  // when Media paths supplies a local path for this file.
  const subfindItems = [];
  if (playable && r.local_path) {
    subfindItems.push(el("a", {
      class: "id-google-item",
      href: "subber://add?path=" + enc(r.local_path),
      text: "Queue in Subber",
      title: "Queue this file in Subber",
    }));
  }
  td.appendChild(hoverMenuButton(
    "Subfind", subfindItems, "sfind", playable ? () => subfindOpen(r.path) : null
  ));
  // Clicking Tracks still opens the dialog; hovering it offers Remux.
  const remuxItem = playable
    ? hoverMenuAction("Remux", (node) => remuxOne(r.path, node))
    : null;
  if (remuxItem) {
    remuxItem.title = "Rewrite the container as MKV with every stream copied unchanged";
  }
  td.appendChild(hoverMenuButton(
    "Tracks", remuxItem ? [remuxItem] : [], "audio",
    playable ? () => audioOpen(r.path) : null
  ));

  if (cfg.google) td.appendChild(rowGoogleMenu(r));
  return td;
}

// Title used for external lookups: the show for series/episodes, else the name.
function rowLookupTitle(r) {
  if (r.type === "Series" || r.type === "Episode") return r.series || r.name || "";
  return r.name || "";
}

// Candidate years: the on-disk year(s) from the filename/folder, then Jellyfin's.
function rowYears(r) {
  const yrs = [];
  const grab = (s) => {
    if (!s) return;
    const re = /\b(?:19|20)\d{2}\b/g;
    let m;
    while ((m = re.exec(s)) !== null) {
      const y = parseInt(m[0], 10);
      if (y >= 1900 && y <= 2100 && yrs.indexOf(y) === -1) yrs.push(y);
    }
  };
  grab(r.file);
  if (r.path) {
    grab(r.path.replace(/[\\/][^\\/]*$/, "").split(/[\\/]/).pop());
  }
  if (r.year != null && yrs.indexOf(r.year) === -1) yrs.push(r.year);
  return yrs;
}

// A cleaned title from the on-disk filename (extension/release tags stripped).
function rowDiskTitle(r) {
  let s = (r.file || "").replace(/\.[A-Za-z0-9]{2,5}$/, "");
  s = s.replace(/[._]+/g, " ");
  s = s.replace(/[\[\](){}]/g, " ");
  s = s.replace(/\b(2160p|1080p|720p|480p|4k|uhd|hdr10?|hdr|dv|sdr|bluray|blu-?ray|brrip|bdrip|bd-?remux|remux|webrip|web-?dl|webdl|web|hdrip|dvdrip|dvd|hdtv|cam|x264|x265|h264|h265|hevc|avc|xvid|divx|10bit|8bit|aac|ac3|eac3|ddp?|dts|truehd|atmos|flac|mp3|5\.1|7\.1|2\.0|yts|yify|rarbg|proper|repack|extended|unrated|remastered|multi|dual\s?audio|amzn|nf|hulu|itunes)\b/gi, " ");
  s = s.replace(/[^\p{L}\p{N}]+/gu, " ");
  return s.replace(/\s+/g, " ").trim();
}

// Google search queries for the hover menu on the "Google" button.
function rowGoogleQueries(r) {
  const title = rowLookupTitle(r);
  if (!title) return [];
  const year = r.year ? String(r.year) : "";
  const years = rowYears(r);

  let yq = "Which year was " + title + " released";
  if (years.length >= 2) yq += "; was it " + years[0] + " or " + years[1];
  else if (years.length === 1) yq += "; was it " + years[0];

  const items = [
    { label: "Ask about year", q: yq },
    { label: "IMDB", q: title + (year ? " " + year : "") + " imdb" },
    { label: "Language", q: "What is the original language of " + title + (year ? " " + year : "") },
  ];
  const disk = rowDiskTitle(r);
  if (disk) {
    items.unshift({ label: "Same movie", q: 'Is "' + disk + '" the same movie as "' + title + '"' });
  }
  return items;
}

function rowGoogleMenu(r) {
  const wrap = el("span", { class: "id-google" });
  const btn = el("button", { type: "button", class: "id-google-btn id-btn-google", text: "Google" });
  btn.appendChild(el("span", { class: "id-google-caret", text: "▾" }));
  wrap.appendChild(btn);

  const items = rowGoogleQueries(r);
  if (!items.length) {
    btn.disabled = true;
    return wrap;
  }

  const menu = el("div", { class: "id-google-menu" });
  menu.hidden = true;
  items.forEach((it) => {
    menu.appendChild(el("a", {
      class: "id-google-item",
      href: "https://www.google.com/search?q=" + encodeURIComponent(it.q),
      target: "_blank",
      rel: "noopener",
      text: it.label,
      title: it.q,
    }));
  });
  wrap.appendChild(menu);

  let hideTimer = null;
  const show = () => {
    clearTimeout(hideTimer);
    menu.hidden = false;
    const rct = wrap.getBoundingClientRect();
    const mw = menu.offsetWidth;
    const mh = menu.offsetHeight;
    let left = Math.round(rct.left);
    left = Math.max(8, Math.min(left, window.innerWidth - mw - 8));
    let top = Math.round(rct.bottom + 4);
    if (top + mh > window.innerHeight - 8) top = Math.max(8, rct.top - mh - 4);
    menu.style.left = left + "px";
    menu.style.top = top + "px";
  };
  const scheduleHide = () => {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { menu.hidden = true; }, 180);
  };

  wrap.addEventListener("mouseenter", show);
  wrap.addEventListener("mouseleave", scheduleHide);
  menu.addEventListener("mouseenter", () => clearTimeout(hideTimer));
  menu.addEventListener("mouseleave", scheduleHide);

  return wrap;
}

let statusTimer = null;

// Poll a "/status" endpoint until it reports no longer "running".
// onUpdate(status) runs each tick (including the final one);
// onDone(status) runs once polling stops.
function startStatusPoll(url, onUpdate, onDone, interval) {
  if (statusTimer) return;
  const tick = async () => {
    let s = null;
    try {
      s = await getJSON(url);
      onUpdate(s);
    } catch (err) {
      /* keep polling */
    }
    if (s && s.status !== "running") {
      stopStatusPoll();
      // The server publishes a durable notification at the end of scans and
      // fetches; pull it now instead of waiting for the next global poll.
      if (window.jfNotifications) window.jfNotifications.checkNow();
      if (onDone) onDone(s);
      return;
    }
    statusTimer = setTimeout(tick, interval || 2000);
  };
  statusTimer = setTimeout(tick, 1000);
}

function stopStatusPoll() {
  if (statusTimer) {
    clearTimeout(statusTimer);
    statusTimer = null;
  }
}

function serializeForm(form) {
  const parts = [];
  new FormData(form).forEach((value, key) => {
    parts.push(encodeURIComponent(key) + "=" + encodeURIComponent(value));
  });
  return parts.join("&");
}

function showSpinner(resultEl) {
  resultEl.hidden = false;
  resultEl.innerHTML = "";
  resultEl.appendChild(el("span", { class: "spinner" }));
}

function showMessage(resultEl, data) {
  resultEl.innerHTML = "";
  resultEl.appendChild(el("p", {
    class: data.ok ? "ok" : "error",
    text: data.message || data.error || "Done.",
  }));
}

function bindFormSubmit(formId, url, resultId) {
  const form = document.getElementById(formId);
  const resultEl = document.getElementById(resultId);
  if (!form || !resultEl) return;
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    showSpinner(resultEl);
    try {
      const data = await postJSON(url, serializeForm(form));
      showMessage(resultEl, data);
    } catch (err) {
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", { class: "error", text: String(err) }));
    }
  });
}

function bindApiKeys() {
  const form = document.getElementById("apikey-form");
  const resultEl = document.getElementById("apikey-result");
  if (form && resultEl) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      showSpinner(resultEl);
      try {
        const data = await postJSON("/settings/api-keys", serializeForm(form));
        if (data.ok) {
          resultEl.innerHTML = "";
          resultEl.appendChild(el("p", {
            class: "ok",
            text: "API key created — copy it now, it is shown only once:",
          }));
          const code = el("code", { text: data.key });
          code.style.wordBreak = "break-all";
          resultEl.appendChild(code);
          form.reset();
          setTimeout(() => window.location.reload(), 6000);
        } else {
          showMessage(resultEl, data);
        }
      } catch (err) {
        resultEl.innerHTML = "";
        resultEl.appendChild(el("p", { class: "error", text: String(err) }));
      }
    });
  }
  document.querySelectorAll("[data-revoke-key]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!window.confirm("Revoke this API key? Instances using it stop working at once.")) return;
      try {
        const data = await postJSON(
          "/settings/api-keys/revoke",
          "key=" + encodeURIComponent(btn.dataset.revokeKey),
        );
        if (data.ok) window.location.reload();
        else window.alert(data.error || "Could not revoke the key.");
      } catch (err) {
        window.alert(String(err));
      }
    });
  });
}

function bindRemoteSync() {
  const runBtn = document.getElementById("remotesync-now");
  const resultEl = document.getElementById("remotesync-result");
  if (!runBtn || !resultEl) return;
  runBtn.addEventListener("click", async () => {
    runBtn.disabled = true;
    const label = runBtn.textContent;
    runBtn.textContent = "Importing…";
    showSpinner(resultEl);
    try {
      const data = await postJSON("/api/remotesync/run", "");
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", {
        class: data.ok ? "ok" : "error",
        text: data.message || data.error || "Done.",
      }));
      if (window.jfNotifications) window.jfNotifications.checkNow();
    } catch (err) {
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", { class: "error", text: String(err) }));
    } finally {
      runBtn.disabled = false;
      runBtn.textContent = label;
    }
  });
}

function bindOsAccounts() {
  const form = document.getElementById("os-account-form");
  const resultEl = document.getElementById("os-account-result");
  if (form && resultEl) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      showSpinner(resultEl);
      try {
        const data = await postJSON(
          "/settings/opensubtitles/accounts",
          serializeForm(form),
        );
        if (data.ok) {
          window.location.reload();
        } else {
          showMessage(resultEl, data);
        }
      } catch (err) {
        resultEl.innerHTML = "";
        resultEl.appendChild(el("p", { class: "error", text: String(err) }));
      }
    });
  }
  document.querySelectorAll("[data-os-remove]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const name = btn.dataset.osRemove;
      if (!window.confirm(`Remove the OpenSubtitles account ${name}?`)) return;
      try {
        const data = await postJSON(
          "/settings/opensubtitles/accounts/remove",
          "username=" + encodeURIComponent(name),
        );
        if (data.ok) window.location.reload();
        else window.alert(data.error || "Could not remove the account.");
      } catch (err) {
        window.alert(String(err));
      }
    });
  });
}

function bindSettings() {
  bindFormSubmit("jellyfin-form", "/settings", "jellyfin-result");
  bindFormSubmit("auth-form", "/settings/auth", "auth-result");
  bindFormSubmit("integrations-form", "/settings/integrations", "integrations-result");
  bindFormSubmit("timezone-form", "/settings/timezone", "timezone-result");
  bindFormSubmit("files-form", "/settings/files", "files-result");
  bindFormSubmit("subtitle-prefs-form", "/settings/subtitles", "subtitle-prefs-result");
  bindFormSubmit("opensubtitles-form", "/settings/opensubtitles", "opensubtitles-result");
  bindFormSubmit("play-cache-form", "/settings/play-cache", "play-cache-result");
  bindFormSubmit("remotesync-form", "/settings/remote-sync", "remotesync-result");
  bindApiKeys();
  bindRemoteSync();
  bindOsAccounts();
  bindSettingsBackup();
  bindPathMaps();

  const testBtn = document.getElementById("test-btn");
  const resultEl = document.getElementById("jellyfin-result");
  if (!testBtn || !resultEl) return;

  testBtn.addEventListener("click", async () => {
    const form = document.getElementById("jellyfin-form");
    showSpinner(resultEl);
    testBtn.disabled = true;
    try {
      const data = await postJSON("/api/settings/test", serializeForm(form));
      resultEl.innerHTML = "";
      renderResult(resultEl, data);
    } catch (err) {
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", { class: "error", text: String(err) }));
    } finally {
      testBtn.disabled = false;
    }
  });

  const osTestBtn = document.getElementById("os-test-btn");
  const osResultEl = document.getElementById("opensubtitles-result");
  if (!osTestBtn || !osResultEl) return;

  osTestBtn.addEventListener("click", async () => {
    const form = document.getElementById("opensubtitles-form");
    showSpinner(osResultEl);
    osTestBtn.disabled = true;
    try {
      const data = await postJSON("/api/settings/opensubtitles/test", serializeForm(form));
      osResultEl.innerHTML = "";
      renderResult(osResultEl, data);
    } catch (err) {
      osResultEl.innerHTML = "";
      osResultEl.appendChild(el("p", { class: "error", text: String(err) }));
    } finally {
      osTestBtn.disabled = false;
    }
  });
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  return (n / 1024 / 1024 / 1024).toFixed(1) + " GB";
}

function bindSettingsBackup() {
  const exportBtn = document.getElementById("export-btn");
  const importBtn = document.getElementById("import-btn");
  const fileInput = document.getElementById("import-file");
  const resultEl = document.getElementById("backup-result");
  if (!exportBtn || !importBtn || !fileInput || !resultEl) return;

  exportBtn.addEventListener("click", () => {
    window.location.href = "/settings/export";
  });

  importBtn.addEventListener("click", () => fileInput.click());

  fileInput.addEventListener("change", async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    const body = new FormData();
    body.append("file", file);
    showSpinner(resultEl);
    try {
      const resp = await fetch("/settings/import", { method: "POST", body });
      if (resp.status === 401) {
        window.location.href = "/login";
        return;
      }
      const data = await resp.json();
      showMessage(resultEl, data);
      if (data.ok) setTimeout(() => window.location.reload(), 1200);
    } catch (err) {
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", { class: "error", text: String(err) }));
    } finally {
      fileInput.value = "";
    }
  });

  const downloadBtn = document.getElementById("backup-download");
  if (downloadBtn) {
    downloadBtn.addEventListener("click", () => {
      window.location.href = "/settings/backup/download";
    });
  }

  const restoreBtn = document.getElementById("backup-restore-btn");
  const restoreFile = document.getElementById("backup-restore-file");
  if (restoreBtn && restoreFile) {
    restoreBtn.addEventListener("click", () => restoreFile.click());
    restoreFile.addEventListener("change", async () => {
      const file = restoreFile.files && restoreFile.files[0];
      if (!file) return;
      const ok = window.confirm(
        "Restore " + file.name + "?\n\n" +
        "This replaces settings, schedules, scan results and Movie Match data. " +
        "JFTools must be restarted afterwards."
      );
      if (!ok) {
        restoreFile.value = "";
        return;
      }
      const body = new FormData();
      body.append("file", file);
      showSpinner(resultEl);
      try {
        const resp = await fetch("/api/backup/restore", { method: "POST", body });
        if (resp.status === 401) {
          window.location.href = "/login";
          return;
        }
        const data = await resp.json();
        showMessage(resultEl, data);
      } catch (err) {
        resultEl.innerHTML = "";
        resultEl.appendChild(el("p", { class: "error", text: String(err) }));
      } finally {
        restoreFile.value = "";
      }
    });
  }

  const form = document.getElementById("backup-form");
  const settingsResult = document.getElementById("backup-settings-result");
  const listBody = document.getElementById("backup-list");
  const listWrap = document.getElementById("backup-list-wrap");
  const listCount = document.getElementById("backup-list-count");
  const nowBtn = document.getElementById("backup-now");

  function renderList(data) {
    if (!listBody || !listWrap) return;
    const backups = (data && data.backups) || [];
    listWrap.hidden = false;
    listBody.innerHTML = "";
    if (!backups.length) {
      listBody.appendChild(el("tr", {}, [
        el("td", { colspan: "4", class: "muted", text: "No backups yet." }),
      ]));
    } else {
      backups.forEach((b) => {
        const tr = el("tr");
        tr.appendChild(el("td", { text: b.name }));
        tr.appendChild(el("td", { class: "muted", text: fmtBytes(b.size) }));
        tr.appendChild(el("td", {
          class: "muted",
          text: fmtDate(new Date(b.created_at * 1000).toISOString()),
        }));
        const actions = el("td", { class: "nowrap" });
        const dl = el("a", {
          href: "/api/backup/file?name=" + encodeURIComponent(b.name),
          class: "btn",
          text: "Download",
        });
        dl.setAttribute("download", b.name);
        const del = el("button", { type: "button", class: "btn-danger", text: "Delete" });
        del.addEventListener("click", async () => {
          if (!window.confirm("Delete " + b.name + "?")) return;
          try {
            const d = await postJSON("/api/backup/delete", "name=" + encodeURIComponent(b.name));
            if (settingsResult) showMessage(settingsResult, d);
            if (d.ok) await refreshList();
          } catch (err) {
            if (settingsResult) {
              settingsResult.innerHTML = "";
              settingsResult.appendChild(el("p", { class: "error", text: String(err) }));
            }
          }
        });
        actions.appendChild(dl);
        actions.appendChild(del);
        tr.appendChild(actions);
        listBody.appendChild(tr);
      });
    }
    if (listCount) {
      const keep = data && data.keep ? data.keep : 0;
      listCount.textContent = backups.length + " saved" +
        (keep ? " — keeping the newest " + keep : " — no limit");
    }
  }

  async function refreshList() {
    if (!listBody) return;
    try {
      renderList(await getJSON("/api/backup/list"));
    } catch (err) {
      if (listCount) listCount.textContent = "Could not load backups.";
    }
  }

  if (form && settingsResult) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      showSpinner(settingsResult);
      try {
        const data = await postJSON("/settings/backup", serializeForm(form));
        showMessage(settingsResult, data);
        if (data.ok) await refreshList();
      } catch (err) {
        settingsResult.innerHTML = "";
        settingsResult.appendChild(el("p", { class: "error", text: String(err) }));
      }
    });
  }

  if (nowBtn && settingsResult) {
    nowBtn.addEventListener("click", async () => {
      showSpinner(settingsResult);
      nowBtn.disabled = true;
      try {
        const data = await postJSON("/api/backup/now");
        showMessage(settingsResult, data);
        if (window.jfNotifications) window.jfNotifications.checkNow();
        if (data.ok) renderList({ backups: data.backups || [], keep: data.keep });
      } catch (err) {
        settingsResult.innerHTML = "";
        settingsResult.appendChild(el("p", { class: "error", text: String(err) }));
      } finally {
        nowBtn.disabled = false;
      }
    });
  }

  refreshList();
}

function bindPathMaps() {
  const rowsEl = document.getElementById("paths-rows");
  const addBtn = document.getElementById("paths-add");
  const prefillBtn = document.getElementById("paths-prefill");
  const saveBtn = document.getElementById("paths-save");
  const resultEl = document.getElementById("paths-result");
  if (!rowsEl || !addBtn || !saveBtn || !resultEl) return;

  let maps = [];
  const dataEl = document.getElementById("paths-data");
  if (dataEl) {
    try { maps = JSON.parse(dataEl.textContent) || []; } catch (e) { maps = []; }
  }

  function rowEl(m) {
    const div = el("div", { class: "paths-row" });
    const fromInput = el("input", { type: "text", placeholder: "/Filmer", value: (m && m.from) || "" });
    const toInput = el("input", { type: "text", placeholder: "\\\\NAS\\Filmer", value: (m && m.to) || "" });
    const localInput = el("input", {
      type: "text",
      placeholder: "\\\\NAS\\Media\\Filmer",
      value: (m && m.local) || "",
      title: "Optional: the same folder as other apps on this machine (Subber) see it",
    });
    const testBtn = el("button", { type: "button", text: "Test" });
    const testOut = el("span", { class: "path-test" });
    const rmBtn = el("button", { type: "button", class: "btn-danger", text: "Remove" });

    const describeProbe = (d) => {
      const bits = [d.exists ? "exists" : "missing"];
      if (d.exists) {
        bits.push(d.is_dir ? "directory" : "file");
        bits.push(d.readable ? "readable" : "not readable");
        bits.push(d.writable ? "writable" : "not writable");
      }
      return "→ " + (d.resolved || "") + "  (" + bits.join(", ") + ")";
    };

    testBtn.addEventListener("click", async () => {
      const path = fromInput.value.trim();
      const to = toInput.value.trim();
      const local = localInput.value.trim();
      if (!path && !to && !local) { testOut.textContent = "Fill in a path first."; return; }
      testOut.textContent = "…";
      try {
        const resp = await fetch("/api/paths/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: path, to: to, local: local }),
        });
        if (resp.status === 401) { window.location.href = "/login"; return; }
        const d = await resp.json();
        if (d.error) { testOut.textContent = d.error; return; }
        let text = describeProbe(d);
        if (d.local) text += "  ·  local " + describeProbe(d.local);
        testOut.textContent = text;
      } catch (err) {
        testOut.textContent = String(err);
      }
    });

    rmBtn.addEventListener("click", () => div.remove());

    div.appendChild(fromInput);
    div.appendChild(el("span", { class: "path-arrow", text: "→" }));
    div.appendChild(toInput);
    div.appendChild(el("span", { class: "path-arrow", text: "→" }));
    div.appendChild(localInput);
    div.appendChild(testBtn);
    div.appendChild(testOut);
    div.appendChild(rmBtn);
    return div;
  }

  function render() {
    rowsEl.innerHTML = "";
    (maps.length ? maps : [null]).forEach((m) => rowsEl.appendChild(rowEl(m)));
  }

  function readRows() {
    const out = [];
    rowsEl.querySelectorAll(".paths-row").forEach((row) => {
      const inputs = row.querySelectorAll("input");
      out.push({
        from: inputs[0].value.trim(),
        to: inputs[1].value.trim(),
        local: inputs[2].value.trim(),
      });
    });
    return out;
  }

  addBtn.addEventListener("click", () => {
    maps.push({ from: "", to: "", local: "" });
    render();
  });

  if (prefillBtn) {
    prefillBtn.addEventListener("click", async () => {
      prefillBtn.disabled = true;
      showSpinner(resultEl);
      try {
        let data = await getJSON("/api/libraries");
        let libs = (data && data.libraries) || [];
        if (!libs.length) {
          // No cached data yet: kick a refresh and wait for it to finish.
          try { await postJSON("/api/libraries/refresh", null); } catch (e) {}
          await new Promise((resolve) => {
            startStatusPoll("/api/libraries/status", () => {}, () => resolve(), 800);
          });
          data = await getJSON("/api/libraries");
          libs = (data && data.libraries) || [];
        }
        const locations = [];
        libs.forEach((lib) => (lib.locations || []).forEach((loc) => {
          if (loc && !locations.includes(loc)) locations.push(loc);
        }));
        if (!locations.length) {
          showMessage(resultEl, { ok: false, error: "No library folders found." });
          return;
        }
        // Keep whatever is typed already (drop fully empty rows), then fill the
        // Jellyfin and machine paths from the library so the rows are saveable.
        maps = readRows().filter((m) => m.from || m.to || m.local);
        const index = new Map(maps.map((m, i) => [m.from, i]));
        let added = 0;
        let filled = 0;
        locations.forEach((loc) => {
          if (index.has(loc)) {
            const row = maps[index.get(loc)];
            if (!row.to) { row.to = loc; filled += 1; }
          } else {
            maps.push({ from: loc, to: loc, local: "" });
            index.set(loc, maps.length - 1);
            added += 1;
          }
        });
        render();
        const parts = [];
        if (added) parts.push("added " + added);
        if (filled) parts.push("filled in " + filled);
        showMessage(resultEl, {
          ok: true,
          message: parts.length
            ? "Library paths " + parts.join(", ") + ". Edit the right-hand path if it differs, then save."
            : "All library paths are already listed and set.",
        });
      } catch (err) {
        resultEl.innerHTML = "";
        resultEl.appendChild(el("p", { class: "error", text: String(err) }));
      } finally {
        prefillBtn.disabled = false;
      }
    });
  }

  saveBtn.addEventListener("click", async () => {
    const collected = [];
    rowsEl.querySelectorAll(".paths-row").forEach((row) => {
      const inputs = row.querySelectorAll("input");
      const from = inputs[0].value.trim();
      const to = inputs[1].value.trim();
      const local = inputs[2].value.trim();
      if (from && to) collected.push({ from: from, to: to, local: local });
    });
    showSpinner(resultEl);
    try {
      const resp = await fetch("/settings/paths", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ maps: collected }),
      });
      if (resp.status === 401) { window.location.href = "/login"; return; }
      const d = await resp.json();
      showMessage(resultEl, d);
      if (d.ok) { maps = collected; render(); }
    } catch (err) {
      resultEl.innerHTML = "";
      resultEl.appendChild(el("p", { class: "error", text: String(err) }));
    }
  });

  render();
}

function renderRecentScans(body, scans) {
  scans.forEach((s) => {
    const age = s.age < 60 ? s.age + "s ago" : Math.round(s.age / 60) + " min ago";
    const row = el("div", { class: "task" });
    row.appendChild(el("div", { class: "task-label", text: "Scan " + s.name }));
    row.appendChild(el("div", { class: "task-progress muted", text: "Started " + age }));
    body.appendChild(row);
  });
}

function renderRunningTasks(body, running) {
  running.forEach((task) => {
    const pct = (task.progress === null || task.progress === undefined)
      ? null
      : Math.max(0, Math.min(100, Math.round(task.progress)));
    const row = el("div", { class: "task" });
    row.appendChild(el("div", {
      class: "task-label",
      text: pct === null ? task.name : task.name + " — " + pct + "%",
    }));
    if (pct === null) {
      row.appendChild(el("div", { class: "task-progress muted", text: "Running…" }));
    } else {
      const bar = el("div", { class: "progress" });
      bar.appendChild(el("div", { class: "progress-fill", style: "width:" + pct + "%" }));
      row.appendChild(bar);
    }
    body.appendChild(row);
  });
}

function renderActivityLog(body, act) {
  if (!act.ok) {
    body.appendChild(el("p", { class: "error", text: act.error }));
    return;
  }
  if (!act.entries || act.entries.length === 0) {
    body.appendChild(el("p", { class: "muted", text: "No recent activity." }));
    return;
  }
  const table = el("table");
  const thead = el("thead");
  const hr = el("tr");
  hr.appendChild(el("th", { text: "When" }));
  hr.appendChild(el("th", { text: "Activity" }));
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = el("tbody");
  act.entries.forEach((e) => {
    const tr = el("tr");
    tr.appendChild(el("td", { class: "muted nowrap", text: e.date || "" }));
    const detail = e.short_overview ? e.name + " — " + e.short_overview : e.name;
    tr.appendChild(el("td", { text: detail }));
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  body.appendChild(table);
}

function renderActivity(body, tasks, act) {
  body.innerHTML = "";
  const running = tasks.ok && tasks.running ? tasks.running : [];
  const scans = tasks.ok && tasks.recent_scans ? tasks.recent_scans : [];

  if (running.length === 0 && scans.length === 0) {
    body.appendChild(el("p", { class: "muted", text: "No active tasks." }));
  } else {
    renderRecentScans(body, scans);
    renderRunningTasks(body, running);
  }

  body.appendChild(el("h3", { class: "activity-heading", text: "Recent activity" }));
  renderActivityLog(body, act);
}

async function refreshActivity() {
  const body = document.getElementById("activity-body");
  try {
    const [tasks, act] = await Promise.all([
      getJSON("/api/jellyfin/tasks"),
      getJSON("/api/jellyfin/activity"),
    ]);
    renderActivity(body, tasks, act);
  } catch (err) {
    body.innerHTML = "";
    body.appendChild(el("p", { class: "error", text: String(err) }));
  }
}

const activityLive = LiveToggle("activity-live", "jftools.activity.live", 3000, refreshActivity);

// Show a red dot on the About nav link when a newer release is available.
async function checkUpdateDot() {
  const dot = document.getElementById("update-dot");
  if (!dot) return;
  try {
    const data = await getJSON("/api/about");
    if (data && data.update_available) dot.hidden = false;
  } catch (e) {
    /* ignore — leave the dot hidden */
  }
}

// Users nav dot: green = watching, orange = paused, red = idle. Hidden entirely
// when the "User watching" job is disabled (the dot would be pointless).
function applyWatchDot(data) {
  const dot = document.getElementById("watch-dot");
  if (!dot) return;
  if (!data || !data.active) {
    dot.hidden = true;
    return;
  }
  dot.hidden = false;
  dot.className = "watch-dot " + (data.status === "watching" ? "watching"
    : data.status === "paused" ? "paused" : "idle");
  // The dot tracks playback, not presence: users can be Online with nothing
  // playing. Say so, because a red dot next to Online rows reads as a bug.
  dot.title = data.status === "watching" ? "Someone is watching"
    : data.status === "paused" ? "Playback is paused"
    : "Nobody is watching (users can still be online)";
}

async function pollWatchDot() {
  try {
    applyWatchDot(await getJSON("/api/users/watching"));
  } catch (e) {
    /* ignore — leave the dot as-is */
  }
}

function startWatchDot() {
  if (!document.getElementById("watch-dot")) return;
  pollWatchDot();
  setInterval(() => { if (!document.hidden) pollWatchDot(); }, 15000);
}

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
  if (resp.jellyfin_url && item.name) {
    const href = resp.jellyfin_url.replace(/\/+$/, "") + "/web/#/details?id=" + encodeURIComponent(desc.itemId);
    links.appendChild(el("a", { class: "pop-link", href: href, target: "_blank", rel: "noopener", text: "Open in Jellyfin" }));
  }
  if ((item.type === "Movie" || item.type === "Video") && resp.radarr_url) {
    links.appendChild(el("a", {
      class: "pop-link",
      href: resp.radarr_url + encodeURIComponent(item.name),
      target: "_blank",
      rel: "noopener",
      text: "Radarr",
    }));
  } else if ((item.type === "Series" || item.type === "Episode") && resp.sonarr_url) {
    links.appendChild(el("a", {
      class: "pop-link",
      href: resp.sonarr_url + encodeURIComponent(item.series || item.name),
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
    return data.ok
      ? { ok: true, text: "Rescan started" }
      : { ok: false, text: data.error || "Rescan failed" };
  } catch (err) {
    return { ok: false, text: "Rescan failed" };
  }
}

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
  setTimeout(() => {
    node.textContent = prev;
    node.title = "";
    delete node.dataset.busy;
  }, 2500);
}

// The Sync pill: both targets, each marked so a failure is visible.
async function resyncBoth(node, path) {
  if (!path || node.dataset.busy) return;
  node.dataset.busy = "1";
  const prev = node.textContent;
  node.textContent = "Syncing…";
  const [lib, tracks] = await Promise.all([resyncLibrary(path), resyncTracks(path)]);
  const mark = (r) => (r.ok ? "✓" : "✗");
  node.textContent = mark(lib) + " Library · " + mark(tracks) + " Tracks";
  node.title = "Jellyfin library: " + lib.text + " · Subtitles & audio: " + tracks.text;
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
