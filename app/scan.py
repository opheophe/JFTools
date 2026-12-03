"""Media scanning: reconcile the store, check sidecars and run ffprobe.

``run_scan`` is the scheduled/manual job; ``rescan_one`` is the per-item action.
Both write through :mod:`app.scan_store`.
"""
from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import notifications
from .scan_store import (
    _LEGACY_SUBS_FILE,
    _SCANS_FILE,
    _fetch,
    _load_state,
    _save_state,
    _state,
    prune_to_paths,
    scans_map,
    set_ok,
    subtitles_ok,
)
from .config import config
from .logs import log
from .mkv_index import check_seek_index, is_matroska
from .media_probe import (
    _audio_line,
    _display_lines,
    _external_signature,
    _external_subtitles,
    _external_subtitles_in,
    _list_dir,
    _probe_streams,
    _probe_subtitles,
    _refresh_audio_track,
    _refresh_subtitle_track,
    resolve_ffprobe,
)
from .paths import resolve_path
from .subtitle_lang import _classify_tracks

# ---- scanning ---------------------------------------------------------------


def _stat_path(local: str):
    try:
        return os.stat(local)
    except OSError:
        return None


def _stub(path: str) -> dict:
    """A minimal store entry for a library item that has not been probed yet."""
    return {
        "path": path,
        "file": Path(path).name,
        "scanned": False,
        "audio": [],
    }


def _reconcile(files: dict, ok: list[str], current_paths: set[str]) -> tuple[dict, list[str]]:
    """Sync the store with the library list: add unscanned stubs for new items,
    drop entries (and ok marks) whose path is no longer listed."""
    for p in current_paths:
        if p not in files:
            files[p] = _stub(p)
    files = {k: v for k, v in files.items() if k in current_paths}
    ok = [k for k in ok if k in current_paths]
    return files, ok


def _changed_entries(rows: list[dict], files: dict) -> list[str]:
    """Paths whose external subtitle files differ from what the store recorded.

    One directory listing per folder, no ffprobe. Only already-scanned entries
    are checked: unscanned ones are queued for probing anyway. Folders are
    grouped and listed once because a season folder holds many episodes — 26k
    items live in far fewer folders, and every listing is a round trip when the
    library is on a share.
    """
    by_folder: dict[str, list[tuple[str, str, list]]] = {}
    for r in rows:
        key = r.get("path")
        entry = files.get(key) or {}
        if not entry.get("scanned") or entry.get("folder"):
            continue
        local = resolve_path(key, config.settings.path_maps)
        folder = os.path.dirname(local)
        if not folder or not os.path.basename(local):
            continue
        by_folder.setdefault(folder, []).append((local, key, entry.get("external") or []))

    changed: list[str] = []
    for folder, items in by_folder.items():
        children = _list_dir(Path(folder))
        if children is None:
            # Unreachable right now. Keep what the last scan recorded: clearing
            # it here would throw away good data because of one SMB hiccup.
            continue
        for local, key, stored in items:
            fresh = _external_subtitles_in(children, Path(local).stem)
            if _external_signature(fresh) != _external_signature(stored):
                changed.append(key)
    return changed


def _build_worklist(
    rows: list[dict], files: dict
) -> list[tuple[str, str, object]]:
    """Return the (key, local, st) triples to probe — every entry not yet
    scanned.

    Runs in a worker thread: os.stat over SMB/NFS can be slow, and doing it on
    the event loop would freeze the app during a large scan.
    """
    to_scan = []
    for r in rows:
        key = r["path"]
        if files.get(key, {}).get("scanned"):
            continue
        local = resolve_path(key, config.settings.path_maps)
        st = _stat_path(local)
        to_scan.append((key, local, st))
    return to_scan


def _probe_one(ffprobe: str, key: str, local: str, st) -> tuple[str, dict]:
    entry = {
        "path": key,
        "file": Path(key).name,
        "resolved": local,
        "size": st.st_size if st else None,
        "mtime": st.st_mtime if st else None,
        "scanned": False,
        "scanned_at": time.time(),
        "duration": 0.0,
        "internal": [],
        "external": [],
        "subs": [],
        "flags": None,
        "audio": [],
        "error": None,
    }
    if st is None:
        entry["error"] = "unreachable"
        return key, entry
    if stat.S_ISDIR(st.st_mode):
        # Jellyfin lists a series as an item whose Path is the show's folder.
        # There is no file to probe — its episodes are rows of their own — so
        # record it as done instead of failing it: a failure would keep it in
        # every worklist and in the "Not scanned" filter forever.
        entry["folder"] = True
        entry["scanned"] = True
        return key, entry
    if not stat.S_ISREG(st.st_mode):
        entry["error"] = "not a file"
        return key, entry
    internal, audio, duration, err = _probe_streams(ffprobe, local)
    if err:
        entry["error"] = err
        return key, entry
    external = _external_subtitles(local)
    entry["duration"] = duration
    entry["internal"] = [
        {
            "index": t.get("index"),
            "lang": t["lang"],
            "name": t["name"],
            "code": t.get("code") or "",
            "title": t.get("title") or "",
            "forced": t["forced"],
            "default": bool(t.get("default")),
            "codec": t["codec"],
        }
        for t in internal
    ]
    entry["external"] = external
    entry["subs"] = _display_lines(internal, external)
    entry["flags"] = _classify_tracks(internal, external)
    # The full disposition map is only needed while rewriting a file. Keeping
    # it out of scans.json keeps the store small and stable.
    entry["audio"] = [
        {k: v for k, v in t.items() if k != "disposition"} for t in audio
    ]
    entry["scanned"] = True
    # Some players cannot find a Matroska index that is only named by a second
    # SeekHead. The check reads a few KB, so it rides along with the probe.
    seek = check_seek_index(local)
    if seek is not None:
        entry["seek"] = seek
    return key, entry


