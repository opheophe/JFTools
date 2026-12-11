"use strict";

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
  // The actual unread events, not just a count: the badge colour is the worst
  // severity in this set, so arrival order does not matter.
  unread: new Map(),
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

// Effective severity: the notification's own kind, raised by any detail line
// it carries. The server also sends a ready-made "severity" on summaries and
// full events; the rest is a fallback for direct jfNotify() calls and old data.
const JF_NOTIF_SEVERITY_RANK = { info: 0, success: 1, warning: 2, error: 3 };
const JF_NOTIF_SEVERITY_LABEL = {
  info: "Info", success: "Success", warning: "Warning", error: "Error",
};

function jfNotifLineSeverity(level) {
  const name = String(level || "").toUpperCase();
  if (name === "ERROR" || name === "CRITICAL" || name === "FATAL" || name === "CRIT") {
    return "error";
  }
  if (name === "WARN" || name === "WARNING") return "warning";
  return null;
}

function jfNotifSeverity(event) {
  const source = event || {};
  let severity = jfNotifKind(source.kind);
  const stored = source.severity;
  if (typeof stored === "string" && Object.prototype.hasOwnProperty.call(JF_NOTIF_SEVERITY_RANK, stored)) {
    severity = stored;
  }
  // List summaries omit the lines but carry their counts.
  if (Number(source.error_count) > 0) {
    severity = "error";
  } else if (Number(source.warning_count) > 0 && JF_NOTIF_SEVERITY_RANK[severity] < 2) {
    severity = "warning";
  }
  // A full event has the actual levels, including CRITICAL/FATAL.
  if (Array.isArray(source.details)) {
    source.details.forEach((line) => {
      const lineSeverity = jfNotifLineSeverity(line && line.level);
      if (lineSeverity && JF_NOTIF_SEVERITY_RANK[lineSeverity] > JF_NOTIF_SEVERITY_RANK[severity]) {
        severity = lineSeverity;
      }
    });
  }
  return severity;
}

function jfNotifSeverityLabel(severity) {
  return JF_NOTIF_SEVERITY_LABEL[severity] || "Info";
}

function jfNotifSeverityText(severity) {
  return "highest severity: " + jfNotifSeverityLabel(severity);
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
  const severity = jfNotifSeverity({ ...opts, kind: kind });
  const id = opts.id === undefined || opts.id === null ? null : Number(opts.id);
  if (id !== null && jfNotifState.shownIds.has(id)) return null;
  const key = opts.key || (id !== null ? "id:" + id : null);
  if (key && jfNotifState.toastKeys.has(key)) return jfNotifState.toastKeys.get(key);

  const sticky = opts.sticky === undefined ? severity === "error" : !!opts.sticky;
  const timeout = sticky
    ? 0
    : (opts.timeout === undefined ? (severity === "warning" ? 10000 : 7000) : Number(opts.timeout));

  const label = jfNotifSeverityLabel(severity);
  const toast = el("div", {
    class: "jf-toast jf-toast-" + severity,
    role: severity === "error" ? "alert" : "status",
    "data-kind": kind,
    "data-severity": severity,
    title: "Severity: " + label,
  });
  if (id !== null) toast.dataset.notificationId = String(id);

  toast.appendChild(el("div", {
    class: "jf-toast-icon",
    "aria-hidden": "true",
    text: jfNotifIcon(severity),
  }));

  const body = el("div", { class: "jf-toast-body" });
  body.appendChild(el("div", {
    class: "jf-toast-title",
    text: String(opts.title || (severity === "error" ? "Something went wrong" : "Task finished")),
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
  body.setAttribute(
    "aria-label",
    "View details: " + String(opts.title || "task") + " (" + label + ")",
  );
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
    severity: event.severity,
  });
}

function jfNotifUnreadSeverity() {
  let severity = "info";
  jfNotifState.unread.forEach((event) => {
    const eventSeverity = jfNotifSeverity(event);
    if (JF_NOTIF_SEVERITY_RANK[eventSeverity] > JF_NOTIF_SEVERITY_RANK[severity]) {
      severity = eventSeverity;
    }
  });
  return severity;
}

function jfNotifBadge() {
  const badge = document.getElementById("notif-badge");
  if (!badge) return;
  const count = jfNotifState.unread.size;
  badge.hidden = count === 0;
  badge.textContent = count > 99 ? "99+" : String(count);
  const severity = jfNotifUnreadSeverity();
  const label = jfNotifSeverityLabel(severity);
  badge.className = "notif-badge notif-badge-" + severity;
  badge.dataset.severity = severity;
  badge.title = count ? jfNotifSeverityText(severity) : "";
  const bell = document.getElementById("notif-bell");
  if (bell) {
    const text = count
      ? "Notifications (" + count + " unread, " + jfNotifSeverityText(severity) + ")"
      : "Notifications";
    bell.setAttribute("aria-label", text);
    bell.title = text;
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
    const severity = jfNotifSeverity(event);
    const label = jfNotifSeverityLabel(severity);
    const item = el("div", {
      class: "notif-item notif-item-" + severity + " notif-item-clickable",
      tabindex: "0",
      role: "button",
      "data-kind": kind,
      "data-severity": severity,
      title: "Severity: " + label,
      "aria-label": "View details: " + String(event.title || "Notification") + " (" + label + ")",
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
  const severity = jfNotifSeverity(event);
  const label = jfNotifSeverityLabel(severity);
  dialog.dataset.kind = kind;
  dialog.dataset.severity = severity;
  dialog.title = "Notification details: " + String(event.title || "Notification") +
    " (" + label + ")";

  const title = document.getElementById("notif-detail-title");
  if (title) {
    title.textContent = String(event.title || "Notification");
    title.title = "Severity: " + label;
  }

  const dot = document.getElementById("notif-detail-dot");
  if (dot) {
    dot.className = "notif-detail-dot notif-detail-dot-" + severity;
    dot.title = "Severity: " + label;
  }

  const meta = document.getElementById("notif-detail-meta");
  if (meta) {
    meta.innerHTML = "";
    meta.appendChild(el("span", {
      class: "jf-notif-flag notif-kind-" + severity,
      text: label,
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
      jfNotifState.unread.clear();
      jfNotifRemember(JF_NOTIF_LAST_SEEN_KEY, jfNotifState.lastSeen);
      jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
    } else {
      if (jfNotifState.lastRead === null) {
        jfNotifState.lastRead = jfNotifState.lastSeen || 0;
        jfNotifRemember(JF_NOTIF_LAST_READ_KEY, jfNotifState.lastRead);
      }
      // Rebuild the unread set from history: events the user has already been
      // shown (or had waiting before this page loaded) but has not opened the
      // bell for yet. Events newer than lastSeen join when the poller sees them.
      const seen = jfNotifState.lastSeen === null ? Infinity : jfNotifState.lastSeen;
      jfNotifState.unread.clear();
      jfNotifState.history.forEach((event) => {
        const eventId = Number(event.id);
        if (Number.isFinite(eventId) &&
            eventId > (jfNotifState.lastRead || 0) && eventId <= seen) {
          jfNotifState.unread.set(eventId, event);
        }
      });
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
      if (eventId > (jfNotifState.lastRead || 0)) {
        jfNotifState.unread.set(eventId, event);
      }
      jfNotifyEvent(event);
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
    jfNotifState.unread.clear();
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

