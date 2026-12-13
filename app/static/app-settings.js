"use strict";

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
    const radarrInput = el("input", {
      type: "text",
      placeholder: "/movies",
      value: (m && m.radarr) || "",
      title: "Optional: the same folder as Radarr sees it (inside its container)",
    });
    const sonarrInput = el("input", {
      type: "text",
      placeholder: "/tv",
      value: (m && m.sonarr) || "",
      title: "Optional: the same folder as Sonarr sees it (inside its container)",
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
    div.appendChild(el("span", { class: "path-arrow", text: "→" }));
    div.appendChild(radarrInput);
    div.appendChild(el("span", { class: "path-arrow", text: "→" }));
    div.appendChild(sonarrInput);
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
        radarr: inputs[3].value.trim(),
        sonarr: inputs[4].value.trim(),
      });
    });
    return out;
  }

  addBtn.addEventListener("click", () => {
    maps.push({ from: "", to: "", local: "", radarr: "", sonarr: "" });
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
        maps = readRows().filter((m) => m.from || m.to || m.local || m.radarr || m.sonarr);
        const index = new Map(maps.map((m, i) => [m.from, i]));
        let added = 0;
        let filled = 0;
        locations.forEach((loc) => {
          if (index.has(loc)) {
            const row = maps[index.get(loc)];
            if (!row.to) { row.to = loc; filled += 1; }
          } else {
            maps.push({ from: loc, to: loc, local: "", radarr: "", sonarr: "" });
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
      const radarr = inputs[3].value.trim();
      const sonarr = inputs[4].value.trim();
      if (from && to) collected.push({ from: from, to: to, local: local, radarr: radarr, sonarr: sonarr });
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

