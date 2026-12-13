"use strict";

// Formats tab.
//
// Lists the Movie Match rows with the compact format blob Jellyfin supplied
// (container, video codec/profile/size/depth/HDR type, audio codecs). Two
// verdicts are computed against the selected *device profile*:
//
//   V  Direct · Transcode · Transcode 4K · No video · No stream info · Unknown
//   A  Direct · → AAC · Some tracks · No audio · No stream info · Unknown
//
// "Will it play?" (audio) and "what will it cost?" (video) stay separate: an
// Opus track can abort playback while AV1 merely forces a software transcode.
//
// Jellyfin reports an empty stream list for files it has not probed. That is
// "No stream info", not "No video": the file may be perfectly playable, so the
// tab offers a Probe action that reads the file with ffprobe instead.
//
// The Corrupt filter is about files that cannot be read properly. It reads
// only the Search media scan, which actually opens each file: a probe error, a
// zero-byte file, a header with no runtime, or a Matroska seek index that
// strict players (Jellyfin Android TV, many smart TVs) cannot find. Jellyfin's
// own missing or empty stream list is an information gap (an unprobed extra
// plays fine), so it stays in the Playback column and the Probe action instead.
//
// Suggested searches are chips with live counts, so finding "the other Box
// Rooms" is one click rather than a filter-building exercise.

const FO = {
  rows: [], jellyfin: "", radarr: "", sonarr: "",
  arr: { radarr: false, sonarr: false }, fileMgmt: false,
  fetched: false, page: 1, sort: { col: "playback", dir: -1 },
  loadedAt: 0, loading: false,
  filters: {
    lib: [], type: [], container: [], vcodec: [], depth: [], hdr: [],
    acodec: [], channels: [], playback: [], corrupt: [], file: "", jf: "", suggest: "",
  },
  ms: {},
  profiles: {}, builtin: [], saved: [], device: "", profile: {},
  combos: [],
};

const FO_LS_KEY = "jftools.formats.filters";
const FO_SORT_KEY = "jftools.formats.sort";
const FO_DEVICE_KEY = "jftools.formats.device";
const FO_PAGE_SIZE = 50;

// Codecs that no modern device decodes; grouped so they can be found with one
// chip instead of a seven-value multiselect.
const FO_LEGACY = new Set([
  "mpeg4", "mpeg2video", "msmpeg4v3", "msmpeg4v1", "mpeg1video", "wmv3", "vc1", "rv40",
]);

const FO_PLAYBACK_OPTIONS = [
  { section: "Video" },
  { value: "Video direct", label: "Video direct" },
  { value: "Video transcode", label: "Video transcode" },
  { value: "Video transcode 4K", label: "Video transcode 4K" },
  { value: "No video", label: "No video stream" },
  { value: "No stream info", label: "No stream info" },
  { section: "Audio" },
  { value: "Audio direct", label: "Audio direct" },
  { value: "Audio → AAC", label: "Audio → AAC" },
  { value: "Some audio tracks", label: "Some audio tracks" },
  { value: "No audio", label: "No audio stream" },
  { section: "Overall" },
  { value: "Remux only", label: "Remux only" },
  { value: "Won't direct-play", label: "Won't direct-play" },
  { value: "Unknown", label: "Unknown format" },
];

// Files that cannot be read at all, as opposed to files a device merely cannot
// decode. Only the Search media scan counts, because it actually opens the
// file. Jellyfin's own missing/empty stream list is an information gap — often
// just an unprobed extra that plays fine — so the Playback column calls it
// "No stream info" and Probe fills it in; it is not corruption.
const FO_CORRUPT_OPTIONS = [
  { section: "Overall" },
  { value: "Any corruption", label: "Any corruption" },
  { section: "File" },
  { value: "Unreadable", label: "Unreadable" },
  { value: "Missing file", label: "Missing file" },
  { value: "Empty file", label: "Empty file" },
  { section: "Seek index" },
  { value: "Unseekable index", label: "Unseekable index" },
  { value: "No seek index", label: "No seek index" },
  { section: "Unconfirmed" },
  { value: "No duration", label: "No duration" },
  { value: "Not checked", label: "Not checked yet" },
];

