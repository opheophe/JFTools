"""Player media helpers: paths, subtitle conversion and stream probes.

These are the read-only building blocks the player routes use to turn a library
path into something a browser can play: resolving a file inside the media
roots, converting subtitle tracks to WebVTT, and probing the first audio and
video streams. Nothing here writes to the library.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .files import _resolve, browser_roots
from .media_probe import _probe_streams
from .subtitles import _external_subtitles, resolve_ffmpeg, resolve_ffprobe

# Subtitle codecs that are bitmaps rather than text: a browser can't render
# them, so the player can list them but not show them.
IMAGE_SUB_CODECS = {
    "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext",
}

# Containers the browser should be told about; ``mimetypes`` misses most of them.
VIDEO_TYPES = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".ogv": "video/ogg",
}

# External subtitle formats ffmpeg can turn into text for the browser.
CONVERTIBLE_SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".sbv", ".ttml"}

# Audio codecs no browser can decode, on any platform. A file whose audio is one
# of these plays with picture and no sound at all, and the video element never
# fires an error for it, so those files need a browser copy.
#
# Dolby AC-3 and E-AC-3 are deliberately not here: some browsers decode them
# through the operating system and some do not, so the page waits to see whether
# audio is really being decoded before remuxing one (see play.js). Neither are
# AAC and the open codecs, which every browser plays.
UNPLAYABLE_AUDIO = {"dts", "truehd", "mlp"}

# First-audio-stream probe, keyed like the play cache: path|size|mtime.
_AUDIO_CACHE: dict[tuple[str, int, int], dict] = {}
_AUDIO_CACHE_MAX = 64

# Every audio stream of a file, for the player's language selector.
_AUDIO_TRACKS_CACHE: dict[tuple[str, int, int], list[dict]] = {}
_AUDIO_TRACKS_CACHE_MAX = 64

# Converted WebVTT text, keyed by (path, track, mtime). Tiny: a subtitle file is
# a few hundred kilobytes at most.
_SUB_CACHE: dict[tuple[str, str, float], str] = {}
_SUB_CACHE_MAX = 24

# Codec of an external subtitle file, keyed by (path, mtime, demuxer). Probing
# is quick but the player lists tracks often, so keep the last few.
_EXT_CODEC_CACHE: dict[tuple[str, float, tuple], str] = {}
_EXT_CODEC_CACHE_MAX = 64

# First-video-stream probe, keyed like the audio probe.
_VIDEO_CACHE: dict[tuple[str, int, int], dict] = {}
_VIDEO_CACHE_MAX = 64

class SubError(Exception):
    """A subtitle track that can't be shown in a browser."""


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _local_video(path: str) -> str | None:
    """Canonical local path of a library video inside the media roots."""
    raw = (path or "").strip()
    if not raw:
        return None
    target = _resolve(raw, browser_roots())
    if not target or not os.path.isfile(target):
        return None
    return target


def _video_media_type(local: str) -> str:
    ext = Path(local).suffix.lower()
    if ext in VIDEO_TYPES:
        return VIDEO_TYPES[ext]
    return mimetypes.guess_type(local)[0] or "application/octet-stream"


def _parse_spec(spec: str) -> tuple[str, str]:
    kind, _, key = (spec or "").partition(":")
    return kind.strip().lower(), key.strip()


def _internal_spec(track: dict, ordinal: int) -> str:
    """Track spec for an embedded stream.

    ``internal:<n>`` is ffprobe's absolute stream index; ``sub:<n>`` (used when
    an older scan store has no index yet) is the n-th subtitle stream.
    """
    index = track.get("index")
    if isinstance(index, int):
        return f"internal:{index}"
    return f"sub:{ordinal}"


def _read_text(path: str) -> str:
    """Decode a subtitle file, falling back through the usual encodings."""
    with open(path, "rb") as fh:
        raw = fh.read()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


# An SRT timestamp: hours are optional, the millisecond separator may be a dot.
_SRT_TIME = re.compile(
    r"(?:(?P<h>\d{1,3}):)?(?P<m>\d{1,2}):(?P<s>\d{2})[,.](?P<ms>\d{1,3})"
)


