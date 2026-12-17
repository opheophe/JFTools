"""Jellyfin HLS proxying for files the browser cannot play directly.

Jellyfin hands back a playlist whose URLs point at its own host; these helpers
normalise them against the configured API root, wrap every URI behind a random
session token so the browser cannot use us as an open proxy, and stream the
playlist, segments and keys back through the dashboard.
"""
from __future__ import annotations

import base64
import re
import secrets
import time
import urllib.parse

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import config
from .jellyfin.client import JellyfinError, get_client, get_stream_client
from .logs import log
from .player_media import _local_video
from .subtitles import _library_row
from .web import require_login

router = APIRouter()

# HLS sessions proxied from Jellyfin: a random token keeps the browser from
# choosing an arbitrary upstream URL, and the TTL drops sessions whose page was
# closed without telling us.
HLS_SESSION_TTL = 6 * 3600
_hls_sessions: dict[str, dict] = {}

# The Jellyfin device profile used when the browser cannot play a file itself.
# Only HLS H.264/AAC is offered, so Jellyfin remuxes (or transcodes when the
# video is HEVC) instead of handing back the original container.
HLS_DEVICE_PROFILE = {
    "Name": "JFTools browser player",
    "MaxStreamingBitrate": 120_000_000,
    "MaxStaticBitrate": 120_000_000,
    "DirectPlayProfiles": [],
    "TranscodingProfiles": [
        {
            "Container": "ts",
            "Type": "Video",
            "VideoCodec": "h264",
            "AudioCodec": "aac",
            "Protocol": "hls",
            "Context": "Streaming",
            "MaxAudioChannels": "2",
            "MinSegments": 2,
            "BreakOnNonKeyFrames": True,
            "EnableSubtitlesInManifest": False,
        }
    ],
    # Firefox's MSE decoder cannot play AAC Main (or HE-AAC); Jellyfin would
    # otherwise stream-copy those into HLS, where Firefox closes the
    # MediaSource mid-playback. Requiring LC makes Jellyfin transcode only the
    # audio while still remuxing AAC LC untouched.
    "CodecProfiles": [
        {
            "Type": "VideoAudio",
            "Codec": "aac",
            "Conditions": [
                {
                    "Condition": "Equals",
                    "Property": "AudioProfile",
                    "Value": "LC",
                    "IsRequired": True,
                }
            ],
        }
    ],
    # Advertise external WebVTT support so Jellyfin does not choose to burn
    # sidecar subtitles into the video; the player renders subtitles itself
    # from /api/player/sub.
    "SubtitleProfiles": [{"Format": "vtt", "Method": "External"}],
}

def _jellyfin_item(path: str) -> dict | None:
    """The Movie Match row with a Jellyfin item id for this path, if any."""
    row = _library_row(path)
    if not row or not row.get("id"):
        return None
    return row


def _hls_available(path: str) -> bool:
    return bool(config.jellyfin_configured and _jellyfin_item(path))


def _jellyfin_parts() -> urllib.parse.SplitResult:
    return urllib.parse.urlsplit(get_client().api_root or "")


def _normalize_jellyfin(url: str) -> str:
    """Make a URL absolute against the configured Jellyfin API root.

    Jellyfin sometimes generates URLs with its own host name (a Docker service
    name, for example) that the browser cannot reach. The proxy always talks to
    the configured API root instead, keeping any base path it has.
    """
    base = _jellyfin_parts()
    prefix = base.path.rstrip("/")
    parts = urllib.parse.urlsplit(url)
    path = parts.path if parts.path.startswith("/") else "/" + parts.path
    if prefix and not (path == prefix or path.startswith(prefix + "/")):
        path = prefix + path
    return urllib.parse.urlunsplit(
        (base.scheme, base.netloc, path, parts.query, parts.fragment)
    )


def _absolute_jellyfin(url: str) -> str:
    """Make a URL returned by the Jellyfin API absolute against our base URL."""
    return _normalize_jellyfin(url)


def _strip_api_key(url: str) -> str:
    """Drop the API key from an upstream URL; the proxy authenticates instead."""
    parts = urllib.parse.urlsplit(url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k.lower().replace("_", "") != "apikey"
    ]
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
    )


