"""OpenSubtitles search and download routes.

The dialog's three search buttons and the download action live here. File
management and the same-origin CSRF header are still required before a
download writes into a media folder.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Header
from fastapi.responses import JSONResponse

from . import notifications
from .config import config
from .logs import log
from .paths import resolve_path
from .scan import _stub
from .scan_store import _save_state, _state
from .subtitles import _library_row, _media_search_url, _write_gate
from .web import require_login

router = APIRouter()

def _season_episode(path: str) -> tuple[int | None, int | None]:
    """Season/episode numbers parsed from a file path (``SxxExx``/``1x02``)."""
    m = re.search(r"[sS](\d{1,2})[eE](\d{1,2})", path or "")
    if not m:
        m = re.search(r"(?:^|[^0-9])(\d{1,2})[xX](\d{2})(?:[^0-9]|$)", path or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return None, None


def _download_languages(requested: str) -> list[str]:
    from .opensubtitles import normalize_languages

    langs = normalize_languages(requested) or normalize_languages(
        config.settings.opensubtitles_languages
    )
    return langs or ["en"]

def _mark_unscanned(path: str) -> None:
    """Flag a library item for a fresh scan after its subtitles change.

    The Search tab then shows "Not scanned", the flag filters stop matching
    stale data, and the next scan (the Media scan button, closing the dialog,
    or the scheduled job) re-probes it. The embedded tracks are kept so the
    dialog can still list them without a fresh probe. The manual "Subtitle Ok"
    mark is dropped too — the state changed.
    """
    entry = _state["files"].get(path) or _stub(path)
    entry["scanned"] = False
    entry["external"] = []
    entry["subs"] = []
    entry["flags"] = None
    entry["error"] = None
    _state["files"][path] = entry
    _state["ok"] = [k for k in _state["ok"] if k != path]
    _save_state()

def _jellyfin_query(row: dict) -> str:
    """The OpenSubtitles query for a Movie Match row.

    Episodes are searched by their series, everything else by the item's title.
    """
    if (row.get("type") or "") in ("Episode", "Series"):
        return (row.get("series") or "").strip()
    return (row.get("name") or row.get("display") or "").strip()


def _filename_query(path: str) -> str:
    """The release name of a file, without its extension.

    Dots and underscores separate words in release names, so they read as spaces
    here; the release tags are left on, that is what makes this search different
    from the name search.
    """
    stem = Path(path).stem
    return " ".join(stem.replace("_", " ").replace(".", " ").split())

@router.post("/api/subtitles/search")
async def subtitles_search(
    user: str = Depends(require_login),
    path: str = Form(""),
    language: str = Form(""),
    method: str = Form(""),
):
    """Search OpenSubtitles for a library file.

    ``method`` picks the search and is what the dialog's three search buttons
    send: "hash" (the moviehash only), "filename" (the release name on disk) or
    "jellyfin" (the Jellyfin item name and year). Empty means the default search:
    the moviehash first, the Jellyfin name when that finds nothing.
    """
    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    method = method.strip().lower()
    if method not in ("", "hash", "filename", "jellyfin"):
        return JSONResponse(
            {"ok": False, "error": f"Unknown search method '{method}'."},
            status_code=400,
        )
    if not config.settings.opensubtitles_api_key:
        return JSONResponse(
            {
                "ok": False,
                "configured": False,
                "error": (
                    "OpenSubtitles is not configured. Add an API key on the "
                    "Settings page (opensubtitles.com → Consumers)."
                ),
            },
            status_code=400,
        )

    from .opensubtitles import OpenSubtitlesError, get_opensubtitles, opensubtitles_hash

    client = get_opensubtitles()
    langs = _download_languages(language)
    base = {
        "ok": True,
        "file": Path(path).name,
        "languages": langs,
        "file_mgmt": config.settings.file_mgmt,
        "remaining": client.remaining(),
    }

    row_type = row.get("type") or ""
    is_episode = row_type in ("Episode", "Series")
    season, episode = _season_episode(path)
    # Movies and episodes are two different searches for OpenSubtitles.
    kind = (
        {"type": "episode", "season_number": season, "episode_number": episode}
        if is_episode
        else {"type": "movie"}
    )
    local = resolve_path(path, config.settings.path_maps)
    reachable = bool(local) and os.path.isfile(local)
    # The method the run settles on: the one asked for, "name" for the default's
    # fallback. "query" is the text a name search was given, for the dialog.
    used = method or "hash"
    query_used = ""
    result = None

    async def run(label: str, where: str, **params) -> None:
        """Search OpenSubtitles, log it and remember what the search was."""
        nonlocal result, query_used
        result = await client.search(languages=langs, **params)
        query_used = params.get("query") or ""
        log(
            "Search",
            "INFO",
            f"Subtitle {label} search {Path(path).name}: "
            f"{where} -> {result['total_count']} result(s)",
        )

    if method == "hash" and not reachable:
        return JSONResponse(
            {
                **base,
                "ok": False,
                "error": (
                    "The video file is not reachable, so it cannot be hashed. "
                    "Set the Media paths on the Settings page first."
                ),
            },
            status_code=400,
        )

    try:
        if method == "filename":
            query = _filename_query(path)
            await run("filename", f'"{query}"', query=query, **kind)
        elif method == "jellyfin":
            query = _jellyfin_query(row) or Path(path).name
            # An episode's own year is not the series year OpenSubtitles wants.
            year = None if is_episode else row.get("year")
            where = f'"{query}"' + (f" ({year})" if year else "")
            await run("jellyfin", where, query=query, year=year, **kind)
        elif method == "hash":
            # Hash only: an exact match for this release, and nothing else.
            moviehash, size = await asyncio.to_thread(opensubtitles_hash, local)
            await run("hash", f"{moviehash} ({size} B)", moviehash=moviehash)
        else:
            # Default: hash first, name when that finds nothing.
            if reachable:
                moviehash, size = await asyncio.to_thread(opensubtitles_hash, local)
                await run("hash", f"{moviehash} ({size} B)", moviehash=moviehash)
            else:
                base["note"] = "File unreachable — searched by name only."
            if result is None or result["total_count"] == 0:
                used = "name"
                query = _jellyfin_query(row) or Path(path).name
                await run("name", f'"{query}"', query=query, **kind)
    except OpenSubtitlesError as exc:
        log("Search", "WARN", f"Subtitle search failed {Path(path).name}: {exc}")
        notifications.publish(
            "error",
            "Subtitle search failed",
            f"{Path(path).name} — {exc}",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({**base, "ok": False, "error": str(exc)}, status_code=502)

    total = result["total_count"] if result else 0
    if total:
        notifications.publish(
            "success",
            "Subtitle search complete",
            f"{Path(path).name} — {total} result(s) via the {used} search.",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
    else:
        notifications.publish(
            "warning",
            "No subtitles found",
            f"{Path(path).name} — the {used} search returned no results.",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )

    return JSONResponse(
        {
            **base,
            "remaining": client.remaining(),
            "method": used,
            "query": query_used,
            "total": total,
            "candidates": (result or {}).get("data") or [],
        }
    )


@router.post("/api/subtitles/download")
async def subtitles_download(
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    file_id: str = Form(""),
    sub_format: str = Form("srt"),
    language: str = Form(""),
    overwrite: str = Form(""),
):
    """Download one subtitle file and save it next to the video.

    Writing into the media folders requires the File management setting and the
    same-origin CSRF header as the other file mutations.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    try:
        file_id_int = int(file_id)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Invalid subtitle id."}, status_code=400)

    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    "The video file is not reachable. Set the Media paths on "
                    "the Settings page first."
                ),
            },
            status_code=400,
        )

    from .opensubtitles import (
        OpenSubtitlesError,
        get_opensubtitles,
        normalize_languages,
        sub_extension,
    )

    langs = _download_languages(language)
    lang_code = re.sub(r"[^a-z0-9]", "", (langs[0] or "").lower()) or "und"
    ext = sub_extension(sub_format)
    target = os.path.join(os.path.dirname(local), f"{Path(local).stem}.{lang_code}{ext}")
    if os.path.lexists(target) and overwrite.strip().lower() not in ("1", "true", "yes"):
        return JSONResponse(
            {
                "ok": False,
                "exists": True,
                "error": f"{os.path.basename(target)} already exists.",
            },
            status_code=409,
        )

    client = get_opensubtitles()
    try:
        data = await client.download(file_id_int, sub_format)
    except OpenSubtitlesError as exc:
        log("Search", "ERROR", f"Subtitle download failed: {exc}")
        notifications.publish(
            "error",
            "Subtitle download failed",
            f"{Path(path).name} — {exc}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, os.path.basename(target)],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    def _write(content: bytes) -> None:
        tmp = target + ".part"
        with open(tmp, "wb") as fh:
            fh.write(content)
        os.replace(tmp, target)

    try:
        await asyncio.to_thread(_write, data["content"])
    except OSError as exc:
        log("Search", "ERROR", f"Subtitle write failed: {target}: {exc}")
        notifications.publish(
            "error",
            "Subtitle download failed",
            f"{os.path.basename(target)} — Could not save the subtitle: {exc}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, os.path.basename(target)],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse(
            {"ok": False, "error": f"Could not save the subtitle: {exc}"},
            status_code=500,
        )

    remaining = data.get("remaining")
    log(
        "Search",
        "INFO",
        f"Downloaded subtitle: {os.path.basename(target)} "
        f"({remaining if remaining is not None else '?'} downloads remaining)",
    )
    # Mark the item for a fresh scan rather than probing now: closing the dialog
    # (or the Media scan button / scheduled job) does the actual ffprobe pass.
    # Until then the Search tab shows "Not scanned".
    _mark_unscanned(path)

    # Tell Jellyfin a subtitle appeared so it can pick it up right away.
    jellyfin = None
    try:
        from .jellyfin.client import JellyfinError, get_client

        await get_client().scan_paths([path])
    except JellyfinError as exc:
        jellyfin = str(exc)
        log("Search", "WARN", f"Jellyfin rescan after download failed: {exc}")

    detail = f"{Path(path).name} — Saved {os.path.basename(target)}."
    if jellyfin:
        detail += f" Jellyfin warning: {jellyfin}."
    notifications.publish(
        "warning" if jellyfin else "success",
        "Subtitle download complete with warning" if jellyfin else "Subtitle download complete",
        detail,
        source="Search",
        tab="Search",
        detail_match=[Path(path).name, os.path.basename(target)],
        user=user,
        url=_media_search_url(path),
        link_label="Show in Search",
    )

    return JSONResponse(
        {
            "ok": True,
            "message": f"Saved {os.path.basename(target)}.",
            "file": os.path.basename(target),
            "remaining": remaining,
            "unscanned": True,
            "jellyfin": jellyfin,
        }
    )