def _vtt_time(match: "re.Match[str]") -> str:
    """One SRT timestamp as WebVTT wants it: always ``HH:MM:SS.mmm``."""
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m"))
    seconds = int(match.group("s"))
    millis = match.group("ms")
    if len(millis) == 1:
        millis += "00"
    elif len(millis) == 2:
        millis += "0"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis}"


def srt_to_vtt(text: str) -> str:
    """Convert SubRip text to WebVTT (same cues, WebVTT header and timestamps)."""
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        if "-->" in line:
            line = _SRT_TIME.sub(_vtt_time, line)
        lines.append(line)
    body = "\n".join(lines).strip("\n")
    return f"WEBVTT\n\n{body}\n"


def _hms_to_seconds(value: str) -> float:
    parts = (value or "").strip().split(":")
    if not parts:
        return 0.0
    try:
        total = 0.0
        for part in parts:
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0.0


def _ttl_cache_put(key: tuple[str, str, float], value: str) -> None:
    if len(_SUB_CACHE) >= _SUB_CACHE_MAX:
        for old in list(_SUB_CACHE)[: _SUB_CACHE_MAX // 2]:
            _SUB_CACHE.pop(old, None)
    _SUB_CACHE[key] = value


# ---- subtitle conversion -----------------------------------------------------


def _ffmpeg_to_vtt(args: list[str]) -> str:
    """Run ffmpeg with ``args`` and return the WebVTT it writes.

    ffmpeg's WebVTT muxer needs a seekable output, so this writes a temp file
    rather than piping to stdout.
    """
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        raise SubError("ffmpeg is not available, so this subtitle can't be converted.")
    tmpdir = tempfile.mkdtemp(prefix="jftools-sub-")
    out = os.path.join(tmpdir, "out.vtt")
    try:
        cmd = [ffmpeg, "-v", "error", "-y", *args, "-f", "webvtt", out]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180,
                encoding="utf-8", errors="replace", creationflags=_no_window(),
            )
        except Exception as exc:  # noqa: BLE001
            raise SubError(f"Subtitle conversion failed: {exc}") from exc
        if result.returncode != 0 or not os.path.isfile(out):
            detail = (result.stderr or "").strip().splitlines()
            raise SubError(
                "This subtitle could not be converted for the browser"
                + (f": {detail[-1][:200]}" if detail else ".")
            )
        text = _read_text(out)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if "-->" not in text:
        raise SubError(
            "This track holds image-based subtitles (PGS/DVD), which a browser "
            "can't display."
        )
    return text


def _vtt_external(local: str, filename: str) -> str:
    """WebVTT for one external subtitle file next to ``local``."""
    folder = os.path.dirname(local)
    known = {e["file"] for e in _external_subtitles(local)}
    if filename not in known:
        raise SubError("No such subtitle file for this video.")
    full = os.path.join(folder, filename)
    ext = Path(filename).suffix.lower()
    if ext == ".vtt":
        text = _read_text(full)
        return text if "WEBVTT" in text[:64].upper() else srt_to_vtt(text)
    if ext == ".srt":
        return srt_to_vtt(_read_text(full))
    if ext == ".sub":
        # A .sub can be a VobSub image stream or a text MicroDVD/SubViewer
        # file; probe it rather than letting ffmpeg print a cryptic error.
        codec = _probe_sub_codec(full)
        if codec in IMAGE_SUB_CODECS:
            raise SubError(
                "This track holds image-based subtitles (PGS/DVD), which a "
                "browser can't display."
            )
        if codec in ("microdvd", "subviewer"):
            return _ffmpeg_to_vtt(["-f", codec, "-i", full])
    if ext in CONVERTIBLE_SUBTITLE_EXTENSIONS:
        return _ffmpeg_to_vtt(["-i", full])
    raise SubError(f"{ext or 'This'} subtitles can't be shown in a browser.")


