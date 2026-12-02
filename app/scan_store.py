"""Persistent store for the media scan (subtitles and audio tracks).

The scan writes one entry per Jellyfin path to ``data/scans.json``. This module
owns loading, saving and the public read helpers (``scans_map``, ``set_ok``);
the probing itself lives in :mod:`app.scan`.
"""
from __future__ import annotations

import json

from .config import config
from .languages import language_name
from .logs import log
from .media_probe import _display_lines, _refresh_audio_track, _refresh_subtitle_track
from .subtitle_lang import _classify_tracks

_SCANS_FILE = config.data_dir / "scans.json"
# The pre-audio store. Read once on upgrade, then kept on disk as a backup.
_LEGACY_SUBS_FILE = config.data_dir / "subtitles.json"
# Bumped when a scan-store change means cached language labels need a re-probe.
_STORE_VERSION = 4

# ---- persistence ------------------------------------------------------------


def _has_unknown_language(entry: dict) -> bool:
    """True when an entry cached a language the old table could not resolve.

    Version 3 stored only the display label for embedded subtitles. A file
    tagged ``fil`` or ``nob`` was written as ``Unknown`` and cannot be fixed by
    reading the store again. Audio entries did keep their code, so only an
    ``und``/unknown code there is left alone. External labels are re-read from
    filenames on the next normal scan and are not worth an ffprobe by themselves.
    """
    for key in ("internal", "audio"):
        for track in entry.get(key) or []:
            if not isinstance(track, dict):
                continue
            if (track.get("lang") or "").strip() != "Unknown":
                continue
            code = (track.get("code") or "").strip()
            if key == "internal" and not code:
                return True
            if code and language_name(code) != "Unknown":
                return True
    return False


def _load_state() -> dict:
    data = {}
    legacy = False
    try:
        data = json.loads(_SCANS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not data.get("files"):
        # Upgrading from the subtitle-only store. Its entries carry no audio;
        # one full scan fills that in.
        try:
            data = json.loads(_LEGACY_SUBS_FILE.read_text(encoding="utf-8"))
            legacy = isinstance(data, dict) and bool(data.get("files"))
        except (OSError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    files = data.get("files")
    if not isinstance(files, dict):
        files = {}
    stored_version = data.get("version")
    if not isinstance(stored_version, int):
        stored_version = 0
    for entry in files.values():
        if not isinstance(entry, dict):
            continue
        entry.setdefault("audio", [])
        # Dropped when audio joined the one scan engine.
        entry.pop("audio_scanned", None)
        if (
            stored_version < _STORE_VERSION
            and entry.get("scanned")
            and not entry.get("folder")
            and _has_unknown_language(entry)
        ):
            # The next scan re-probes this file and stores the real label.
            entry["scanned"] = False
    ok = data.get("ok")
    if not isinstance(ok, list):
        ok = []
    return {
        "files": files,
        "ok": ok,
        "full_scan_at": data.get("full_scan_at"),
        "change_scan_at": data.get("change_scan_at"),
        "legacy": legacy,
    }


def _save_state() -> None:
    payload = {
        "version": _STORE_VERSION,
        "full_scan_at": _state["full_scan_at"],
        "change_scan_at": _state["change_scan_at"],
        "files": _state["files"],
        "ok": _state["ok"],
    }
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = _SCANS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_SCANS_FILE)
    except OSError:
        return
    if _state.get("legacy"):
        # The merged file now owns the data. Keep the old subtitle-only store:
        # it is a free backup of a scan over 26k files, and deleting it the
        # moment the first save runs is not worth the risk.
        log(
            "Search",
            "INFO",
            "Subtitle store moved to scans.json; subtitles.json is no longer read and may be deleted.",
        )
        _state["legacy"] = False


_state = _load_state()
_fetch = {"status": "idle", "phase": None, "scanned": 0, "total": 0, "error": None}


def scans_map(preferred: list[str] | None = None) -> dict:
    """The scan store, keyed by Jellyfin path (``{path: entry}``).

    Each entry carries the subtitle half (``internal``/``external``/``subs``/
    ``flags``) and the audio half (``audio``), plus one scanned flag per half.

    With ``preferred``, the flags are rebuilt from the stored tracks so a
    change to the Settings preferred languages applies without rescanning.
    The stored entries are not modified.
    """
    files = _state["files"]
    if preferred is None:
        return files
    out: dict = {}
    for path, entry in files.items():
        if not entry.get("scanned"):
            # A re-probe is pending. Do not show the previous scan's subtitle
            # lines or flags as if they were current ("Not scanned" is enough).
            if entry.get("subs") or entry.get("flags"):
                entry = {**entry, "subs": [], "flags": None}
        elif not entry.get("folder"):
            internal = [
                _refresh_subtitle_track(t) for t in (entry.get("internal") or [])
            ]
            audio = [_refresh_audio_track(t) for t in (entry.get("audio") or [])]
            external = entry.get("external") or []
            entry = {
                **entry,
                "internal": internal,
                "audio": audio,
                "flags": _classify_tracks(internal, external, preferred),
                "subs": _display_lines(internal, external),
            }
        out[path] = entry
    return out


def subtitles_ok() -> list[str]:
    """Jellyfin paths the user has manually marked as "Subtitle Ok"."""
    return list(_state["ok"])


def prune_to_paths(paths: set[str]) -> int:
    """Drop scan entries and "Subtitle Ok" marks for paths no longer listed.

    Called after a Movie Match fetch so the store follows the library without
    waiting for a media scan (which prunes the same way via ``_reconcile``).
    Returns the number of scan entries removed.
    """
    files = _state["files"]
    keep = {k: v for k, v in files.items() if k in paths}
    removed = len(files) - len(keep)
    ok = [k for k in _state["ok"] if k in paths]
    if removed or len(ok) != len(_state["ok"]):
        _state["files"] = keep
        _state["ok"] = ok
        _save_state()
    return removed


def set_ok(path: str, marked: bool) -> None:
    if marked:
        if path not in _state["ok"]:
            _state["ok"].append(path)
    else:
        _state["ok"] = [k for k in _state["ok"] if k != path]
    _save_state()
