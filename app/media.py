"""Shared media helpers and routes for Jellyfin items.

Hover-popup metadata, image proxying and single-file rescan are used by every
table (Users, Libraries, Movie Match), so they live here rather than under the
Users routes.
"""
from __future__ import annotations

import asyncio
import os
import re
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, Response

from .config import config
from .jellyfin.client import JellyfinClient, JellyfinError, get_client
from .jellyfin_fetch import _compact_format
from .logs import log
from .web import require_login

router = APIRouter()

_USER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_IMAGE_KINDS = ("Primary", "Backdrop", "Thumb", "Logo")

_USER_ITEM_FIELDS = ",".join(
    [
        "Name",
        "Type",
        "SeriesName",
        "SeriesPrimaryImageTag",
        "ParentIndexNumber",
        "IndexNumber",
        "ProductionYear",
        "PremiereDate",
        "Overview",
        "Genres",
        "CommunityRating",
        "CriticRating",
        "OfficialRating",
        "RunTimeTicks",
        "Studios",
        "People",
        "ImageTags",
        "BackdropImageTags",
        "ThumbImageTags",
        "ParentBackdropItemId",
        "ParentBackdropImageTags",
        "ParentThumbItemId",
        "ParentThumbImageTags",
        "Path",
        "ProviderIds",
    ]
)

_any_user_id: str | None = None


async def _any_user(client: JellyfinClient) -> str:
    """A cached user id, needed because Jellyfin's /Items endpoint requires one
    when authenticating with an API key. Prefer an administrator: item lookups
    are filtered by the user's library access, so a limited user 404s."""
    global _any_user_id
    if not _any_user_id:
        users = await client.get_users()
        admin = next(
            (u.get("Id") for u in users if u.get("Id") and (u.get("Policy") or {}).get("IsAdministrator")),
            "",
        )
        _any_user_id = admin or next((u.get("Id") for u in users if u.get("Id")), "")
    return _any_user_id or ""


def _item_label(it: dict, episode: bool = False) -> str:
    name = it.get("Name") or "?"
    if it.get("Type") == "Episode" and it.get("SeriesName"):
        label = f"{it['SeriesName']} — {name}"
        if episode:
            season = it.get("ParentIndexNumber")
            number = it.get("IndexNumber")
            if season is not None and number is not None:
                try:
                    code = f"S{int(season):02d}E{int(number):02d}"
                except (TypeError, ValueError):
                    code = ""
                if code:
                    label = f"{it['SeriesName']} — {code} — {name}"
        return label
    return name


def _image_ref(np: dict) -> dict | None:
    """Pick the best primary image for a now-playing item.

    Episodes have no poster of their own, so use the series poster; otherwise
    use the item's own primary image.
    """
    if np.get("Type") == "Episode" and np.get("SeriesId") and np.get("SeriesPrimaryImageTag"):
        return {"item_id": np["SeriesId"], "tag": np["SeriesPrimaryImageTag"]}
    tags = np.get("ImageTags") or {}
    if np.get("Id") and tags.get("Primary"):
        return {"item_id": np["Id"], "tag": tags["Primary"]}
    if np.get("SeriesId") and np.get("SeriesPrimaryImageTag"):
        return {"item_id": np["SeriesId"], "tag": np.get("SeriesPrimaryImageTag")}
    return None


def _img(item_id: str | None, tags) -> dict | None:
    """Build an image ref from an item id plus Jellyfin's image-tag list."""
    if item_id and tags:
        return {"item_id": item_id, "tag": tags[0]}
    return None


def _image_refs(it: dict) -> dict:
    """All useful image refs for an item: primary, wide backdrop, episode still."""
    return {
        "primary": _image_ref(it),
        "backdrop": _img(it.get("Id"), it.get("BackdropImageTags"))
        or _img(it.get("ParentBackdropItemId"), it.get("ParentBackdropImageTags")),
        "thumb": _img(it.get("Id"), it.get("ThumbImageTags"))
        or _img(it.get("ParentThumbItemId"), it.get("ParentThumbImageTags")),
    }


