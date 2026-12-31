"""External subtitle file routes: delete, rename and sync.

These mutate files next to a library video, so each one needs the File
management setting and the same-origin CSRF header. Search and download live in
:mod:`app.subtitle_search`; both routers are included by this module.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Header
from fastapi.responses import JSONResponse

from . import notifications, subtitle_cache
from .config import config
from .logs import log
from .media_probe import _external_subtitles, resolve_ffmpeg, resolve_ffsubsync
from .paths import resolve_path
from .scan_store import _save_state, _state
from .subtitle_lang import normalize_language_codes
from .subtitle_search import (
    _download_languages,
    _filename_query,
    _jellyfin_query,
    _mark_unscanned,
    _season_episode,
    router as search_router,
    subtitles_download,
    subtitles_search,
)
from .subtitles import _library_row, _media_search_url, _write_gate
from .web import require_login

router = APIRouter()
router.include_router(search_router)


@router.get("/api/subtitles/versions")
async def subtitles_versions(
    user: str = Depends(require_login),
    path: str = "",
):
    """Previous subtitle versions kept for one video during the short cache."""
    path = (path or "").strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    if _library_row(path) is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=400
        )
    versions = await asyncio.to_thread(subtitle_cache.list_versions, path, local)
    return JSONResponse({"ok": True, "versions": versions})


@router.post("/api/subtitles/restore")
async def subtitles_restore(
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    version_id: str = Form(""),
):
    """Restore one previous subtitle version, keeping the current one first.

    Write-gated like the other file mutations. A version can only resolve inside
    the cache folder for this video, and its filename is validated as a plain
    basename, so this cannot write to an arbitrary path.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = (path or "").strip()
    version_id = (version_id or "").strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    if not version_id:
        return JSONResponse({"ok": False, "error": "No version selected."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=400
        )

    item = await asyncio.to_thread(
        subtitle_cache.read_version, path, local, version_id
    )
    if item is None:
        return JSONResponse(
            {
                "ok": False,
                "error": "That previous version is no longer available.",
            },
            status_code=404,
        )
    meta, content = item
    filename = str(meta.get("filename") or "")
    if (
        not filename
        or filename != os.path.basename(filename)
        or "/" in filename
        or "\\" in filename
    ):
        return JSONResponse(
            {"ok": False, "error": "Invalid subtitle filename in cache."},
            status_code=400,
        )
    target = os.path.join(os.path.dirname(local), filename)

    def _restore() -> None:
        if os.path.isfile(target):
            with open(target, "rb") as fh:
                current = fh.read()
            if current != content:
                try:
                    subtitle_cache.store_previous(
                        path, local, filename, current, source="restore"
                    )
                except OSError as exc:
                    raise OSError(
                        f"Could not back up the current subtitle; restore "
                        f"cancelled: {exc}"
                    ) from exc
        tmp = target + ".part"
        try:
            with open(tmp, "wb") as fh:
                fh.write(content)
            os.replace(tmp, target)
        finally:
            try:
                if os.path.lexists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        subtitle_cache.delete_version(path, local, version_id)

    try:
        await asyncio.to_thread(_restore)
    except OSError as exc:
        log("Search", "ERROR", f"Subtitle restore failed: {target}: {exc}")
        notifications.publish(
            "error",
            "Subtitle restore failed",
            f"{Path(path).name} — {filename}: {exc}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, filename],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse(
            {"ok": False, "error": f"Could not restore the subtitle: {exc}"},
            status_code=500,
        )

    _mark_unscanned(path)

    from .media import sync_path

    jellyfin = await sync_path(path, row.get("id") or "")
    if jellyfin:
        log("Search", "WARN", f"Sync after restore failed: {jellyfin}")

    log("Search", "INFO", f"Restored subtitle version: {filename}")
    detail = f"{Path(path).name} — Restored {filename}."
    if jellyfin:
        detail += f" Sync warning: {jellyfin}."
    notifications.publish(
        "warning" if jellyfin else "success",
        "Subtitle restore complete with warning" if jellyfin else "Subtitle restore complete",
        detail,
        source="Search",
        tab="Search",
        detail_match=[Path(path).name, filename],
        user=user,
        url=_media_search_url(path),
        link_label="Show in Search",
    )
    return JSONResponse(
        {
            "ok": True,
            "message": f"Restored {filename}.",
            "file": filename,
            "jellyfin": jellyfin,
        }
    )


def _sync_subtitle_file(
    video: str, subtitle: str, offset: float | None
) -> tuple[bool, str | None, str]:
    """Sync ``subtitle`` to ``video`` in place. Returns ``(ok, error, method)``.

    With no offset this runs ffsubsync (audio-waveform alignment). A manual
    offset shifts the file with ffmpeg instead (srt only). The original file is
    only replaced once the tool produced valid output, so a failure leaves it
    untouched.
    """
    target = Path(subtitle)
    # A dotted temp name keeps it hidden from ``_external_subtitles`` while it
    # exists, and the real extension lets the tool infer the format.
    tmp = str(target.with_name(f".{target.stem}.jfsync{target.suffix}"))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    def run(cmd: list[str]) -> tuple[bool, str | None]:
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600,
                encoding="utf-8", errors="replace", creationflags=creationflags,
            )
        except FileNotFoundError:
            return False, "the tool could not be started."
        except subprocess.TimeoutExpired:
            return False, "the sync timed out."
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        if result.returncode != 0:
            lines = [ln for ln in (result.stderr or result.stdout or "").splitlines() if ln.strip()]
            return False, (lines[-1].strip() if lines else f"exit code {result.returncode}")
        return True, None

    try:
        if offset is None:
            ffsubsync = resolve_ffsubsync()
            if not ffsubsync:
                return False, "ffsubsync was not found.", "none"
            cmd = [ffsubsync, "-i", subtitle, "-o", tmp]
            ffmpeg = resolve_ffmpeg()
            if ffmpeg:
                cmd += ["--ffmpeg-path", ffmpeg]
            cmd.append(video)
            ok, err = run(cmd)
            if not ok:
                return False, f"ffsubsync: {err}", "ffsubsync"
            method = "ffsubsync"
        else:
            if target.suffix.lower() != ".srt":
                return False, "a manual offset only works for .srt subtitles.", "ffmpeg"
            ffmpeg = resolve_ffmpeg()
            if not ffmpeg:
                return False, "ffmpeg was not found.", "ffmpeg"
            cmd = [
                ffmpeg,
                "-i", video,
                "-itsoffset", str(offset),
                "-i", subtitle,
                "-map", "1:s:0",
                "-c", "srt",
                "-y",
                tmp,
            ]
            ok, err = run(cmd)
            if not ok:
                return False, f"ffmpeg: {err}", "ffmpeg"
            method = "ffmpeg"

        if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            return False, "the sync produced no output.", method
        os.replace(tmp, subtitle)
        return True, None, method
    finally:
        if os.path.lexists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