const FO_CORRUPT_ANY = new Set([
  "Unreadable", "Missing file", "Empty file", "Unseekable index", "No seek index",
]);

// Filter-only leads: the scan opened the file, so it is probably playable, but
// the header has no runtime or the scan never looked at it. Worth finding,
// not worth a red badge.
const FO_CORRUPT_QUIET = new Set(["No duration"]);

const FO_CORRUPT_TITLE = {
  "Unreadable": "The media scan could not read this file.",
  "Missing file": "The file is not reachable on this machine.",
  "Empty file": "The file is 0 bytes.",
  "No duration": "The file opens but reports no runtime.",
  "Unseekable index": "The first Matroska SeekHead points only at a second " +
    "SeekHead, so players such as Jellyfin Android TV find no Cues and cannot " +
    "seek. Remux the file (ffmpeg -c copy) to rewrite the header.",
  "No seek index": "The first Matroska SeekHead does not name the Cues " +
    "(seek index), so some players cannot seek. Remux the file (ffmpeg -c copy) " +
    "to rewrite the header.",
};

// ---- format helpers --------------------------------------------------------

function foFmt(r) { return r.fmt || null; }
function foVideoStream(r) { const f = foFmt(r); return (f && f.v) || null; }
function foAudioStreams(r) { const f = foFmt(r); return (f && f.a) || []; }
// Jellyfin knows the file exists but has no stream list for it: the verdict is
// unknown, not "No video". A separate Probe action reads it with ffprobe.
function foNoInfo(r) {
  const f = foFmt(r);
  return !!f && !f.v && !(f.a || []).length;
}
function foNeedsProbe(r) {
  const f = foFmt(r);
  return !f || foNoInfo(r);
}

// The compact media-scan summary formats.py attaches to each row, or null when
// the Search media scan has not touched the path:
// {e: probe error, s: scanned, d: duration seconds, z: size bytes}.
function foScan(r) { return r.scan || null; }

function foNotChecked(r) {
  const scan = foScan(r);
  return !scan || (!scan.s && !scan.e);
}

// Everything that points at a broken file. Only the media scan counts: it is
// the one source that actually opened the file. The labels double as the
// Corrupt filter values.
function foCorruptReasons(r) {
  const out = [];
  const scan = foScan(r);
  if (!scan) return out;
  // ``unreachable``/``not a file`` mean the path is gone, not that the bytes
  // are bad.
  const err = scan.e || "";
  if (err) {
    out.push(err === "unreachable" || err === "not a file" ? "Missing file" : "Unreadable");
  }
  if (scan.z !== null && scan.z !== undefined && Number(scan.z) === 0) {
    out.push("Empty file");
  }
  if (scan.s && !err && !(Number(scan.d) > 0) && !out.includes("Empty file")) {
    out.push("No duration");
  }
  if (scan.i === "nested") out.push("Unseekable index");
  else if (scan.i === "missing") out.push("No seek index");
  return out;
}

function foAnyCorrupt(r) {
  return foCorruptReasons(r).some((reason) => FO_CORRUPT_ANY.has(reason));
}

function foCorruptTitle(reason, r) {
  let title = FO_CORRUPT_TITLE[reason] || reason;
  const scan = foScan(r);
  if (reason === "Unreadable" && scan && scan.e) title += " " + scan.e;
  return title;
}

function foCodec(r) { const v = foVideoStream(r); return (v && v.c) || ""; }
function foHeight(r) { const v = foVideoStream(r); return (v && v.h) || 0; }
function foDepth(r) { const v = foVideoStream(r); return (v && v.d) || 0; }
function foRange(r) { const v = foVideoStream(r); return (v && v.r) || ""; }
function foAudioCodecs(r) {
  return [...new Set(foAudioStreams(r).map((t) => (t.c || "").toLowerCase()).filter(Boolean))];
}

