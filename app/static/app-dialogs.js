"use strict";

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

