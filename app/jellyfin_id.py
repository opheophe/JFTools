"""Movie Match ? list Jellyfin media with file paths and score them against
their identified titles.

Everything comes from the Jellyfin API (no drive scanning). A manual "Fetch"
pulls all media items that have a file path; results are cached server-side and
persisted so reopening the app never re-fetches unless asked.

Matching lives in :mod:`app.jellyfin_match` and the API walk in
:mod:`app.jellyfin_fetch`; their names are re-exported here for callers that
still import them from this module.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import notifications
from .config import config
from .jellyfin.client import JellyfinError, get_client
from .jellyfin_fetch import (
    _as_int,
    _compact_format,
    _fetch_favorites,
    _fetch_items,
    _favorited_by,
    _item_display,
    _item_title,
    _lower,
    library_for_path,
)
from .jellyfin_match import (
    _lcs_frac,
    _norm,
    _path_years,
    _roman_to_int,
    _year_tokens,
    clean_release_tags,
    name_match_score,
    year_match_category,
)
from .logs import log
from .paths import resolve_local_path
from .web import require_login, templates

router = APIRouter()

# ---- persistence ------------------------------------------------------------

_ID_FILE = config.data_dir / "jellyfin_id.json"


def _load_state() -> dict:
    try:
        data = json.loads(_ID_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    favorites = data.get("favorites")
    if not isinstance(favorites, dict):
        favorites = {}
    # Series rows are show folders, not media: they have no file to match,
    # probe or subtitle. Older caches still carry them; drop them on load so the
    # tables and the scan worklist never see them again.
    rows = [
        r for r in (data.get("rows") or [])
        if isinstance(r, dict) and (r.get("type") or "") != "Series"
    ]
    return {
        "rows": rows,
        "marks": set(data.get("marks") or []),
        "favorites": favorites,
        "last_sync": data.get("last_sync"),
    }


def _save_state() -> None:
    payload = {
        "rows": _state["rows"],
        "marks": sorted(_state["marks"]),
        "favorites": _state["favorites"],
        "last_sync": _state["last_sync"],
    }
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = _ID_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_ID_FILE)
    except OSError:
        pass


def clear_cache() -> None:
    """Reset the Movie Match cache (rows, marks, favorites and last-sync)."""
    _state["rows"] = []
    _state["marks"] = set()
    _state["favorites"] = {}
    _state["last_sync"] = None
    _save_state()


def rename_cached_path(old_path: str, new_path: str) -> bool:
    """Point a cached row at a file that was renamed on disk.

    A remux can turn ``.mp4`` into ``.mkv``. Jellyfin learns the new path on
    its next scan; updating the cached row now keeps the tables (and the
    Tracks/Sync actions on them) working until that scan finishes.
    """
    changed = False
    for row in _state["rows"]:
        if row.get("path") == old_path:
            row["path"] = new_path
            row["file"] = Path(new_path).name
            changed = True
    if changed:
        _save_state()
    return changed


def remove_cached_path(path: str) -> bool:
    """Drop the cached row for a file that was deleted on disk."""
    before = len(_state["rows"])
    _state["rows"] = [r for r in _state["rows"] if r.get("path") != path]
    changed = len(_state["rows"]) != before
    if changed:
        _save_state()
    return changed


def item_id_for_path(path: str) -> str:
    """The cached Jellyfin item id for a library path, or ``""`` when unknown."""
    for row in _state["rows"]:
        if row.get("path") == path:
            return str(row.get("id") or "")
    return ""


def row_for_path(path: str) -> dict | None:
    """The cached row for a library path, or ``None`` when unknown."""
    if not path:
        return None
    for row in _state["rows"]:
        if row.get("path") == path:
            return row
    return None


def update_cached_item(item_id: str, item: dict, path: str = "") -> dict | None:
    """Merge fresh Jellyfin item fields into its cached Movie Match row.

    Called after a targeted item refresh so metadata and format columns follow
    Jellyfin without requiring a full Fetch. Empty fields from the response
    keep the cached value: a refresh/scan in progress must not blank the row.
    """
    target = next((r for r in _state["rows"] if r.get("id") == item_id), None)
    if target is None and path:
        target = next((r for r in _state["rows"] if r.get("path") == path), None)
    if target is None:
        return None

    row_path = target.get("path") or path or item.get("Path") or ""
    file = Path(row_path).name if row_path else (target.get("file") or "")
    provider = item.get("ProviderIds") or {}
    title = _item_title(item) or target.get("name") or ""
    name = item.get("Name") or target.get("name") or ""
    year = item.get("ProductionYear")
    if year is None:
        year = target.get("year")
    updated = {
        **target,
        "id": item.get("Id") or target.get("id") or item_id,
        "type": item.get("Type") or target.get("type") or "",
        "path": row_path,
        "file": file,
        "name": name,
        "series": item.get("SeriesName") or target.get("series") or "",
        "series_id": item.get("SeriesId") or target.get("series_id") or "",
        "display": _item_display(item) if item.get("Name") else target.get("display") or name,
        "year": year,
        "added": (item.get("DateCreated") or target.get("added") or "")[:10],
        "imdb": provider.get("Imdb") or target.get("imdb") or "",
        "tmdb": provider.get("Tmdb") or target.get("tmdb") or "",
        "match": name_match_score(clean_release_tags(file), title, year),
        "year_match": year_match_category(row_path, year),
    }
    fmt = _compact_format(item)
    old_fmt = target.get("fmt") if isinstance(target.get("fmt"), dict) else None
    if fmt:
        if old_fmt:
            # A refresh still in progress can report a source without streams;
            # keep the cached or ffprobe'd video/audio until Jellyfin fills it.
            fmt = {
                **old_fmt,
                **fmt,
                "c": fmt.get("c") or old_fmt.get("c") or "",
                "v": fmt.get("v") or old_fmt.get("v"),
                "a": fmt.get("a") or old_fmt.get("a") or [],
            }
        updated["fmt"] = fmt
    elif old_fmt:
        updated["fmt"] = old_fmt

    if updated != target:
        target.clear()
        target.update(updated)
        _save_state()
    return target


def _keep_probed_formats(previous: list[dict], fresh: list[dict]) -> None:
    """Carry an ffprobe'd format into a fresh fetch, in place on ``fresh``.

    Jellyfin reports some files (notably unscanned "extras") with a media source
    but no streams, so the Formats tab probes them with ffprobe. A later fetch
    rebuilds every row from Jellyfin and would overwrite that probed format with
    the empty stream list again. Keep the probed format when Jellyfin's is
    missing or streamless, and only when the probed one actually has a video or
    audio stream.
    """
    probed = {
        r.get("id") or r.get("path"): r.get("fmt")
        for r in previous
        if isinstance(r.get("fmt"), dict) and (r["fmt"].get("v") or r["fmt"].get("a"))
    }
    for row in fresh:
        fmt = row.get("fmt")
        if isinstance(fmt, dict) and (fmt.get("v") or fmt.get("a")):
            continue
        old = probed.get(row.get("id") or row.get("path"))
        if old is not None:
            row["fmt"] = old


def migrate_cached_series() -> int:
    """Persist the removal of Series rows left by older versions.

    ``_load_state`` already filters them in memory. This rewrites the cache and
    prunes their scan entries once, on startup, so a server with an existing
    ``data/`` volume migrates without needing a manual Fetch or media scan.
    Returns the number of cached Series rows removed.
    """
    try:
        data = json.loads(_ID_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    rows = data.get("rows") or []
    removed = sum(
        1 for r in rows if isinstance(r, dict) and (r.get("type") or "") == "Series"
    )
    if not removed:
        return 0
    _save_state()
    try:
        from .subtitles import prune_to_paths

        prune_to_paths({r["path"] for r in _state["rows"] if r.get("path")})
    except Exception:  # noqa: BLE001 — never block startup on the scan store
        pass
    return removed


def favorites_for_user(user_id: str) -> list[dict]:
    """Cached favorites for one Jellyfin user (populated by the fetch job)."""
    return _state["favorites"].get(user_id) or []


def favorites_fetched() -> bool:
    """Whether favorites have been produced by a fetch (even if all are empty)."""
    return bool(_state["favorites"])


_state = _load_state()
_fetch = {"status": "idle", "fetched": 0, "total": 0, "error": None}

async def _run_fetch() -> None:
    if _fetch["status"] == "running":
        return
    started = time.time()
    _fetch.update({"status": "running", "fetched": 0, "total": 0, "error": None})
    log("Movie Match", "INFO", "Fetch started")
    try:
        client = get_client()

        def _progress(fetched: int, total: int) -> None:
            _fetch["fetched"] = fetched
            _fetch["total"] = total

        rows = await _fetch_items(client, _progress)

        # The scan store is keyed by Jellyfin paths. Drop entries (and Subtitle
        # Ok marks) for paths this fetch no longer reports — notably the series
        # folder rows older versions stored.
        try:
            from .subtitles import prune_to_paths

            # Never prune from an empty fetch: a Jellyfin hiccup returning no
            # items must not wipe the scan store.
            removed = prune_to_paths({r["path"] for r in rows if r.get("path")}) if rows else 0
            if removed:
                log("Movie Match", "INFO", f"Pruned {removed} orphaned scan entry(ies)")
        except Exception as exc:  # noqa: BLE001 — cleanup must not sink the fetch
            log("Movie Match", "WARN", f"Scan store cleanup failed: {exc}")

        # Favorites: one request per user, fetched alongside the items. A failure
        # here must not sink the whole fetch — keep the previous annotations and
        # cached favorites and carry on with the fresh rows.
        favorites_by_user: dict = {}
        fav_by_id: dict = {}
        fav_ok = False
        try:
            favorites_by_user, fav_by_id = await _fetch_favorites(client)
            fav_ok = True
        except Exception as exc:  # noqa: BLE001
            log("Movie Match", "WARN", f"Favorites fetch failed: {exc}")

        prev_fav = {r.get("id"): (r.get("favorited_by") or []) for r in _state["rows"]}
        for r in rows:
            if fav_ok:
                r["favorited_by"] = _favorited_by(r, fav_by_id)
            else:
                r["favorited_by"] = prev_fav.get(r.get("id"), [])

        _keep_probed_formats(_state["rows"], rows)

        rows.sort(key=lambda r: r["file"].lower())
        _state["rows"] = rows
        if fav_ok:
            _state["favorites"] = favorites_by_user
        _state["last_sync"] = time.time()
        _save_state()
        _fetch["status"] = "done"
        log("Movie Match", "INFO", f"Fetch complete: {len(rows)} item(s)")
        message = f"Fetched {len(rows)} media item(s)."
        if not fav_ok:
            message += " Favorites could not be refreshed; previous favorites were kept."
        notifications.publish(
            "success" if fav_ok else "warning",
            "Movie Match fetch complete" if fav_ok else "Movie Match fetch complete with warning",
            message,
            source="Movie Match",
            tab="Movie Match",
            started=started,
            duration=time.time() - started,
            url="/jellyfin-id",
            link_label="Open Movie Match",
        )
    except asyncio.CancelledError:
        # Leave a truthful status: "running" here would block every later fetch
        # (the self-guard above) and make the Movie Match page poll forever.
        _fetch["status"] = "cancelled"
        _fetch["error"] = None
        log("Movie Match", "WARN", "Fetch aborted")
        notifications.publish(
            "warning",
            "Movie Match fetch aborted",
            "The fetch was stopped before it finished.",
            source="Movie Match",
            tab="Movie Match",
            started=started,
            duration=time.time() - started,
            url="/jellyfin-id",
            link_label="Open Movie Match",
        )
        raise
    except JellyfinError as exc:
        _fetch["status"] = "error"
        _fetch["error"] = str(exc)
        log("Movie Match", "ERROR", f"Fetch failed: {exc}")
        notifications.publish(
            "error",
            "Movie Match fetch failed",
            str(exc),
            source="Movie Match",
            tab="Movie Match",
            started=started,
            duration=time.time() - started,
            url="/logs",
            link_label="View logs",
        )
    except Exception as exc:  # noqa: BLE001
        _fetch["status"] = "error"
        _fetch["error"] = f"Unexpected error: {exc}"
        log("Movie Match", "ERROR", f"Fetch failed: {exc}")
        notifications.publish(
            "error",
            "Movie Match fetch failed",
            _fetch["error"],
            source="Movie Match",
            tab="Movie Match",
            started=started,
            duration=time.time() - started,
            url="/logs",
            link_label="View logs",
        )


# ---- routes -----------------------------------------------------------------


@router.get("/jellyfin-id", response_class=HTMLResponse)
async def jellyfin_id_page(request: Request, user: str = Depends(require_login)):
    return templates.TemplateResponse(request, "jellyfin_id.html", {"request": request})


@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, user: str = Depends(require_login)):
    return templates.TemplateResponse(request, "search.html", {"request": request})


@router.get("/api/jellyfin-id/items")
async def jellyfin_id_items(request: Request, user: str = Depends(require_login)):
    from .arr import base_url as arr_base_url
    from .subtitles import preferred_language_names, scans_map, subtitles_ok

    preferred = preferred_language_names()
    # Resolve each row's Subber path at read time, so a change on Settings →
    # Media paths applies without refetching from Jellyfin.
    maps = config.settings.path_maps
    rows = [
        {
            # ``fmt`` is only for the Formats tab; keep Search/Movie Match's
            # payload exactly as small as it was before the extra fetch field.
            **{k: v for k, v in r.items() if k != "fmt"},
            "local_path": resolve_local_path(r.get("path") or "", maps),
        }
        for r in _state["rows"]
    ]
    return JSONResponse(
        {
            "ok": True,
            "fetched": bool(_state["rows"]),
            "rows": rows,
            "marks": sorted(_state["marks"]),
            "last_sync": _state["last_sync"],
            "jellyfin_url": config.settings.jellyfin_url,
            "radarr_url": arr_base_url("radarr"),
            "sonarr_url": arr_base_url("sonarr"),
            "radarr_ready": bool(config.settings.radarr_url and config.settings.radarr_api_key),
            "sonarr_ready": bool(config.settings.sonarr_url and config.settings.sonarr_api_key),
            "file_mgmt": config.settings.file_mgmt,
            # Fresh flags from the stored tracks, matching the current
            # Settings preferred languages without waiting for a rescan.
            "scans": scans_map(preferred),
            "preferred_languages": preferred,
            "subtitles_ok": subtitles_ok(),
        }
    )


@router.get("/api/jellyfin-id/languages")
async def jellyfin_id_languages(request: Request, user: str = Depends(require_login)):
    """Radarr/Sonarr original languages for the cached Search rows, by path."""
    from .arr import original_languages

    return JSONResponse({"ok": True, "languages": await original_languages(_state["rows"])})


@router.post("/api/jellyfin-id/refresh")
async def jellyfin_id_refresh(request: Request, user: str = Depends(require_login)):
    # Routed through the scheduler job so a manual fetch is tracked in the
    # scheduler's running set — otherwise the job could start a second fetch on
    # top of this one when its schedule fires.
    from .scheduler import busy_message, trigger_operation

    started, _ = trigger_operation("jellyfin_id_fetch")
    return JSONResponse(
        {"ok": True, "started": started, "message": "Fetch started." if started else busy_message()}
    )


@router.get("/api/jellyfin-id/status")
async def jellyfin_id_status(request: Request, user: str = Depends(require_login)):
    return JSONResponse({"ok": True, **_fetch})


@router.post("/api/jellyfin-id/mark")
async def jellyfin_id_mark(
    request: Request,
    user: str = Depends(require_login),
    item_id: str = Form(...),
    marked: str = Form("true"),
):
    if marked in ("true", "1", "yes"):
        _state["marks"].add(item_id)
        log("Movie Match", "INFO", f"Marked {item_id}")
    else:
        _state["marks"].discard(item_id)
        log("Movie Match", "INFO", f"Unmarked {item_id}")
    _save_state()
    return JSONResponse({"ok": True})
