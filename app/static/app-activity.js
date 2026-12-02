"use strict";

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