function foChannels(n) {
  n = Number(n) || 0;
  if (n === 1) return "1.0";
  if (n === 2) return "2.0";
  if (n === 6) return "5.1";
  if (n === 8) return "7.1";
  return n ? n + "ch" : "";
}

function foVideoText(v) {
  if (!v) return "";
  const bits = [];
  if (v.c) bits.push(v.c);
  if (v.w && v.h) bits.push(v.w + "×" + v.h);
  if (v.d) bits.push(v.d + "-bit");
  if (v.r) bits.push(v.r);
  return bits.join(" · ");
}

function foAudioText(r) {
  const tracks = foAudioStreams(r);
  if (!tracks.length) return "";
  return tracks.map((t) => {
    const ch = foChannels(t.ch);
    return [t.c || "?", ch].filter(Boolean).join(" ");
  }).join(", ");
}

// ---- verdicts --------------------------------------------------------------

// A missing video stream is worse than an unsupported one: there is nothing to
// transcode. Rank orders the table (higher = worse) and drives the sort.
function foVideo(r) {
  const f = foFmt(r);
  if (!f) {
    return { key: "unknown", rank: 4, label: "Unknown",
      title: "No format data for this row — click Fetch." };
  }
  const v = f.v;
  if (!v) {
    if (foNoInfo(r)) {
      return { key: "noinfo", rank: 5, label: "No stream info",
        title: "Jellyfin has no stream list for this file — click Probe missing to read it." };
    }
    return { key: "none", rank: 3, label: "No video",
      title: "Jellyfin reports no video stream for this file." };
  }
  const allowed = (FO.profile && FO.profile.video) || {};
  const max = allowed[v.c];
  const detail = foVideoText(v) || "video";
  const tooDeep = max !== undefined && v.d && v.d > max;
  const bad = max === undefined || tooDeep;
  if (!bad) {
    return { key: "direct", rank: 0, label: "Direct",
      title: detail + " — this profile decodes it directly." };
  }
  const why = max === undefined
    ? v.c + " is not decoded by this profile"
    : v.d + "-bit exceeds the profile's " + max + "-bit limit";
  if ((v.h || 0) > 1080) {
    return { key: "transcode4k", rank: 2, label: "Transcode 4K",
      title: detail + " — " + why + "; a 4K transcode is expensive and may stutter." };
  }
  return { key: "transcode", rank: 1, label: "Transcode",
    title: detail + " — " + why + "; software transcode." };
}

function foAudio(r) {
  const f = foFmt(r);
  if (!f) {
    return { key: "unknown", rank: 4, label: "Unknown",
      title: "No format data for this row — click Fetch." };
  }
  const tracks = f.a || [];
  if (!tracks.length) {
    if (foNoInfo(r)) {
      return { key: "noinfo", rank: 5, label: "No stream info",
        title: "Jellyfin has no stream list for this file — click Probe missing to read it." };
    }
    return { key: "none", rank: 3, label: "No audio",
      title: "Jellyfin reports no audio stream for this file." };
  }
  const allowed = (FO.profile && FO.profile.audio) || [];
  const ok = tracks.filter((t) => allowed.includes((t.c || "").toLowerCase()));
  const detail = foAudioText(r) || "audio";
  if (ok.length === tracks.length) {
    return { key: "direct", rank: 0, label: "Direct",
      title: detail + " — every track is supported." };
  }
  if (ok.length === 0) {
    return { key: "aac", rank: 2, label: "→ AAC",
      title: detail + " — no track is supported; convert the audio to AAC." };
  }
  return { key: "some", rank: 1, label: "Some tracks",
    title: detail + " — " + ok.length + " of " + tracks.length +
      " tracks are supported; the rest need AAC." };
}

function foRemux(r) {
  const f = foFmt(r);
  if (!f || !f.c) return false;
  const containers = (FO.profile && FO.profile.containers) || [];
  return !containers.includes(f.c);
}

function foFullyDirect(r) {
  if (!foFmt(r)) return false;
  return foVideo(r).key === "direct" && foAudio(r).key === "direct" && !foRemux(r);
}

function foPlaybackRank(r) {
  if (!foFmt(r)) return 99;
  return foVideo(r).rank * 10 + foAudio(r).rank + (foRemux(r) ? 1 : 0);
}