def _with_audio_index(url: str, audio_index: int | None) -> str:
    """Put the chosen audio stream on an HLS URL.

    Jellyfin ignores ``AudioStreamIndex`` in the PlaybackInfo request and always
    transcodes the file's default audio; the value only takes effect on the
    master playlist URL. ``StartTimeTicks`` must *not* be added the same way —
    Jellyfin copies it into every segment URL, where it is rejected with 400 —
    so the position is restored client-side instead.
    """
    if audio_index is None:
        return url
    parts = urllib.parse.urlsplit(url)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k != "AudioStreamIndex"
    ]
    query.append(("AudioStreamIndex", str(audio_index)))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
    )


async def _jellyfin_audio_indices(path: str) -> list[int] | None:
    """The Jellyfin MediaStream ``Index`` of each audio stream, in container order.

    Jellyfin's ``AudioStreamIndex`` refers to its own MediaStream ``Index``,
    which is *not* ffprobe's absolute container index: external subtitles and
    other streams Jellyfin keeps renumber the streams, so an MKV whose audio
    sits at ffprobe indices 1 and 2 can be 2 and 3 in Jellyfin. The N-th entry
    here matches the N-th audio stream ffprobe reports (``_audio_tracks``'
    ``ordinal``), which is the stable way to address one stream.
    """
    row = _jellyfin_item(path)
    if not row or not row.get("id"):
        return None
    from .media import _any_user

    client = get_client()
    try:
        user_id = await _any_user(client)
        if not user_id:
            return None
        item = await client.get_item(user_id, row["id"])
    except JellyfinError:
        return None
    source = (item.get("MediaSources") or [{}])[0]
    return [
        int(s["Index"])
        for s in source.get("MediaStreams") or []
        if s.get("Type") == "Audio"
    ]


def _encode_asset(url: str) -> str:
    raw = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def _decode_asset(value: str) -> str:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def _safe_upstream(url: str) -> str:
    """Only allow URLs on the configured Jellyfin origin (no open proxy)."""
    base = _jellyfin_parts()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise JellyfinError("Invalid Jellyfin stream URL.")
    if parts.netloc != base.netloc:
        raise JellyfinError("Jellyfin stream URL points at another host.")
    return url


def _asset_url(token: str, url: str) -> str:
    url = _normalize_jellyfin(url)
    return f"/api/player/hls/{token}/a/{_encode_asset(_strip_api_key(url))}"


_HLS_URI_ATTR = re.compile(r'(URI=")([^"]+)(")')


