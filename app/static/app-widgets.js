"use strict";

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