function foPlaybackMatch(r, value) {
  const v = foVideo(r);
  const a = foAudio(r);
  switch (value) {
    case "Video direct": return v.key === "direct";
    case "Video transcode": return v.key === "transcode";
    case "Video transcode 4K": return v.key === "transcode4k";
    case "No video": return v.key === "none";
    case "No stream info": return v.key === "noinfo";
    case "Audio direct": return a.key === "direct";
    case "Audio → AAC": return a.key === "aac";
    case "Some audio tracks": return a.key === "some";
    case "No audio": return a.key === "none";
    case "Remux only": return foRemux(r);
    case "Won't direct-play": return !!foFmt(r) && !foNoInfo(r) && !foFullyDirect(r);
    case "Unknown": return !foFmt(r);
    default: return false;
  }
}

// ---- suggestions -----------------------------------------------------------

const FO_SUGGEST = {
  av1: (r) => foCodec(r) === "av1",
  av1_4k: (r) => foCodec(r) === "av1" && foHeight(r) > 1080,
  h264_10: (r) => foCodec(r) === "h264" && foDepth(r) > 8,
  dovi: (r) => foRange(r).startsWith("DOVI"),
  legacy: (r) => FO_LEGACY.has(foCodec(r)),
  opus: (r) => foAudioCodecs(r).includes("opus"),
  dts_truehd: (r) => foAudioCodecs(r).some((c) => c === "dts" || c === "truehd"),
  av1_opus: (r) => foCodec(r) === "av1" && foAudioCodecs(r).includes("opus"),
  wont: (r) => !!foFmt(r) && !foNoInfo(r) && !foFullyDirect(r),
  direct: (r) => foFullyDirect(r),
  novideo: (r) => !!foFmt(r) && !foVideoStream(r) && foAudioStreams(r).length > 0,
  noinfo: (r) => foNoInfo(r),
  needsprobe: (r) => foNeedsProbe(r),
  corrupt: (r) => foAnyCorrupt(r),
};

function foComboKey(r) {
  const f = foFmt(r);
  if (!f) return "";
  return [f.c || "?", (f.v && f.v.c) || "(none)", foAudioCodecs(r).join(",") || "(none)"].join("|");
}

function foSuggestMatch(r) {
  const s = FO.filters.suggest;
  if (!s) return true;
  if (s.startsWith("combo:")) return foComboKey(r) === s.slice(6);
  const fn = FO_SUGGEST[s];
  return fn ? fn(r) : true;
}

// ---- filtering -------------------------------------------------------------

function foSafeRe(text) {
  if (!text || !text.trim()) return null;
  try { return new RegExp(text, "i"); } catch (e) { return null; }
}

function foVisible() {
  const f = FO.filters;
  const fileRe = foSafeRe(f.file);
  const jfRe = foSafeRe(f.jf);
  return FO.rows.filter((r) => {
    if (f.lib.length && !f.lib.includes(r.library)) return false;
    if (f.type.length && !f.type.includes(r.type)) return false;
    const fmt = foFmt(r);
    if (f.container.length && (!fmt || !f.container.includes(fmt.c))) return false;
    if (f.vcodec.length) {
      const v = foVideoStream(r);
      if (!v || !f.vcodec.includes(v.c || "")) return false;
    }
    if (f.depth.length) {
      const d = foDepth(r);
      const label = d ? d + "-bit" : "Unknown";
      if (!f.depth.includes(label)) return false;
    }
    if (f.hdr.length) {
      const label = foRange(r) || "Unknown";
      if (!f.hdr.includes(label)) return false;
    }
    if (f.acodec.length) {
      const codecs = foAudioCodecs(r);
      if (!codecs.some((c) => f.acodec.includes(c))) return false;
    }
    if (f.channels.length) {
      const labels = foAudioStreams(r).map((t) => foChannels(t.ch)).filter(Boolean);
      if (!labels.some((c) => f.channels.includes(c))) return false;
    }
    if (f.playback.length && !f.playback.some((v) => foPlaybackMatch(r, v))) return false;
    if (f.corrupt.length) {
      const reasons = foCorruptReasons(r);
      const ok = f.corrupt.some((value) => {
        if (value === "Any corruption") return reasons.some((x) => FO_CORRUPT_ANY.has(x));
        if (value === "Not checked") return foNotChecked(r);
        return reasons.includes(value);
      });
      if (!ok) return false;
    }
    if (!foSuggestMatch(r)) return false;
    if (fileRe && !fileRe.test(r.file)) return false;
    if (jfRe && !jfRe.test(r.display || r.name)) return false;
    return true;
  });
}

