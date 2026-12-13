"use strict";

// ---- row file actions -------------------------------------------------------
//
// A browser cannot launch Explorer on the device viewing the page, and rows
// carry the Jellyfin path rather than the mapped one. "Show path" asks the
// server for the folder after the Media-path translation and copies it straight
// to the clipboard. "Rename file" renames the file on disk, together with any
// external subtitles next to it, then asks Jellyfin to pick up the change.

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

function fileActionToast(kind, title, message, timeout) {
  if (!window.jfNotify) return;
  window.jfNotify({
    kind: kind,
    title: title,
    message: message,
    source: "Files",
    timeout: timeout || 6000,
  });
}

async function copyFolderPath(r) {
  if (!r || !r.path) return;
  let data;
  try {
    data = await getJSON("/api/paths/folder?path=" + encodeURIComponent(r.path) +
      "&is_dir=" + (r.type === "Series" ? "1" : "0"));
  } catch (err) {
    fileActionToast("error", "Could not resolve the path", String(err), 10000);
    return;
  }
  if (!data || !data.ok) {
    fileActionToast(
      "error", "Could not resolve the path",
      (data && data.error) || "The server did not return a path.",
      10000
    );
    return;
  }
  const path = data.local_folder || data.folder || "";
  if (!path) {
    fileActionToast("error", "No path available", "This item has no folder path.");
    return;
  }
  const ok = await copyText(path);
  if (ok) {
    fileActionToast("success", "Path copied", path);
  } else {
    fileActionToast(
      "error", "Could not copy the path",
      path + " — select it manually and press Ctrl+C.",
      10000
    );
  }
}

function renameSuggestion(r) {
  const file = String((r && r.file) || (r && r.path) || "").replace(/^.*[\\/]/, "");
  const dot = file.lastIndexOf(".");
  const ext = dot > 0 ? file.slice(dot) : "";
  const jellyfinName = String((r && (r.display || r.name)) || (dot > 0 ? file.slice(0, dot) : file));
  let name = jellyfinName
    .replace(/[<>:"\/\\|?*\u0000-\u001f]/g, "-")
    .replace(/\s+/g, " ")
    .replace(/[. ]+$/g, "")
    .trim();
  if (!name) name = dot > 0 ? file.slice(0, dot) : file;
  if (ext && name.toLowerCase().slice(-ext.length) !== ext.toLowerCase()) name += ext;
  return { name: name, file: file };
}

function openRenameDialog(r) {
  if (!r || !r.path || r.type === "Series") return;
  const suggestion = renameSuggestion(r);

  const back = el("div", { class: "fb-modal-back" });
  const box = el("div", {
    class: "fb-modal rename-dialog",
    role: "dialog",
    "aria-modal": "true",
    "aria-labelledby": "rename-dialog-title",
    tabindex: "-1",
  });
  const close = () => {
    back.remove();
    document.removeEventListener("keydown", onKey);
  };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);

  box.appendChild(el("h3", { id: "rename-dialog-title", text: "Rename file" }));
  box.appendChild(el("p", {
    class: "muted",
    text: "New name for \"" + suggestion.file + "\" (same folder):",
  }));
  const input = el("input", {
    type: "text",
    class: "fb-modal-input",
    value: suggestion.name,
    spellcheck: "false",
  });
  box.appendChild(input);
  const info = el("div", { class: "rename-info", hidden: "hidden" });
  box.appendChild(info);
  const status = el("div", { class: "rename-status error", hidden: "hidden" });
  box.appendChild(status);

  const row = el("div", { class: "row" });
  const cancel = el("button", { type: "button", text: "Cancel" });
  const ok = el("button", { type: "button", class: "primary", text: "Rename" });
  row.appendChild(cancel);
  row.appendChild(ok);
  box.appendChild(row);

  back.appendChild(box);
  document.body.appendChild(back);
  back.addEventListener("mousedown", (e) => { if (e.target === back) close(); });

  const showError = (message) => {
    status.hidden = false;
    status.textContent = message;
  };
  const setBusy = (busy) => {
    input.disabled = busy;
    cancel.disabled = busy;
    ok.disabled = busy;
    ok.textContent = busy ? "Renaming…" : "Rename";
  };
  const submit = async () => {
    const value = input.value.trim();
    if (!value) {
      showError("Enter a file name.");
      input.focus();
      return;
    }
    status.hidden = true;
    setBusy(true);
    let data;
    try {
      data = await requestJSON("/api/files/rename", {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-JFTools": "1",
        },
        body: "path=" + encodeURIComponent(r.path) +
          "&name=" + encodeURIComponent(value) +
          "&item_id=" + encodeURIComponent(r.id || ""),
      });
    } catch (err) {
      data = { ok: false, error: "Could not reach the server." };
    }
    if (!data || !data.ok) {
      setBusy(false);
      showError((data && data.error) || "Rename failed.");
      return;
    }
    close();
    if (window.jfNotifications) window.jfNotifications.checkNow();
    if (window.subdlRefresh) window.subdlRefresh();
    else window.setTimeout(() => window.location.reload(), 1200);
  };

  cancel.addEventListener("click", close);
  ok.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submit();
    }
  });
  input.focus();
  input.select();

  getJSON("/api/files/rename-info?path=" + encodeURIComponent(r.path))
    .then((data) => {
      if (!box.isConnected || !data || !data.ok) return;
      const subs = data.subtitles || [];
      if (!subs.length) return;
      info.hidden = false;
      const count = subs.length;
      info.appendChild(el("div", {
        text: count + " external subtitle file" + (count === 1 ? "" : "s") +
          " will be renamed with it, keeping " + (count === 1 ? "its" : "their") +
          " language tag" + (count === 1 ? "" : "s") + ":",
      }));
      const list = el("ul", { class: "rename-info-list" });
      subs.forEach((sub) => list.appendChild(el("li", { text: sub.file })));
      info.appendChild(list);
    })
    .catch(() => {});
}

