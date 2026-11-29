"use strict";

function aboutFormatTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function aboutFormatDate(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value).slice(0, 10);
  return date.toLocaleDateString(undefined, { dateStyle: "medium" });
}

function aboutChangeNode(change, repo) {
  const subject = typeof change === "string" ? change : change && change.subject;
  const sha = typeof change === "string" ? "" : (change && change.sha) || "";
  if (!subject) return null;
  if (!sha) return el("li", { text: subject });
  return el("li", {}, [
    el("a", {
      class: "btn-link",
      href: repo + "/commit/" + sha,
      target: "_blank",
      rel: "noopener",
      text: subject,
    }),
  ]);
}

function aboutRenderChangelog(data, entries) {
  const box = document.getElementById("about-changelog");
  if (!box) return;
  box.innerHTML = "";

  if (!entries || !entries.length) {
    box.appendChild(el("p", {
      class: "muted",
      text: "No release history is available in this build.",
    }));
    return;
  }

  const repo = data.github_url || "https://github.com/opheophe/JFTools";
  const installed = entries.some((entry) => entry.version === data.version)
    ? data.version
    : entries[0].version;

  entries.forEach((entry) => {
    const item = el("details", { class: "about-release" });
    item.open = entry.version === installed;

    const summary = el("summary");
    summary.appendChild(el("span", {
      class: "about-release-tag",
      text: "v" + entry.version,
    }));
    if (entry.date) {
      summary.appendChild(el("span", {
        class: "muted",
        text: " · " + aboutFormatDate(entry.date),
      }));
    }
    if (entry.version === data.version) {
      summary.appendChild(el("span", {
        class: "ok about-release-current",
        text: " · installed",
      }));
    }
    item.appendChild(summary);

    const changes = (entry.changes || [])
      .map((change) => aboutChangeNode(change, repo))
      .filter(Boolean);
    if (changes.length) {
      item.appendChild(el("ul", { class: "about-release-changes" }, changes));
    } else {
      item.appendChild(el("p", {
        class: "muted",
        text: "No changes recorded for this release.",
      }));
    }

    item.appendChild(el("p", { class: "about-release-link" }, [
      el("a", {
        class: "btn-link",
        href: repo + "/releases/tag/v" + entry.version,
        target: "_blank",
        rel: "noopener",
        text: "Release notes",
      }),
    ]));
    box.appendChild(item);
  });
}

async function aboutLoad() {
  try {
    const d = await getJSON("/api/about/refresh");
    let installed = d.version
      ? (/^\d/.test(d.version) ? "v" + d.version : d.version)
      : "—";
    if (d.built) installed += " · built " + aboutFormatTime(d.built);
    document.getElementById("about-version").textContent = installed;

    const latest = document.getElementById("about-latest");
    latest.innerHTML = "";
    if (d.latest) {
      latest.appendChild(el("a", {
        class: "btn-link",
        href: d.latest_url,
        target: "_blank",
        rel: "noopener",
        text: "v" + d.latest,
      }));
      if (d.published) latest.appendChild(el("span", { class: "muted", text: " · released " + d.published }));
    } else {
      latest.textContent = "Unknown";
    }

    const status = document.getElementById("about-status");
    if (d.update_available) {
      status.textContent = "Update available";
      status.className = "warn";
    } else if (d.latest) {
      status.textContent = "Up to date";
      status.className = "ok";
    } else {
      status.textContent = "Could not reach GitHub";
      status.className = "muted";
    }

    aboutRenderChangelog(d, d.changelog || []);
  } catch (err) {
    const status = document.getElementById("about-status");
    status.textContent = "Could not load version info";
    status.className = "error";
    const box = document.getElementById("about-changelog");
    if (box) {
      box.innerHTML = "";
      box.appendChild(el("p", {
        class: "error",
        text: "Could not load the changelog.",
      }));
    }
  }
}

document.addEventListener("DOMContentLoaded", aboutLoad);