def _item_details(it: dict) -> dict:
    """Shape a Jellyfin BaseItemDto into the fields the hover popup shows."""
    people = it.get("People") or []
    return {
        "name": it.get("Name") or "?",
        "type": it.get("Type") or "",
        "series": it.get("SeriesName"),
        "season": it.get("ParentIndexNumber"),
        "episode": it.get("IndexNumber"),
        "year": it.get("ProductionYear"),
        "premiere": it.get("PremiereDate"),
        "overview": (it.get("Overview") or "").strip(),
        "genres": [g for g in (it.get("Genres") or []) if g][:6],
        "community_rating": it.get("CommunityRating"),
        "critic_rating": it.get("CriticRating"),
        "official_rating": it.get("OfficialRating"),
        "runtime_s": int((it.get("RunTimeTicks") or 0) // 10_000_000),
        "studios": [s.get("Name") for s in (it.get("Studios") or []) if s.get("Name")][:3],
        "directors": [p.get("Name") for p in people if p.get("Type") == "Director" and p.get("Name")][:4],
        "cast": [p.get("Name") for p in people if p.get("Type") == "Actor" and p.get("Name")][:6],
        "images": _image_refs(it),
        "path": it.get("Path") or "",
        "imdb": (it.get("ProviderIds") or {}).get("Imdb") or "",
    }


async def sync_path(
    path: str, item_id: str = "", old_path: str = "", languages=None
) -> str | None:
    """Tell Jellyfin a library file changed and re-probe its item.

    The path update makes Jellyfin notice added or removed sidecar subtitles;
    the item refresh re-reads the media streams without waiting for a library
    scan. ``old_path`` reports a file that was renamed: Jellyfin is told the old
    path disappeared as well as the new path appearing, otherwise it keeps both
    items. ``languages`` is the edited file's audio language codes, forwarded to
    Radarr/Sonarr so their file languages match the tracks. Radarr/Sonarr are
    rescanned too when configured and the path maps into one of them. Returns an
    error summary, or ``None`` when all succeeded.
    """
    from .jellyfin.client import JellyfinError, get_client
    from .jellyfin_id import item_id_for_path

    client = get_client()
    errors: list[str] = []
    try:
        deleted = [old_path] if old_path and old_path != path else None
        await client.scan_paths([path], deleted=deleted)
    except JellyfinError as exc:
        errors.append(str(exc))

    if not item_id:
        item_id = item_id_for_path(path)
    refresh = getattr(client, "refresh_item", None)
    if item_id and refresh is not None:
        try:
            await refresh(item_id)
        except JellyfinError as exc:
            errors.append(str(exc))

    try:
        from .arr import sync_file

        arr_error = await sync_file(path, old_path, languages=languages)
        if arr_error:
            errors.append(arr_error)
    except Exception as exc:  # noqa: BLE001 — arr sync must never break Jellyfin sync
        log("Arr", "WARN", f"Arr sync failed ({path}): {exc}")

    return " ".join(errors) or None


async def sync_deleted(path: str) -> str | None:
    """Tell Jellyfin a file disappeared, and rescan Radarr/Sonarr.

    A deleted file has no item to refresh (it would 404), so only the path is
    reported to Jellyfin as removed. The arr apps notice the missing file from
    their own rescan. Best-effort: returns a combined error summary or ``None``.
    """
    from .jellyfin.client import JellyfinError, get_client

    errors: list[str] = []
    try:
        await get_client().scan_paths([], deleted=[path])
    except JellyfinError as exc:
        errors.append(str(exc))

    try:
        from .arr import sync_file

        arr_error = await sync_file(path)
        if arr_error:
            errors.append(arr_error)
    except Exception as exc:  # noqa: BLE001
        log("Arr", "WARN", f"Arr sync after delete failed ({path}): {exc}")

    return " ".join(errors) or None


# ---- missing-file detection -------------------------------------------------


def _path_presence(path: str) -> str:
    """Whether a Jellyfin path's local file exists: present, missing or unknown.

    ``missing`` is only reported when the file's folder is reachable and the
    file is absent from it. An unreachable share (or unmapped path) is
    ``unknown`` so a temporary network problem never drops a cached row.
    """
    if not path:
        return "unknown"
    from .paths import resolve_path

    local = resolve_path(path, config.settings.path_maps)
    try:
        os.stat(local)
    except FileNotFoundError:
        pass
    except OSError:
        return "unknown"
    else:
        return "present"
    folder = os.path.dirname(local)
    target = os.path.basename(local)
    if not folder or not target:
        return "unknown"
    try:
        with os.scandir(folder) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return "unknown"
    if os.name == "nt":
        found = any(name.casefold() == target.casefold() for name in names)
    else:
        found = target in names
    return "present" if found else "missing"


async def _path_is_missing(path: str) -> bool:
    return await asyncio.to_thread(_path_presence, path) == "missing"


def _prune_scan_store() -> None:
    """Drop scan entries / Subtitle Ok marks for paths no longer cached."""
    try:
        from .jellyfin_id import _state as id_state
        from .subtitles import prune_to_paths

        prune_to_paths(
            {r["path"] for r in id_state.get("rows") or [] if r.get("path")}
        )
    except Exception as exc:  # noqa: BLE001 — cleanup must not sink the sync
        log("Movie Match", "WARN", f"Scan store cleanup failed: {exc}")


_REFRESH_ITEM_FIELDS = "Path,ProductionYear,ProviderIds,SeriesName,SeriesId,DateCreated,MediaSources"
# Jellyfin queues an item refresh and returns 204 immediately; a FullRefresh
# can take tens of seconds to re-probe a file and restore metadata. Poll the
# item until it carries complete data (or until the bounded wait ends), so a
# Sync updates the cached row with what Jellyfin actually settled on.
_REFRESH_POLL_INTERVAL = 0.75
_REFRESH_POLL_TIMEOUT = 60.0


def _refresh_incomplete(item: dict, row: dict | None) -> bool:
    """Whether a just-requested Jellyfin refresh still looks mid-flight.

    Only wait when the response is missing data we know the item should have:
    empty metadata for a cached title, or no probed media streams. A healthy,
    fully populated item returns at once.
    """
    if not item or not item.get("Name"):
        return True
    old = row or {}
    provider = item.get("ProviderIds") or {}
    if old.get("imdb") and not provider.get("Imdb"):
        return True
    if old.get("tmdb") and not provider.get("Tmdb"):
        return True
    if old.get("series") and not item.get("SeriesName"):
        return True
    if old.get("year") and item.get("ProductionYear") is None:
        return True
    old_fmt = old.get("fmt") if isinstance(old.get("fmt"), dict) else {}
    if item.get("Type") in ("Movie", "Episode", "Video", "MusicVideo") and (
        old_fmt.get("v") or old_fmt.get("a")
    ):
        fmt = _compact_format(item) or {}
        if not (fmt.get("v") or fmt.get("a")):
            return True
    return False


async def _refresh_cached_row(
    client: JellyfinClient,
    item_id: str,
    path: str,
    *,
    timeout: float | None = None,
    interval: float | None = None,
) -> dict | None:
    """Fetch the just-refreshed Jellyfin item and merge it into the cache.

    ``/Items/{id}/Refresh`` queues work and returns immediately. Poll while the
    returned item is still missing metadata or probed streams, then store the
    settled fields in the cached row. Always best-effort: a refresh that
    already succeeded must not fail because the cache read did.
    """
    from .jellyfin_id import row_for_path, update_cached_item

    timeout = _REFRESH_POLL_TIMEOUT if timeout is None else timeout
    interval = _REFRESH_POLL_INTERVAL if interval is None else interval
    try:
        uid = await _any_user(client)
        if not uid:
            return row_for_path(path)
        deadline = time.monotonic() + timeout
        while True:
            row = row_for_path(path)
            item = await client.get_item_any(item_id, _REFRESH_ITEM_FIELDS, uid)
            incomplete = _refresh_incomplete(item, row)
            if not incomplete or time.monotonic() >= deadline:
                if incomplete:
                    log(
                        "Movie Match",
                        "WARN",
                        f"Jellyfin refresh still running after {timeout:g}s ({path or item_id})",
                    )
                updated = update_cached_item(item_id, item, path)
                return updated if updated is not None else row_for_path(path)
            await asyncio.sleep(interval)
    except Exception as exc:  # noqa: BLE001 — refresh already succeeded
        log("Movie Match", "WARN", f"Cached row update failed ({path or item_id}): {exc}")
        return row_for_path(path)


async def _drop_missing_path(path: str) -> tuple[bool, str | None]:
    """Drop a cached row for a file that is gone, then notify Jellyfin/Arrs.

    Only the caller that actually removed the cached row notifies the apps, so
    the Sync action's parallel targets (library + Jellyfin) do not duplicate
    the deletion update or arr rescans. Returns ``(removed, sync_error)``.
    """
    from .jellyfin_id import remove_cached_path

    removed = remove_cached_path(path)
    if not removed:
        return False, None
    _prune_scan_store()
    error = await sync_deleted(path)
    if error:
        log("Movie Match", "WARN", f"Sync after missing file failed ({path}): {error}")
    return True, error


def _missing_response(path: str, removed: bool, error: str | None) -> JSONResponse:
    message = (
        "File is missing — removed from Movie Match."
        if removed
        else "File is missing."
    )
    if error:
        message += f" Sync warning: {error}."
    log("Movie Match", "WARN", f"Missing file ({path}): {message}")
    return JSONResponse(
        {
            "ok": True,
            "missing": True,
            "removed": removed,
            "message": message,
        }
    )


# ---- routes -----------------------------------------------------------------


@router.get("/api/media/item/{item_id}")
async def api_item(
    item_id: str,
    request: Request,
    user_id: str = "",
    user: str = Depends(require_login),
):
    """Full metadata for one item — powers the hover popup on any page."""
    if not _USER_ID_RE.fullmatch(item_id):
        return JSONResponse({"ok": False, "error": "Not found."}, status_code=404)
    client = get_client()
    try:
        uid = user_id if user_id and _USER_ID_RE.fullmatch(user_id) else await _any_user(client)
        if not uid:
            return JSONResponse({"ok": False, "error": "No Jellyfin users."}, status_code=502)
        it = await client.get_item_any(item_id, _USER_ITEM_FIELDS, uid)
    except JellyfinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    details = _item_details(it)
    # The popup links to the movie/series page when the item is in Radarr or
    # Sonarr, and to that app's search page otherwise (the client builds that
    # fallback from the base URL below). Lookups are best-effort: the popup must
    # open even when an arr is down.
    from .arr import base_url, links_for_paths

    radarr_url = base_url("radarr")
    sonarr_url = base_url("sonarr")
    radarr_link = ""
    sonarr_link = ""
    path = details.get("path") or ""
    kind = details.get("type") or ""
    try:
        if path and kind in ("Movie", "Video") and radarr_url:
            radarr_link = (await links_for_paths([path], []))["radarr"].get(path, "")
        elif path and kind in ("Series", "Episode") and sonarr_url:
            sonarr_link = (await links_for_paths([], [path]))["sonarr"].get(path, "")
    except Exception as exc:  # noqa: BLE001 — the popup must open regardless
        log("Arr", "WARN", f"Arr link lookup failed ({item_id}): {exc}")

    return JSONResponse(
        {
            "ok": True,
            "item": details,
            "jellyfin_url": config.settings.jellyfin_url,
            "radarr_url": radarr_url,
            "sonarr_url": sonarr_url,
            "radarr_link": radarr_link,
            "sonarr_link": sonarr_link,
        }
    )


@router.post("/api/arr/links")
async def api_arr_links(request: Request, user: str = Depends(require_login)):
    """Resolve a page of rows to Radarr/Sonarr deep links.

    The table posts the library paths of its rendered movie and series/episode
    rows (``{"radarr": [...], "sonarr": [...]}``) once per page and patches the
    "Open" menu links with the answer; an item that is not in the app keeps its
    search link. Lookups are cached, so re-rendering the same rows is free.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 — an empty or malformed body means no links
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    movies = payload.get("radarr") if isinstance(payload.get("radarr"), list) else []
    shows = payload.get("sonarr") if isinstance(payload.get("sonarr"), list) else []

    from .arr import links_for_paths

    try:
        result = await links_for_paths(movies, shows)
    except Exception as exc:  # noqa: BLE001 — a lookup failure must not break a page
        log("Arr", "WARN", f"Arr link lookup failed: {exc}")
        result = {"radarr": {}, "sonarr": {}}
    return JSONResponse({"ok": True, **result})


@router.get("/api/media/image/{item_id}")
async def api_media_image(
    item_id: str,
    tag: str = "",
    kind: str = "Primary",
    w: int = 240,
    user: str = Depends(require_login),
):
    if not _USER_ID_RE.fullmatch(item_id):
        return Response(status_code=404)
    if kind not in _IMAGE_KINDS:
        kind = "Primary"
    try:
        content, ctype = await get_client().get_image(item_id, tag, kind, max(32, min(w, 800)))
    except JellyfinError:
        return Response(status_code=404)
    return Response(
        content=content,
        media_type=ctype,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post("/api/media/rescan")
async def api_media_rescan(path: str = Form(""), user: str = Depends(require_login)):
    """Rescan a single library file path (e.g. after adding a subtitle)."""
    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    if await _path_is_missing(path):
        removed, error = await _drop_missing_path(path)
        return _missing_response(path, removed, error)
    try:
        await get_client().scan_paths([path])
    except JellyfinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    log("Jellyfin", "INFO", f"Rescan started: {path}")
    return JSONResponse({"ok": True, "message": "Rescan started."})


@router.post("/api/media/sync")
async def api_media_sync(
    path: str = Form(""),
    item_id: str = Form(""),
    user: str = Depends(require_login),
):
    """Re-probe one Jellyfin item and merge its refreshed metadata into the cache.

    Missing files drop their stale cached row and notify Jellyfin/Arrs; a
    Jellyfin 404 does the same and asks Jellyfin to rescan the path. For an
    existing item the refresh is queued and polled to completion (bounded) so
    the response carries the settled row for the table to patch in place.
    """
    path = path.strip()
    item_id = item_id.strip()
    if path and await _path_is_missing(path):
        removed, error = await _drop_missing_path(path)
        return _missing_response(path, removed, error)
    if not item_id and path:
        from .jellyfin_id import item_id_for_path

        item_id = item_id_for_path(path)
    if not item_id:
        return JSONResponse(
            {"ok": False, "error": "No Jellyfin item for this file."},
            status_code=404,
        )
    if not _USER_ID_RE.fullmatch(item_id):
        return JSONResponse({"ok": False, "error": "Not found."}, status_code=404)
    try:
        client = get_client()
        await client.refresh_item(item_id)
    except JellyfinError as exc:
        if getattr(exc, "status", None) == 404 and path:
            # Jellyfin no longer has this item: the cached row is stale. Drop
            # it and ask Jellyfin to rescan the path in case the file is still
            # there under a new item id.
            from .jellyfin_id import remove_cached_path

            removed = remove_cached_path(path)
            if removed:
                _prune_scan_store()
            scan_error = None
            try:
                await get_client().scan_paths([path])
            except JellyfinError as scan_exc:
                scan_error = str(scan_exc)
            message = (
                "Jellyfin item no longer exists — removed from Movie Match."
                if removed
                else "Jellyfin item no longer exists."
            )
            if scan_error:
                message += f" Rescan failed: {scan_error}."
            log("Movie Match", "WARN", f"Stale Jellyfin item ({path}): {message}")
            return JSONResponse(
                {
                    "ok": True,
                    "missing": True,
                    "stale": True,
                    "removed": removed,
                    "message": message,
                }
            )
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    row = await _refresh_cached_row(client, item_id, path)
    log("Jellyfin", "INFO", f"Item refresh started: {path or item_id}")
    return JSONResponse(
        {
            "ok": True,
            "message": "Jellyfin refresh started.",
            "row": row,
        }
    )


@router.post("/api/arr/rescan")
async def api_arr_rescan(
    kind: str = Form(""),
    path: str = Form(""),
    user: str = Depends(require_login),
):
    """Rescan one Radarr movie or Sonarr series for a single file path."""
    kind = (kind or "").strip().lower()
    path = (path or "").strip()
    if kind not in ("radarr", "sonarr"):
        return JSONResponse(
            {"ok": False, "error": "kind must be 'radarr' or 'sonarr'."}, status_code=400
        )
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)

    from .arr import find_and_rescan

    result = await find_and_rescan(kind, path)
    if result.get("ok"):
        log("Arr", "INFO", f"{kind.title()} rescan started: {result.get('title')} ({path})")
        return JSONResponse(
            {
                "ok": True,
                "kind": kind,
                "id": result["id"],
                "title": result["title"],
                "message": f"{kind.title()} rescan started ({result['title']}).",
            }
        )
    if result.get("status") == "skipped":
        return JSONResponse({"ok": False, "error": result.get("reason")}, status_code=404)
    return JSONResponse({"ok": False, "error": result.get("error")}, status_code=502)