def _probe_codec_with(full: str, extra: list[str] | None = None) -> str:
    """The codec of an external subtitle file from one ffprobe call.

    ``extra`` are extra ffprobe arguments (e.g. ``["-f", "microdvd"]`` for the
    text formats whose extension ffprobe cannot trust). Returns "" when the
    probe fails.
    """
    try:
        st = os.stat(full)
        key = (os.path.normcase(os.path.abspath(full)), st.st_mtime, tuple(extra or []))
    except OSError:
        key = (os.path.normcase(os.path.abspath(full)), 0.0, tuple(extra or []))
    if key in _EXT_CODEC_CACHE:
        return _EXT_CODEC_CACHE[key]
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        return ""
    cmd = [
        ffprobe, "-v", "error", *(extra or []),
        "-show_entries", "stream=codec_name",
        "-of", "json", full,
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace", creationflags=_no_window(),
        )
    except Exception:  # noqa: BLE001
        return ""
    codec = ""
    if result.returncode == 0:
        try:
            streams = json.loads(result.stdout or "{}").get("streams") or []
        except (TypeError, ValueError):
            streams = []
        if streams:
            codec = (streams[0].get("codec_name") or "").lower()
    if len(_EXT_CODEC_CACHE) >= _EXT_CODEC_CACHE_MAX:
        _EXT_CODEC_CACHE.clear()
    _EXT_CODEC_CACHE[key] = codec
    return codec


def _probe_sub_codec(full: str) -> str:
    """The codec of an external subtitle file, or "" when it can't be decided.

    ffprobe sniffs most files by content, but not every text format whose
    extension it cannot trust, so MicroDVD and SubViewer each get one probe
    with their demuxer forced.
    """
    codec = _probe_codec_with(full)
    if codec:
        return codec
    for demuxer in ("microdvd", "subviewer"):
        codec = _probe_codec_with(full, ["-f", demuxer])
        if codec:
            return codec
    return ""


def _vtt_embedded(local: str, kind: str, key: str) -> str:
    """WebVTT for one embedded subtitle stream of ``local``."""
    try:
        number = int(key)
    except (TypeError, ValueError):
        raise SubError("Unknown subtitle track.") from None
    map_arg = f"0:{number}" if kind == "internal" else f"0:s:{number}"
    return _ffmpeg_to_vtt(["-i", local, "-map", map_arg])


# ---- audio probe -------------------------------------------------------------


def _audio_key(local: str) -> tuple[str, int, int]:
    """Cache key for an audio probe: it changes when the file does."""
    try:
        st = os.stat(local)
        return (os.path.normcase(os.path.abspath(local)), st.st_size, int(st.st_mtime))
    except OSError:
        return (os.path.normcase(os.path.abspath(local)), 0, 0)


def _audio_from_probe(payload: str) -> dict:
    """First audio stream of an ffprobe JSON payload: ``{}`` when there is none."""
    try:
        data = json.loads(payload or "{}")
    except (TypeError, ValueError):
        return {}
    streams = data.get("streams") or []
    if not streams:
        return {}
    stream = streams[0] or {}
    return {
        "codec": (stream.get("codec_name") or "").lower(),
        "channels": stream.get("channels") or 0,
        "layout": stream.get("channel_layout") or "",
    }


def _probe_audio(ffprobe: str, local: str) -> dict | None:
    """Read the first audio stream of ``local``; None when ffprobe can't."""
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_name,channels,channel_layout",
                "-of", "json", local,
            ],
            capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace", creationflags=_no_window(),
        )
    except Exception:  # noqa: BLE001
        return None
    if result.returncode != 0:
        return None
    return _audio_from_probe(result.stdout)


def _audio_info(local: str) -> dict | None:
    """First audio stream of a library file: None unprobed, {} when it has none."""
    key = _audio_key(local)
    if key in _AUDIO_CACHE:
        return _AUDIO_CACHE[key]
    # The player lists every audio stream on the same page load, so reuse that
    # probe when it has already run instead of calling ffprobe twice.
    tracks = _AUDIO_TRACKS_CACHE.get(key)
    if tracks is not None:
        info = _audio_summary(tracks[0]) if tracks else {}
        _AUDIO_CACHE[key] = info
        return info
    ffprobe = resolve_ffprobe()
    info = _probe_audio(ffprobe, local) if ffprobe else None
    if info is None:
        return None  # don't remember a failed probe
    if len(_AUDIO_CACHE) >= _AUDIO_CACHE_MAX:
        _AUDIO_CACHE.clear()
    _AUDIO_CACHE[key] = info
    return info


