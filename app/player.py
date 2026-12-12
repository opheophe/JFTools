"""Playback ? stream a library video to the browser, with its subtitle tracks.

The subtitle dialog and the Actions menus open ``/play`` in a small popup
window. That page streams the original file and offers every subtitle track the
scanner knows about ? embedded streams are extracted with ffmpeg, external
files are converted to WebVTT. When the browser cannot decode the file's audio
(DTS, TrueHD, often AC-3), the player converts *only the audio* to a small
cached AAC track and plays it next to the muted video; a full remux into a
browser-friendly MP4 is kept just for files whose video itself will not play.

Everything here is read-only, so it needs a login but not the File management
setting. Paths go through the Media-path mappings and must land inside the
browsable media roots, exactly like the file browser.

The media probes, cache jobs and Jellyfin HLS proxy live in
:mod:`app.player_media`, :mod:`app.player_cache` and :mod:`app.player_hls`;
their names are re-exported here so existing callers keep working.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from .config import config
from .jellyfin.client import JellyfinError
from .languages import language_code
from .player_cache import (
    PLAY_CACHE_MAX_AGE,
    PLAY_CACHE_MAX_BYTES,
    PREPARE_TIMEOUT,
    _cache_file,
    _cache_limits,
    _companion_file,
    _duration_for,
    _play_cache_dir,
    _prepare,
    _prepare_task,
    _prepared_audio,
    _prepared_file,
    _run_ffmpeg_with_progress,
    _run_prepare,
    prune_play_cache,
)
from .player_hls import (
    HLS_DEVICE_PROFILE,
    HLS_SESSION_TTL,
    _absolute_jellyfin,
    _asset_url,
    _decode_asset,
    _encode_asset,
    _fetch_hls_text,
    _hls_available,
    _hls_sessions,
    _jellyfin_audio_indices,
    _jellyfin_item,
    _jellyfin_parts,
    _normalize_jellyfin,
    _prune_hls_sessions,
    _rewrite_playlist,
    _safe_upstream,
    _start_hls_session,
    _strip_api_key,
    router as hls_router,
)
from .player_media import (
    CONVERTIBLE_SUBTITLE_EXTENSIONS,
    IMAGE_SUB_CODECS,
    UNPLAYABLE_AUDIO,
    VIDEO_TYPES,
    SubError,
    _AUDIO_CACHE,
    _EXT_CODEC_CACHE,
    _SUB_CACHE,
    _VIDEO_CACHE,
    _audio_from_probe,
    _audio_info,
    _audio_key,
    _audio_tracks,
    _ffmpeg_to_vtt,
    _hms_to_seconds,
    _internal_spec,
    _local_video,
    _no_window,
    _parse_spec,
    _probe_audio,
    _probe_codec_with,
    _probe_sub_codec,
    _probe_video,
    _read_text,
    _ttl_cache_put,
    _video_info,
    _video_key,
    _video_media_type,
    _vtt_embedded,
    _vtt_external,
    audio_copy_reason,
    srt_to_vtt,
)
from .subtitles import _subtitle_lang_name, resolve_ffmpeg, subtitle_tracks_for
from .web import require_login, templates

router = APIRouter()
router.include_router(hls_router)

_prepare_task: asyncio.Task | None = None


@router.get("/play", response_class=HTMLResponse)
async def play_page(
    request: Request,
    user: str = Depends(require_login),
    path: str = Query(""),
    track: str = Query(""),
):
    """The player window itself (opened by the Actions menus and the dialog)."""
    path = (path or "").strip()
    name = os.path.basename(path.replace("\\", "/")) or "Player"
    return templates.TemplateResponse(
        request,
        "play.html",
        {"request": request, "path": path, "track": (track or "").strip(), "file": name},
    )


def _preferred_languages() -> list[str]:
    """Language codes *and* display names the player should show first."""
    raw = (config.settings.opensubtitles_languages or "en")
    out: list[str] = []
    for code in (c.strip().lower() for c in raw.split(",")):
        if not code:
            continue
        out.append(code)
        name = _subtitle_lang_name(code)
        if name and name.lower() not in out:
            out.append(name.lower())
    return out


def _pick_default(tracks: list[dict]) -> int:
    """Index of the track to show without being asked, or -1.

    External subtitles first (those are the files the dialog downloads and
    syncs), starting with the configured languages, then anything playable.
    """
    def first(pred) -> int:
        for i, t in enumerate(tracks):
            if t.get("playable") and pred(t):
                return i
        return -1

    for pref in _preferred_languages():
        found = first(
            lambda t, p=pref: t["kind"] == "external"
            and not t["forced"]
            and (t.get("lang") or "").lower() == p
        )
        if found >= 0:
            return found
    for pred in (
        lambda t: t["kind"] == "external" and not t["forced"] and not t.get("ai"),
        lambda t: t["kind"] == "external" and not t["forced"],
        lambda t: t["kind"] == "external",
        lambda t: True,
    ):
        found = first(pred)
        if found >= 0:
            return found
    return -1


@router.get("/api/player/tracks")
async def player_tracks(user: str = Depends(require_login), path: str = Query("")):
    """Every subtitle track for one library video, as the player should list it."""
    path = (path or "").strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    local = _local_video(path)
    if not local:
        return JSONResponse(
            {
                "ok": False,
                "error": "The video file is not reachable. Set the Media paths "
                         "on the Settings page.",
            },
            status_code=404,
        )

    internal, external = await subtitle_tracks_for(path)
    tracks: list[dict] = []
    for ordinal, t in enumerate(internal):
        codec = (t.get("codec") or "").lower()
        playable = codec not in IMAGE_SUB_CODECS
        label = t.get("name") or t.get("lang") or f"Track {ordinal + 1}"
        if not playable:
            label += " — image subtitles"
        tracks.append({
            "spec": _internal_spec(t, ordinal),
            "kind": "internal",
            "label": label,
            "lang": t.get("lang") or "",
            "code": language_code(t.get("code") or "")
            or language_code(t.get("lang") or ""),
            "codec": codec,
            "forced": bool(t.get("forced")),
            "playable": playable,
        })
    for e in external:
        label = e.get("lang") or "Unknown"
        if e.get("forced"):
            label += " (forced)"
        if e.get("ai"):
            label += " (AI)"
        # The file name too: a film often has an English embedded track *and* an
        # English .srt, and "English" twice in the selector is no help.
        label += f" — {e['file']}"
        codec = Path(e["file"]).suffix.lstrip(".").lower()
        playable = True
        if codec == "sub":
            # A .sub can be a VobSub image stream or MicroDVD/SubViewer text.
            probed = await asyncio.to_thread(
                _probe_sub_codec, os.path.join(os.path.dirname(local), e["file"])
            )
            if probed in IMAGE_SUB_CODECS:
                playable = False
                label += " — image subtitles"
        tracks.append({
            "spec": f"external:{e['file']}",
            "kind": "external",
            "label": label,
            "file": e["file"],
            "lang": e.get("lang") or "",
            "code": language_code(e.get("lang") or ""),
            "codec": codec,
            "forced": bool(e.get("forced")),
            "playable": playable,
        })

    default = _pick_default(tracks)
    if default >= 0:
        tracks[default]["default"] = True

    # Every audio stream, for the language selector. Probe these before
    # _audio_info so the first stream's summary comes from the same ffprobe run.
    streams = await asyncio.to_thread(_audio_tracks, local)
    # Jellyfin's AudioStreamIndex uses its own MediaStream indices, which drift
    # from ffprobe's when external subtitles or other streams shift them; map
    # each ffprobe audio stream to Jellyfin's index by ordinal for HLS switching.
    jf_indices = await _jellyfin_audio_indices(path)
    audio_list: list[dict] = []
    for ordinal, stream in enumerate(streams or []):
        jf_index = jf_indices[ordinal] if jf_indices and ordinal < len(jf_indices) else None
        audio_list.append({
            "index": stream.get("index"),
            "jf_index": jf_index,
            "ordinal": ordinal,
            "lang": stream.get("lang") or "",
            "code": stream.get("code") or "",
            "title": stream.get("title") or "",
            "name": stream.get("name") or stream.get("lang") or f"Audio {ordinal + 1}",
            "codec": (stream.get("codec") or "").lower(),
            "channels": stream.get("channels") or 0,
            "layout": stream.get("layout") or "",
            "default": bool(stream.get("default")),
            "commentary": bool(stream.get("commentary")),
            "copy_reason": stream.get("copy_reason") or audio_copy_reason(stream),
        })

    # What the browser will make of this file's audio. The page needs to know
    # before it starts: an undecodable track plays silently without any error.
    audio = await asyncio.to_thread(_audio_info, local)
    reason = audio_copy_reason(audio)
    video = await asyncio.to_thread(_video_info, local)
    duration = await _duration_for(path, local)

    return JSONResponse({
        "ok": True,
        "file": os.path.basename(path.replace("\\", "/")),
        "tracks": tracks,
        "audio": audio,
        "audio_tracks": audio_list,
        "video": video,
        "container": (video or {}).get("container", ""),
        "duration": float(duration or 0),
        "needs_copy": bool(reason),
        "copy_reason": reason,
        "copy_ready": _prepared_file(path) is not None,
        "audio_ready": _prepared_audio(path) is not None,
        "hls_available": _hls_available(path),
    })

@router.get("/api/player/sub")
async def player_sub(
    user: str = Depends(require_login),
    path: str = Query(""),
    track: str = Query(""),
):
    """The WebVTT for one subtitle track, for a ``<track>`` element."""
    local = _local_video(path)
    if not local:
        return Response(
            "The video file is not reachable. Set the Media paths on Settings.",
            status_code=404, media_type="text/plain",
        )

    kind, key = _parse_spec(track)
    try:
        mtime = os.stat(local).st_mtime
    except OSError:
        mtime = 0.0
    cache_key = (path, track, mtime)
    cached = _SUB_CACHE.get(cache_key)
    if cached is None:
        try:
            if kind == "external":
                cached = await asyncio.to_thread(_vtt_external, local, key)
            elif kind in ("internal", "sub"):
                cached = await asyncio.to_thread(_vtt_embedded, local, kind, key)
            else:
                return Response("Unknown subtitle track.", status_code=400, media_type="text/plain")
        except SubError as exc:
            return Response(str(exc), status_code=415, media_type="text/plain")
        _ttl_cache_put(cache_key, cached)

    return Response(
        cached,
        media_type="text/vtt",
        headers={"Cache-Control": "no-store"},
    )


@router.api_route("/api/player/audio", methods=["GET", "HEAD"])
async def player_audio(
    user: str = Depends(require_login),
    path: str = Query(""),
    prepared: str = Query(""),
    stream: int = Query(0),
):
    """The cached audio-only conversion, for the companion <audio> element.

    The conversion is AAC, so every browser can decode it; the page plays it
    alongside the original (muted) video when the file's own audio cannot be
    decoded. ``stream`` selects which embedded audio track was converted.
    """
    local = _prepared_audio(path, max(0, int(stream or 0)))
    if not local:
        return JSONResponse(
            {"ok": False, "error": "No converted audio for this file."},
            status_code=404,
        )
    return FileResponse(
        local,
        media_type="audio/mp4",
        headers={"Cache-Control": "no-store"},
    )


@router.api_route("/api/player/stream", methods=["GET", "HEAD"])
async def player_stream(
    user: str = Depends(require_login),
    path: str = Query(""),
    prepared: str = Query(""),
):
    """Stream the video. ``FileResponse`` handles Range, so the browser can seek."""
    if prepared:
        local = _prepared_file(path)
        if not local:
            return JSONResponse(
                {"ok": False, "error": "No browser copy for this file."},
                status_code=404,
            )
    else:
        local = _local_video(path)
        if not local:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "The video file is not reachable. Set the Media paths "
                             "on the Settings page.",
                },
                status_code=404,
            )
    return FileResponse(
        local,
        media_type=_video_media_type(local),
        headers={"Cache-Control": "no-store"},
    )


def _prepare_running() -> bool:
    return _prepare_task is not None and not _prepare_task.done()


@router.get("/api/player/prepare")
async def player_prepare(
    user: str = Depends(require_login),
    path: str = Query(""),
    kind: str = Query("copy"),
    stream: int = Query(0),
):
    """Start (or report) a playback aid.

    ``kind="audio"`` converts only the chosen audio stream to AAC — fast and
    small — which the page plays next to the original video. ``kind="copy"`` is
    the full remux into a browser-friendly MP4, for files whose video itself
    will not play.
    """
    global _prepare_task

    path = (path or "").strip()
    kind = (kind or "copy").strip().lower()
    stream = max(0, int(stream or 0))
    if kind not in ("audio", "copy"):
        return JSONResponse(
            {"ok": False, "error": "Unknown preparation kind."}, status_code=400
        )
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    local = _local_video(path)
    if not local:
        return JSONResponse(
            {"ok": False, "error": "The video file is not reachable."}, status_code=404
        )
    if kind == "audio" and _prepared_audio(path, stream):
        return JSONResponse({
            "ok": True, "status": "done", "percent": 100,
            "kind": kind, "stream": stream,
        })
    if kind == "copy" and _prepared_file(path):
        return JSONResponse({
            "ok": True, "status": "done", "percent": 100,
            "kind": kind, "stream": 0,
        })

    if _prepare_running():
        same_audio = kind == "audio" and _prepare.get("stream", 0) == stream
        if _prepare.get("path") == path and _prepare.get("kind") == kind and (
            kind == "copy" or same_audio
        ):
            return JSONResponse(
                {
                    "ok": True,
                    "status": "running",
                    "percent": _prepare["percent"],
                    "kind": kind,
                    "stream": stream,
                }
            )
        return JSONResponse(
            {"ok": False, "error": "Another file is already being prepared."},
            status_code=409,
        )

    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        return JSONResponse(
            {
                "ok": False,
                "error": "ffmpeg is not available, so the audio can't be converted.",
            },
            status_code=400,
        )

    _prepare.update({
        "status": "running", "path": path, "percent": 0, "error": None,
        "kind": kind, "stream": stream,
    })
    _prepare_task = asyncio.create_task(
        _run_prepare(ffmpeg, path, local, kind, stream)
    )
    return JSONResponse({
        "ok": True, "status": "running", "percent": 0,
        "kind": kind, "stream": stream,
    })


@router.get("/api/player/prepare/status")
async def player_prepare_status(
    user: str = Depends(require_login),
    path: str = Query(""),
    stream: int = Query(0),
):
    """Progress for the audio conversion or browser copy of one file."""
    path = (path or "").strip()
    stream = max(0, int(stream or 0))
    kind = _prepare.get("kind")
    same_job = (
        _prepare.get("path") == path
        and (kind != "audio" or _prepare.get("stream", 0) == stream)
    )
    if same_job and not _prepare_running():
        if _prepare["status"] == "error":
            return JSONResponse({
                "ok": True, "status": "error", "percent": 0,
                "error": _prepare["error"],
                "kind": kind,
                "stream": _prepare.get("stream", 0),
            })
        if _prepare["status"] == "done":
            return JSONResponse({
                "ok": True, "status": "done", "percent": 100,
                "kind": kind,
                "stream": _prepare.get("stream", 0),
            })
    if same_job and _prepare_running():
        percent = int(_prepare["percent"] or 0)
        label = "Converting audio…" if kind == "audio" else "Making a browser copy…"
        return JSONResponse({
            "ok": True, "status": "running", "percent": percent,
            "message": f"{label} {percent}%",
            "kind": kind,
            "stream": _prepare.get("stream", 0),
        })
    if path and _prepared_file(path):
        return JSONResponse({"ok": True, "status": "done", "percent": 100, "kind": "copy"})
    if path and _prepared_audio(path, stream):
        return JSONResponse({
            "ok": True, "status": "done", "percent": 100,
            "kind": "audio", "stream": stream,
        })
    return JSONResponse({"ok": True, "status": "idle", "percent": 0})