def _rewrite_playlist(text: str, base_url: str, token: str) -> str:
    """Point every URI in an HLS playlist back at our proxy."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append(line)
            continue
        if stripped.startswith("#"):
            if "URI=" in stripped:
                line = _HLS_URI_ATTR.sub(
                    lambda m: m.group(1)
                    + _asset_url(token, urllib.parse.urljoin(base_url, m.group(2)))
                    + m.group(3),
                    line,
                )
            lines.append(line)
            continue
        absolute = urllib.parse.urljoin(base_url, stripped)
        lines.append(_asset_url(token, absolute))
    return "\n".join(lines) + "\n"


def _prune_hls_sessions() -> None:
    now = time.time()
    for token, session in list(_hls_sessions.items()):
        if now - float(session.get("created") or 0) > HLS_SESSION_TTL:
            _hls_sessions.pop(token, None)


async def _start_hls_session(
    path: str, start_seconds: float = 0.0, audio_index: int | None = None
) -> dict:
    """Ask Jellyfin for an HLS stream of this file and remember the session.

    ``audio_index`` is the absolute ffprobe stream index to transcode; Jellyfin
    uses the same index for its own ``MediaStreams`` entries. ``None`` lets it
    pick the file's default track.
    """
    row = _jellyfin_item(path)
    if not row:
        raise JellyfinError("This file is not in Jellyfin's Movie Match list.")
    if not config.jellyfin_configured:
        raise JellyfinError("Jellyfin is not configured.")

    from .media import _any_user

    client = get_client()
    user_id = await _any_user(client)
    if not user_id:
        raise JellyfinError("Jellyfin has no user to play this item as.")

    # A previous session for the same file may still be transcoding when a new
    # one is requested (switching audio, or re-opening the player). Stop it
    # first so Jellyfin starts a fresh transcode with the requested audio stream
    # and position instead of handing back the old session unchanged.
    for token, old in list(_hls_sessions.items()):
        if old.get("path") == path:
            _hls_sessions.pop(token, None)
            try:
                await client.stop_transcode(old.get("play_session_id") or "")
            except JellyfinError:
                pass

    start_ticks = max(0, int(float(start_seconds or 0) * 10_000_000))
    data = await client.get_playback_info(
        row["id"], user_id, HLS_DEVICE_PROFILE,
        start_ticks=0, audio_stream_index=audio_index,
    )
    sources = data.get("MediaSources") or []
    source = next(
        (s for s in sources if s.get("TranscodingUrl")),
        sources[0] if sources else {},
    )
    url = source.get("TranscodingUrl") or ""
    play_session = source.get("PlaySessionId") or data.get("PlaySessionId") or ""
    media_source = source.get("Id") or row["id"]

    if not url or ".m3u8" not in url:
        # Older Jellyfin versions may omit TranscodingUrl from PlaybackInfo,
        # and some may hand back a progressive stream: the master playlist
        # endpoint takes the same parameters and always returns HLS.
        params = {
            "MediaSourceId": media_source,
            "PlaySessionId": play_session,
            "VideoCodec": "h264",
            "AudioCodec": "aac",
            "TranscodingContainer": "ts",
            "TranscodingProtocol": "hls",
            "SegmentContainer": "ts",
            "MinSegments": "2",
            "BreakOnNonKeyFrames": "true",
            "RequireAvc": "true",
            "Context": "Streaming",
            "MaxAudioChannels": "2",
        }
        url = f"/Videos/{row['id']}/master.m3u8?{urllib.parse.urlencode(params)}"

    # Jellyfin ignores AudioStreamIndex in the PlaybackInfo request; it only
    # honours it on the master playlist URL, so carry the chosen stream there.
    url = _with_audio_index(url, audio_index)

    absolute = _absolute_jellyfin(url)
    token = secrets.token_urlsafe(24)
    _prune_hls_sessions()
    _hls_sessions[token] = {
        "created": time.time(),
        "path": path,
        "item_id": row["id"],
        "media_source_id": media_source,
        "play_session_id": play_session,
        "audio_index": audio_index,
        "url": absolute,
    }

    try:
        await client.report_playback(
            row["id"], media_source, play_session,
            position_ticks=start_ticks, event="start",
        )
    except JellyfinError:
        pass  # playback can still work without the "now playing" report

    return {
        "token": token,
        "playlist": f"/api/player/hls/{token}/master.m3u8",
        "play_session_id": play_session,
    }


async def _fetch_hls_text(url: str) -> tuple[str, str]:
    """Fetch an HLS playlist; return its text and the final upstream URL."""
    client = get_client()
    http = get_stream_client()
    resp = await http.get(url, headers=client.auth_headers())
    try:
        if resp.status_code >= 400:
            raise JellyfinError(
                f"Jellyfin returned HTTP {resp.status_code} for the HLS playlist."
            )
        return resp.text, str(resp.url)
    finally:
        await resp.aclose()

@router.get("/api/player/hls/start")
async def player_hls_start(
    user: str = Depends(require_login),
    path: str = Query(""),
    start: float = Query(0.0),
    audio_index: int = Query(-1),
):
    """Start a Jellyfin HLS transcode for a file the browser cannot play."""
    path = (path or "").strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    if not _local_video(path):
        return JSONResponse(
            {
                "ok": False,
                "error": "The video file is not reachable. Set the Media paths "
                         "on the Settings page.",
            },
            status_code=404,
        )
    try:
        data = await _start_hls_session(
            path, max(0.0, float(start or 0.0)),
            audio_index if audio_index >= 0 else None,
        )
    except JellyfinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        log("Player", "WARN", f"Jellyfin HLS start failed: {exc}")
        return JSONResponse(
            {"ok": False, "error": f"Jellyfin could not start the stream: {exc}"},
            status_code=502,
        )
    return JSONResponse({"ok": True, **data})


@router.get("/api/player/hls/{token}/master.m3u8")
async def player_hls_master(token: str, user: str = Depends(require_login)):
    """Proxy Jellyfin's HLS playlist with every URI pointed back at us."""
    session = _hls_sessions.get(token)
    if not session:
        return Response("Unknown play session.", status_code=404, media_type="text/plain")
    try:
        text, final_url = await _fetch_hls_text(session["url"])
    except JellyfinError as exc:
        return Response(str(exc), status_code=502, media_type="text/plain")
    except Exception as exc:  # noqa: BLE001
        return Response(
            f"Could not load the Jellyfin stream: {exc}",
            status_code=502, media_type="text/plain",
        )
    return Response(
        _rewrite_playlist(text, final_url, token),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.api_route("/api/player/hls/{token}/a/{asset}", methods=["GET", "HEAD"])
async def player_hls_asset(
    request: Request,
    token: str,
    asset: str,
    user: str = Depends(require_login),
):
    """Proxy one HLS playlist, segment or key from Jellyfin."""
    session = _hls_sessions.get(token)
    if not session:
        return Response("Unknown play session.", status_code=404, media_type="text/plain")
    try:
        url = _safe_upstream(_decode_asset(asset))
    except (JellyfinError, ValueError, UnicodeDecodeError):
        return Response("Invalid stream URL.", status_code=400, media_type="text/plain")

    client = get_client()
    http = get_stream_client()
    headers = client.auth_headers()
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    try:
        if request.method == "HEAD":
            resp = await http.head(url, headers=headers)
            try:
                return Response(
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/octet-stream"),
                    headers={"Cache-Control": "no-store"},
                )
            finally:
                await resp.aclose()

        req = http.build_request("GET", url, headers=headers)
        resp = await http.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001
        return Response(
            f"Could not reach Jellyfin: {exc}", status_code=502, media_type="text/plain"
        )

    content_type = resp.headers.get("content-type", "application/octet-stream")
    is_playlist = url.split("?", 1)[0].lower().endswith(".m3u8") or (
        "mpegurl" in content_type.lower()
    )
    if is_playlist:
        try:
            body = (await resp.aread()).decode("utf-8", "replace")
            return Response(
                _rewrite_playlist(body, str(resp.url), token),
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )
        finally:
            await resp.aclose()

    if resp.status_code >= 400:
        try:
            body = await resp.aread()
            return Response(
                body,
                status_code=resp.status_code,
                media_type=content_type,
            )
        finally:
            await resp.aclose()

    forward = {
        key: resp.headers[key]
        for key in ("content-length", "content-range", "accept-ranges")
        if key in resp.headers
    }

    async def body_iter():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=resp.status_code,
        media_type=content_type,
        headers={**forward, "Cache-Control": "no-store"},
    )