// ---- persistence -----------------------------------------------------------

function foSaveFilters() {
  try { localStorage.setItem(FO_LS_KEY, JSON.stringify(FO.filters)); } catch (e) {}
}

function foLoadFilters() {
  try {
    const s = localStorage.getItem(FO_LS_KEY);
    if (!s) return;
    const f = JSON.parse(s);
    if (!f || typeof f !== "object") return;
    ["lib", "type", "container", "vcodec", "depth", "hdr", "acodec", "channels", "playback", "corrupt"]
      .forEach((k) => { if (Array.isArray(f[k])) FO.filters[k] = f[k]; });
    if (typeof f.file === "string") FO.filters.file = f.file;
    if (typeof f.jf === "string") FO.filters.jf = f.jf;
    if (typeof f.suggest === "string") FO.filters.suggest = f.suggest;
  } catch (e) {}
}

function foSaveSort() {
  try { localStorage.setItem(FO_SORT_KEY, JSON.stringify(FO.sort)); } catch (e) {}
}

function foLoadSort() {
  try {
    const s = localStorage.getItem(FO_SORT_KEY);
    if (!s) return;
    const o = JSON.parse(s);
    if (o && typeof o === "object" && SORTABLE[o.col]) {
      FO.sort = { col: o.col, dir: o.dir === -1 ? -1 : 1 };
    }
  } catch (e) {}
}

// ---- sorting ---------------------------------------------------------------

const SORTABLE = {
  type: (r) => r.type || "",
  path: (r) => r.path || "",
  file: (r) => r.file || "",
  display: (r) => r.display || r.name || "",
  container: (r) => { const f = foFmt(r); return (f && f.c) || ""; },
  video: (r) => foVideoText(foVideoStream(r)),
  audio: (r) => foAudioText(r),
  playback: (r) => foPlaybackRank(r),
};

function foCompareRows(a, b, col, dir) {
  const get = SORTABLE[col];
  if (!get) return 0;
  const va = get(a);
  const vb = get(b);
  const aEmpty = va === null || va === undefined || va === "";
  const bEmpty = vb === null || vb === undefined || vb === "";
  if (aEmpty && bEmpty) return 0;
  if (aEmpty) return 1;  // empties always sort last
  if (bEmpty) return -1;
  if (typeof va === "number" && typeof vb === "number") return (va - vb) * dir;
  return String(va).localeCompare(String(vb), undefined, { sensitivity: "base" }) * dir;
}

function foApplySort(list) {
  if (!FO.sort.col) return list;
  return list.slice().sort((a, b) => foCompareRows(a, b, FO.sort.col, FO.sort.dir));
}

function foUpdateSortIndicators() {
  document.querySelectorAll("#fo-table th[data-sort]").forEach((th) => {
    const arrow = th.querySelector(".sort-arrow");
    if (arrow) {
      arrow.textContent = th.dataset.sort === FO.sort.col ? (FO.sort.dir === 1 ? "▲" : "▼") : "";
    }
  });
}

function foSetSort(col) {
  if (FO.sort.col === col) FO.sort.dir = -FO.sort.dir;
  else FO.sort = { col: col, dir: 1 };
  FO.page = 1;
  foSaveSort();
  renderFoTable();
}

function foBindSortHeaders() {
  document.querySelectorAll("#fo-table th[data-sort]").forEach((th) => {
    th.addEventListener("click", () => foSetSort(th.dataset.sort));
  });
}