@router.post("/api/subtitles/delete")
async def subtitles_delete(
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    file: str = Form(""),
):
    """Delete one external subtitle file next to a library video.

    Write-gated like the other file mutations. The requested file must be one
    of the video's own external subtitles (recomputed here), so this can never
    delete an arbitrary file even if the caller is authenticated.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = (path or "").strip()
    file = (file or "").strip()
    if not path or not file:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=400
        )
    if file not in {e["file"] for e in _external_subtitles(local)}:
        return JSONResponse(
            {
                "ok": False,
                "error": "That subtitle does not belong to this video.",
            },
            status_code=403,
        )

    from .files import browser_roots, delete_entry

    result = delete_entry(os.path.join(os.path.dirname(local), file), browser_roots())
    if not result.get("ok"):
        error = result.get("error") or "Delete failed."
        log("Search", "WARN", f"Subtitle delete refused ({error}): {file}")
        notifications.publish(
            "error",
            "Subtitle delete failed",
            f"{Path(path).name} — {file}: {error}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, file],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    _mark_unscanned(path)

    # Tell Jellyfin the file changed so the subtitle disappears from its view.
    from .media import sync_path

    jellyfin = await sync_path(path, row.get("id") or "")
    if jellyfin:
        log("Search", "WARN", f"Sync after delete failed: {jellyfin}")

    log("Search", "INFO", f"Deleted subtitle: {os.path.basename(result['src'])}")
    detail = f"{Path(path).name} — Deleted {file}."
    if jellyfin:
        detail += f" Sync warning: {jellyfin}."
    notifications.publish(
        "warning" if jellyfin else "success",
        "Subtitle delete complete with warning" if jellyfin else "Subtitle delete complete",
        detail,
        source="Search",
        tab="Search",
        detail_match=[Path(path).name, file],
        user=user,
        url=_media_search_url(path),
        link_label="Show in Search",
    )
    return JSONResponse(
        {
            "ok": True,
            "message": f"Deleted {file}.",
            "file": file,
            "jellyfin": jellyfin,
        }
    )


@router.post("/api/subtitles/rename")
async def subtitles_rename(
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    file: str = Form(""),
    language: str = Form(""),
):
    """Rename one external subtitle file to ``<video-stem>.<code><ext>``.

    Write-gated like the other file mutations. ``language`` is a code or a
    display name; the new name matches what the downloader writes. The file
    must be one of the video's own external subtitles, so this can never touch
    an arbitrary file.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = (path or "").strip()
    file = (file or "").strip()
    language = (language or "").strip()
    if not path or not file:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    code = normalize_language_codes(language).split(",")[0] if language else ""
    if not code:
        return JSONResponse(
            {"ok": False, "error": "No language to rename to."}, status_code=400
        )
    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=400
        )
    if file not in {e["file"] for e in _external_subtitles(local)}:
        return JSONResponse(
            {"ok": False, "error": "That subtitle does not belong to this video."},
            status_code=403,
        )

    folder = os.path.dirname(local)
    ext = Path(file).suffix.lower()
    target_name = f"{Path(local).stem}.{code}{ext}"
    if target_name == file:
        return JSONResponse(
            {"ok": True, "message": f"Already named {file}.", "file": file}
        )
    if os.path.lexists(os.path.join(folder, target_name)):
        return JSONResponse(
            {
                "ok": False,
                "exists": True,
                "error": f"{target_name} already exists.",
            },
            status_code=409,
        )

    from .files import browser_roots, rename_entry

    result = rename_entry(os.path.join(folder, file), target_name, browser_roots())
    if not result.get("ok"):
        error = result.get("error") or "Rename failed."
        log("Search", "WARN", f"Subtitle rename refused ({error}): {file}")
        notifications.publish(
            "error",
            "Subtitle rename failed",
            f"{Path(path).name} — {file}: {error}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, file, target_name],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({"ok": False, "error": error}, status_code=400)

    _mark_unscanned(path)

    # Tell Jellyfin the file changed so the new name shows up right away.
    from .media import sync_path

    jellyfin = await sync_path(path, row.get("id") or "")
    if jellyfin:
        log("Search", "WARN", f"Sync after rename failed: {jellyfin}")

    log("Search", "INFO", f"Renamed subtitle: {file} -> {target_name}")
    detail = f"{Path(path).name} — Renamed {file} to {target_name}."
    if jellyfin:
        detail += f" Sync warning: {jellyfin}."
    notifications.publish(
        "warning" if jellyfin else "success",
        "Subtitle rename complete with warning" if jellyfin else "Subtitle rename complete",
        detail,
        source="Search",
        tab="Search",
        detail_match=[Path(path).name, file, target_name],
        user=user,
        url=_media_search_url(path),
        link_label="Show in Search",
    )
    return JSONResponse(
        {
            "ok": True,
            "message": f"Renamed {file} to {target_name}.",
            "file": target_name,
            "jellyfin": jellyfin,
        }
    )


@router.post("/api/subtitles/sync")
async def subtitles_sync(
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    file: str = Form(""),
    offset: str = Form(""),
):
    """Re-align one external subtitle file to its video.

    Write-gated like the other file mutations. Without an offset the file is
    aligned with ffsubsync; a numeric ``offset`` (seconds) shifts it with ffmpeg
    instead. The requested file must be one of the video's own external
    subtitles, and the original is only replaced once the tool succeeds.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = (path or "").strip()
    file = (file or "").strip()
    if not path or not file:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    if _library_row(path) is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=400
        )
    if file not in {e["file"] for e in _external_subtitles(local)}:
        return JSONResponse(
            {"ok": False, "error": "That subtitle does not belong to this video."},
            status_code=403,
        )

    offset_val: float | None = None
    if isinstance(offset, str) and offset.strip():
        try:
            offset_val = float(offset)
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "The offset must be a number of seconds."},
                status_code=400,
            )
    if offset_val is None and not resolve_ffsubsync():
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    "ffsubsync is required to sync subtitles. Put ffsubsync.exe in "
                    "the Tools folder, install it on PATH, or set JFTOOLS_FFSUBSYNC."
                ),
            },
            status_code=400,
        )

    subtitle = os.path.join(os.path.dirname(local), file)
    ok, err, method = await asyncio.to_thread(
        _sync_subtitle_file, local, subtitle, offset_val
    )
    if not ok:
        error = err or "Sync failed."
        log("Search", "WARN", f"Subtitle sync failed ({error}): {file}")
        notifications.publish(
            "error",
            "Subtitle sync failed",
            f"{Path(path).name} — {file}: {error}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, file],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({"ok": False, "error": error}, status_code=502)

    # The filename and language do not change, so there is nothing else to do:
    # Jellyfin reads the subtitle from disk, and the stored track data (name,
    # language, forced) is still accurate.
    if method == "ffmpeg":
        message = f"Shifted {file} by {offset_val}s."
    else:
        message = f"Synced {file}."
    log("Search", "INFO", f"{message} ({method})")
    notifications.publish(
        "success",
        "Subtitle sync complete",
        f"{Path(path).name} — {message}",
        source="Search",
        tab="Search",
        detail_match=[Path(path).name, file],
        user=user,
        url=_media_search_url(path),
        link_label="Show in Search",
    )
    return JSONResponse(
        {
            "ok": True,
            "message": message,
            "file": file,
            "method": method,
        }
    )