@router.post("/api/player/hls/{token}/progress")
async def player_hls_progress(
    token: str,
    user: str = Depends(require_login),
    position: float = Query(0.0),
    paused: bool = Query(False),
):
    """Forward the browser's playback position so Jellyfin throttles correctly."""
    session = _hls_sessions.get(token)
    if not session:
        return JSONResponse({"ok": False, "error": "Unknown play session."}, status_code=404)
    try:
        await get_client().report_playback(
            session["item_id"],
            session["media_source_id"],
            session["play_session_id"],
            position_ticks=int(max(0.0, float(position or 0.0)) * 10_000_000),
            event="progress",
            paused=bool(paused),
        )
    except JellyfinError:
        pass  # progress is best-effort; playback must not stop over it
    return JSONResponse({"ok": True})


@router.post("/api/player/hls/{token}/stop")
async def player_hls_stop(
    token: str,
    user: str = Depends(require_login),
    position: float = Query(0.0),
):
    """Stop a Jellyfin transcode when the player window closes."""
    session = _hls_sessions.pop(token, None)
    if session:
        client = get_client()
        ticks = int(max(0.0, float(position or 0.0)) * 10_000_000)
        try:
            await client.report_playback(
                session["item_id"],
                session["media_source_id"],
                session["play_session_id"],
                position_ticks=ticks,
                event="stopped",
            )
        except JellyfinError:
            pass
        try:
            await client.stop_transcode(session["play_session_id"])
        except JellyfinError:
            pass
    return JSONResponse({"ok": True})