// Delete a single file from a row's File menu: confirm, delete on the server,
// then let the server sync Jellyfin/Radarr/Sonarr.
function openDeleteDialog(r) {
  if (!r || !r.path || r.type === "Series") return;
  const name = String(r.file || r.path).replace(/^.*[\\/]/, "");

  const back = el("div", { class: "fb-modal-back" });
  const box = el("div", {
    class: "fb-modal rename-dialog",
    role: "dialog",
    "aria-modal": "true",
    "aria-labelledby": "delete-dialog-title",
    tabindex: "-1",
  });
  const close = () => {
    back.remove();
    document.removeEventListener("keydown", onKey);
  };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);

  box.appendChild(el("h3", { id: "delete-dialog-title", text: "Delete file" }));
  box.appendChild(el("p", {
    class: "muted",
    text: "This deletes \"" + name + "\" permanently and cannot be undone.",
  }));
  const status = el("div", { class: "rename-status error", hidden: "hidden" });
  box.appendChild(status);

  const row = el("div", { class: "row" });
  const cancel = el("button", { type: "button", text: "Cancel" });
  const ok = el("button", { type: "button", class: "btn-danger", text: "Delete permanently" });
  row.appendChild(cancel);
  row.appendChild(ok);
  box.appendChild(row);

  back.appendChild(box);
  document.body.appendChild(back);
  back.addEventListener("mousedown", (e) => { if (e.target === back) close(); });

  const setBusy = (busy) => {
    cancel.disabled = busy;
    ok.disabled = busy;
    ok.textContent = busy ? "Deleting…" : "Delete permanently";
  };
  const submit = async () => {
    setBusy(true);
    let data;
    try {
      data = await requestJSON("/api/files/delete", {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-JFTools": "1",
        },
        body: "path=" + encodeURIComponent(r.path),
      });
    } catch (err) {
      data = { ok: false, error: "Could not reach the server." };
    }
    if (!data || !data.ok) {
      setBusy(false);
      status.hidden = false;
      status.textContent = (data && data.error) || "Delete failed.";
      return;
    }
    close();
    if (window.jfNotify) {
      window.jfNotify({
        kind: "success", title: "File deleted", message: name,
        source: "Files", timeout: 6000,
      });
    }
    if (window.jfNotifications) window.jfNotifications.checkNow();
    if (window.subdlRefresh) window.subdlRefresh();
    else window.setTimeout(() => window.location.reload(), 1200);
  };

  cancel.addEventListener("click", close);
  ok.addEventListener("click", submit);
  ok.focus();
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