def _audio_summary(track: dict) -> dict:
    """The subset :func:`audio_copy_reason` and the page need for one stream."""
    return {
        "codec": (track.get("codec") or "").lower(),
        "channels": track.get("channels") or 0,
        "layout": track.get("layout") or "",
    }


def _audio_tracks(local: str) -> list[dict] | None:
    """Every audio stream of ``local`` in container order.

    Returns ``None`` when ffprobe is missing or fails (the caller cannot tell an
    unreadable file from a file with no audio), and ``[]`` for a silent file.
    Each track carries its zero-based ``ordinal`` (what ffmpeg selects with
    ``-map 0:a:N``) and its absolute container ``index`` (what Jellyfin uses for
    ``AudioStreamIndex``).
    """
    key = _audio_key(local)
    if key in _AUDIO_TRACKS_CACHE:
        return _AUDIO_TRACKS_CACHE[key]
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        return None
    try:
        _subtitles, audio, _duration, error = _probe_streams(ffprobe, local)
    except Exception:  # noqa: BLE001
        return None
    if error:
        return None
    tracks: list[dict] = []
    for ordinal, track in enumerate(audio):
        tracks.append({
            **track,
            "ordinal": ordinal,
            "copy_reason": audio_copy_reason(track),
        })
    if len(_AUDIO_TRACKS_CACHE) >= _AUDIO_TRACKS_CACHE_MAX:
        _AUDIO_TRACKS_CACHE.clear()
    _AUDIO_TRACKS_CACHE[key] = tracks
    return tracks


def audio_copy_reason(audio: dict | None) -> str:
    """Why a browser certainly can't decode this audio, or "" when unsure.

    A video element asked to play DTS or TrueHD gives picture and silence with
    no error event, which looks exactly like a muted system — so the player has
    to know before it starts that those files need a browser copy. Everything
    else gets a chance to play; the page watches whether audio actually comes
    out and asks for a copy if it does not.
    """
    codec = ((audio or {}).get("codec") or "").lower()
    if codec not in UNPLAYABLE_AUDIO:
        return ""
    names = {"truehd": "TrueHD", "mlp": "MLP"}
    return f"{names.get(codec, codec.upper())} audio"


# ---- video probe -------------------------------------------------------------


def _video_key(local: str) -> tuple[str, int, int]:
    """Cache key for a video probe: it changes when the file does."""
    try:
        st = os.stat(local)
        return (os.path.normcase(os.path.abspath(local)), st.st_size, int(st.st_mtime))
    except OSError:
        return (os.path.normcase(os.path.abspath(local)), 0, 0)


def _probe_video(ffprobe: str, local: str) -> dict | None:
    """First video stream plus the container of ``local``; None when unprobed."""
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,width,height:format=format_name",
                "-of", "json", local,
            ],
            capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace", creationflags=_no_window(),
        )
    except Exception:  # noqa: BLE001
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or "{}")
    except (TypeError, ValueError):
        return None
    streams = data.get("streams") or []
    if not streams:
        return {}
    stream = streams[0] or {}
    container = ((data.get("format") or {}).get("format_name") or "").lower()
    return {
        "codec": (stream.get("codec_name") or "").lower(),
        "width": stream.get("width") or 0,
        "height": stream.get("height") or 0,
        "container": container,
    }


def _video_info(local: str) -> dict | None:
    """First video stream of a library file: None unprobed, {} when it has none."""
    key = _video_key(local)
    if key in _VIDEO_CACHE:
        return _VIDEO_CACHE[key]
    ffprobe = resolve_ffprobe()
    info = _probe_video(ffprobe, local) if ffprobe else None
    if info is None:
        return None  # don't remember a failed probe
    if len(_VIDEO_CACHE) >= _VIDEO_CACHE_MAX:
        _VIDEO_CACHE.clear()
    _VIDEO_CACHE[key] = info
    return info