def _check_missing_indexes(files: dict) -> tuple[int, int]:
    """Backfill the seek-index check for already-scanned Matroska files.

    Older scan entries predate the check, and a normal scan only probes files it
    has not scanned. Reading the first SeekHead is cheap compared with ffprobe,
    so a normal scan can fill this in without a full re-probe. Entries the check
    cannot judge (an unreachable share, an unusual file) are left for later.
    """
    maps = config.settings.path_maps
    checked = flagged = 0
    for key, entry in files.items():
        if not isinstance(entry, dict) or not entry.get("scanned") or entry.get("folder"):
            continue
        if "seek" in entry or not is_matroska(key):
            continue
        local = resolve_path(key, maps)
        if not local:
            continue
        result = check_seek_index(local)
        if result is not None:
            entry["seek"] = result
            if result:
                flagged += 1
        checked += 1
    return checked, flagged


async def run_scan(mode: str) -> None:
    """Probe the Movie Match items for subtitle and audio tracks.

    ``mode`` is ``"scan"`` (reconcile, re-check external subtitles, then probe
    every unscanned file) or ``"full"`` (mark every file unscanned first, then
    the same scan). One ffprobe fills both the subtitle and the audio half of
    an entry.
    """
    if _fetch["status"] == "running":
        return
    label = "Media scan" + (" (full)" if mode == "full" else "")
    started = time.time()
    _fetch.update({"status": "running", "phase": None, "scanned": 0, "total": 0, "error": None})
    log("Search", "INFO", f"{label} started")
    try:
        ffprobe = resolve_ffprobe()
        if not ffprobe:
            _fetch["status"] = "error"
            _fetch["error"] = (
                "ffprobe not found. Install ffmpeg (Docker) or drop ffprobe.exe "
                "into a Tools/ folder next to the app, or set JFTOOLS_FFPROBE."
            )
            log("Search", "ERROR", _fetch["error"])
            notifications.publish(
                "error",
                f"{label} failed",
                _fetch["error"],
                source="Search",
                tab="Search",
                started=started,
                url="/logs",
                link_label="View logs",
            )
            return

        from .jellyfin_id import _state as id_state

        rows = [r for r in (id_state.get("rows") or []) if r.get("path")]
        if not rows:
            _fetch["status"] = "error"
            _fetch["error"] = "No media items to scan — fetch Movie Match first."
            log("Search", "ERROR", _fetch["error"])
            notifications.publish(
                "error",
                f"{label} failed",
                _fetch["error"],
                source="Search",
                tab="Search",
                started=started,
                url="/jellyfin-id",
                link_label="Open Movie Match",
            )
            return

        current_paths = {r["path"] for r in rows}
        files, ok = _reconcile(dict(_state["files"]), list(_state["ok"]), current_paths)
        if mode == "full":
            for entry in files.values():
                entry["scanned"] = False
        _state["files"] = files
        _state["ok"] = ok

        # A sidecar subtitle can appear (or change, or go away) next to a video
        # that has not changed, so the unscanned-only worklist would never see
        # it. Re-check the sidecar files of the scanned entries first — one
        # directory listing per folder, no ffprobe — and flag whatever differs
        # so it is probed by this same pass.
        changed = 0
        if mode != "full":
            _fetch["phase"] = "checking"
            try:
                flagged = await asyncio.to_thread(_changed_entries, rows, files)
            except Exception as exc:  # noqa: BLE001
                flagged = []
                log("Search", "WARN", f"{label}: subtitle check failed: {exc}")
            finally:
                _fetch["phase"] = None
            for key in flagged:
                entry = files.get(key)
                if not entry:
                    continue
                # Same invalidation as _mark_unscanned, without a store write
                # per item: one save at the end of the run covers them all.
                entry["scanned"] = False
                entry["external"] = []
                entry["subs"] = []
                entry["flags"] = None
                entry["error"] = None
                changed += 1
            if changed:
                flagged_set = set(flagged)
                _state["ok"] = [k for k in _state["ok"] if k not in flagged_set]
                log(
                    "Search",
                    "INFO",
                    f"{label}: {changed} item(s) have new or changed subtitles",
                )

        # Resolve + stat each path off the event loop — os.stat over SMB/NFS can
        # be slow, and doing it inline would freeze the app during a big scan.
        to_scan = await asyncio.to_thread(_build_worklist, rows, files)

        _fetch["total"] = len(to_scan)
        folders = 0
        failed = 0
        if to_scan:
            loop = asyncio.get_running_loop()
            done = 0
            pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="subscan")
            try:
                futures = [
                    loop.run_in_executor(pool, _probe_one, ffprobe, key, local, st)
                    for key, local, st in to_scan
                ]
                for fut in asyncio.as_completed(futures):
                    key, entry = await fut
                    _state["files"][key] = entry
                    done += 1
                    _fetch["scanned"] = done
                    if entry.get("folder"):
                        folders += 1
                    elif entry.get("error"):
                        failed += 1
                        log("Search", "WARN", f"{entry['file']}: {entry['error']}")
                    else:
                        summary = ", ".join(entry.get("subs") or []) or "no subs"
                        audio = ", ".join(t.get("name", "") for t in (entry.get("audio") or []))
                        log(
                            "Search",
                            "INFO",
                            f"{entry['file']}: {summary}; {audio or 'no audio'}",
                        )
            finally:
                # On abort (or completion) stop queueing probes and drop pending
                # work without waiting for it; in-flight ffprobe calls finish on
                # their own within their timeout.
                pool.shutdown(wait=False, cancel_futures=True)

        # Older entries have no seek-index verdict; fill them in without
        # re-probing the whole library. A one-time cost, skipped afterwards.
        _fetch["phase"] = "indexes"
        try:
            checked, flagged = await asyncio.to_thread(_check_missing_indexes, files)
        except Exception as exc:  # noqa: BLE001
            checked = flagged = 0
            log("Search", "WARN", f"{label}: seek-index check failed: {exc}")
        finally:
            _fetch["phase"] = None
        if checked:
            log(
                "Search", "INFO",
                f"{label}: checked {checked} seek index(es), {flagged} unseekable",
            )

        if mode == "full":
            _state["full_scan_at"] = time.time()
        else:
            _state["change_scan_at"] = time.time()
        _save_state()
        _fetch["status"] = "done"
        summary = (
            f"{len(to_scan)} probed, {len(rows) - len(to_scan)} skipped"
            + (f", {changed} subtitle change(s)" if changed else "")
            + (f", {folders} series folder(s)" if folders else "")
            + (f", {flagged} unseekable index(es)" if flagged else "")
            + (f", {failed} could not be probed (see warnings)" if failed else "")
        )
        log("Search", "INFO", f"{label} complete: {summary}")
        notifications.publish(
            "warning" if failed else "success",
            f"{label} complete" + (" with warnings" if failed else ""),
            summary,
            source="Search",
            tab="Search",
            started=started,
            duration=time.time() - started,
            url="/search",
            link_label="Open Search",
        )
    except asyncio.CancelledError:
        _fetch["status"] = "cancelled"
        _fetch["error"] = None
        log("Search", "WARN", f"{label} aborted")
        notifications.publish(
            "warning",
            f"{label} aborted",
            "The scan was stopped before it finished.",
            source="Search",
            tab="Search",
            started=started,
            duration=time.time() - started,
            url="/search",
            link_label="Open Search",
        )
        raise
    except Exception as exc:  # noqa: BLE001
        _fetch["status"] = "error"
        _fetch["error"] = f"Unexpected error: {exc}"
        log("Search", "ERROR", f"{label} failed: {exc}")
        notifications.publish(
            "error",
            f"{label} failed",
            _fetch["error"],
            source="Search",
            tab="Search",
            started=started,
            duration=time.time() - started,
            url="/logs",
            link_label="View logs",
        )


async def rescan_one(path: str) -> dict:
    """Force a re-probe of one library item and update the store.

    Used by the "Subtitles & audio" row action: it ignores the ``scanned`` flag
    and probes the file now, marking it scanned only on a definitive result.
    """
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        return {
            "path": path,
            "file": Path(path).name,
            "scanned": False,
            "error": (
                "ffprobe not found. Install ffmpeg (Docker) or drop ffprobe.exe "
                "into a Tools/ folder next to the app, or set JFTOOLS_FFPROBE."
            ),
        }
    local = resolve_path(path, config.settings.path_maps)
    st = await asyncio.to_thread(_stat_path, local)
    key, entry = await asyncio.to_thread(_probe_one, ffprobe, path, local, st)
    _state["files"][key] = entry
    _save_state()
    if entry.get("folder"):
        log("Search", "INFO", f"Rescanned {entry['file']}: series folder, nothing to probe")
    elif entry.get("error"):
        log("Search", "WARN", f"Rescanned {entry['file']}: {entry['error']}")
    else:
        summary = ", ".join(entry.get("subs") or []) or "no subs"
        log("Search", "INFO", f"Rescanned {entry['file']}: {summary}")
    return entry
