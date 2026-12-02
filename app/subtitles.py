"""Subtitle routes and shared media helpers.

The scan engine lives in :mod:`app.scan`, the persistent store in
:mod:`app.scan_store`, probing in :mod:`app.media_probe` and language
classification in :mod:`app.subtitle_lang`. The OpenSubtitles search/download
and subtitle-file routes live in :mod:`app.subtitle_files`.

Names are re-exported here so existing imports (``from .subtitles import ...``)
keep working while the internals live in the smaller modules.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse

from . import notifications
from .config import config
from .logs import log
from .media_probe import (
    SUBTITLE_EXTENSIONS,
    TINY_SUBTITLE_MAX_BYTES,
    _display_lines,
    _external_signature,
    _external_subtitles,
    _external_subtitles_in,
    _list_dir,
    _probe_streams,
    _probe_subtitles,
    _refresh_audio_track,
    _refresh_subtitle_track,
    resolve_ffmpeg,
    resolve_ffprobe,
    resolve_ffsubsync,
)
from .paths import resolve_path
from .scan import (
    _build_worklist,
    _changed_entries,
    _probe_one,
    _reconcile,
    _stat_path,
    _stub,
    rescan_one,
    run_scan,
)
from .scan_store import (
    _LEGACY_SUBS_FILE,
    _SCANS_FILE,
    _STORE_VERSION,
    _fetch,
    _load_state,
    _save_state,
    _state,
    prune_to_paths,
    scans_map,
    set_ok,
    subtitles_ok,
)
from .subtitle_lang import (
    _classify_tracks,
    _language_from_text,
    _subtitle_lang_name,
    external_smart_marks,
    normalize_language_codes,
    preferred_language_names,
    smart_subtitle_marks,
)
from .web import require_login

router = APIRouter()

# ---- routes -----------------------------------------------------------------


@router.post("/api/subtitles/scan")
async def subtitles_scan(
    request: Request,
    user: str = Depends(require_login),
    mode: str = Form("scan"),
):
    if mode not in ("full", "scan"):
        return JSONResponse({"ok": False, "error": "Unknown scan mode."}, status_code=400)
    from .scheduler import busy_message, trigger_operation

    op = "subtitle_scan_full" if mode == "full" else "subtitle_scan"
    started, _ = trigger_operation(op)
    return JSONResponse(
        {"ok": True, "started": started, "message": "Scan started." if started else busy_message()}
    )


@router.post("/api/subtitles/rescan")
async def subtitles_rescan(
    request: Request,
    user: str = Depends(require_login),
    path: str = Form(""),
):
    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    from .jellyfin_id import _state as id_state

    if not any(r.get("path") == path for r in (id_state.get("rows") or [])):
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    entry = await rescan_one(path)
    return JSONResponse({"ok": True, "entry": entry})


@router.get("/api/subtitles/status")
async def subtitles_status(request: Request, user: str = Depends(require_login)):
    return JSONResponse({"ok": True, **_fetch})


@router.post("/api/subtitles/ok")
async def subtitles_ok_set(
    request: Request,
    user: str = Depends(require_login),
    path: str = Form(...),
    marked: str = Form("true"),
):
    on = marked in ("true", "1", "yes")
    set_ok(path, on)
    log("Search", "INFO", f"Subtitle Ok {'marked' if on else 'unmarked'}: {path}")
    return JSONResponse({"ok": True})

# ---- OpenSubtitles download -------------------------------------------------


def _library_row(path: str) -> dict | None:
    """The Movie Match row for a Jellyfin path, or None."""
    from .jellyfin_id import _state as id_state

    for r in id_state.get("rows") or []:
        if r.get("path") == path:
            return r
    return None


def _media_search_url(path: str) -> str:
    """A Search link that opens on just this media item.

    Jellyfin's item id is stable and unique, so it is the preferred key; the
    path is the fallback for a row that has no id (for example a legacy store).
    """
    row = _library_row(path)
    item_id = str((row or {}).get("id") or "").strip()
    if item_id:
        return "/search?item=" + quote(item_id, safe="")
    return "/search?path=" + quote(path, safe="")


async def subtitle_tracks_for(path: str) -> tuple[list[dict], list[dict]]:
    """``(embedded, external)`` subtitle tracks for a library video path.

    Embedded tracks come from the scan store when the scan has seen this file,
    otherwise from a one-off ffprobe. External tracks are the subtitle files
    sitting next to the video. Shared by the subtitle dialog and the player.
    """
    entry = _state["files"].get(path) or {}
    stored = entry.get("internal") if entry.get("scanned") else None
    internal = [_refresh_subtitle_track(t) for t in (stored or [])]

    external: list[dict] = []
    local = resolve_path(path, config.settings.path_maps)
    if local and os.path.isfile(local):
        folder = os.path.dirname(local)
        for e in _external_subtitles(local):
            try:
                size = os.path.getsize(os.path.join(folder, e["file"]))
            except OSError:
                size = None
            external.append({**e, "size": size})

        if stored is None:
            ffprobe = resolve_ffprobe()
            if ffprobe:
                tracks, _duration, err = await asyncio.to_thread(
                    _probe_subtitles, ffprobe, local
                )
                if not err:
                    internal = tracks

    return internal, external


async def audio_tracks_for(path: str, force: bool = False) -> tuple[list[dict], str | None]:
    """``(tracks, error)`` for a library video's embedded audio streams.

    A fresh probe is the default: the audio dialog deletes by absolute stream
    index, so the list it shows must match the file on disk right now. It also
    refreshes the store entry, both halves, for free.
    """
    entry = _state["files"].get(path) or {}
    if not force and entry.get("scanned"):
        return [_refresh_audio_track(t) for t in (entry.get("audio") or [])], None
    fresh = await rescan_one(path)
    return list(fresh.get("audio") or []), fresh.get("error")


async def internal_tracks_for(
    path: str, force: bool = False
) -> tuple[list[dict], list[dict], str | None]:
    """``(subtitles, audio, error)`` for a library video's embedded streams.

    The Internal dialog edits by absolute stream index, so it asks for a fresh
    probe by default. That also refreshes the scan store for both halves.
    External subtitle files are deliberately not included; they are managed
    from the Subtitles dialog.
    """
    entry = _state["files"].get(path) or {}
    if not force and entry.get("scanned"):
        return (
            [_refresh_subtitle_track(t) for t in (entry.get("internal") or [])],
            [_refresh_audio_track(t) for t in (entry.get("audio") or [])],
            None,
        )
    fresh = await rescan_one(path)
    return (
        list(fresh.get("internal") or []),
        list(fresh.get("audio") or []),
        fresh.get("error"),
    )

def _write_gate(x_jftools: str):
    """403 unless File management is on and the CSRF header is present."""
    if not config.settings.file_mgmt:
        return JSONResponse(
            {
                "ok": False,
                "file_mgmt": False,
                "error": (
                    "File management is disabled. Enable it on the Settings "
                    "page to change media or subtitle files."
                ),
            },
            status_code=403,
        )
    if x_jftools != "1":
        return JSONResponse({"ok": False, "error": "Missing security header."}, status_code=403)
    return None
