"""The player cache: browser copies, audio conversions and their retention.

The player writes a browser-friendly MP4 or a small AAC track next to nothing in
the library: both live under ``data/play_cache``. These helpers name the cache
files, prune them, and run the ffmpeg job that produces them.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import time
from pathlib import Path

from .config import config
from .logs import log
from .player_media import _hms_to_seconds, _local_video, _no_window
from .subtitles import _probe_subtitles, resolve_ffprobe

# Player cache (browser copies + converted audio) retention. These are the
# defaults; the Settings page overrides them per install.
PLAY_CACHE_MAX_BYTES = 5 * 1024**3
PLAY_CACHE_MAX_AGE = 7 * 24 * 3600
PREPARE_TIMEOUT = 2 * 3600

# One remux job at a time, polled by the player page.
_prepare: dict = {"status": "idle", "path": "", "percent": 0, "error": None}
_prepare_task: asyncio.Task | None = None

def _play_cache_dir() -> Path:
    return config.data_dir / "play_cache"


def _cache_file(path: str, local: str) -> Path:
    try:
        st = os.stat(local)
        seed = f"{os.path.normcase(os.path.abspath(local))}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        seed = path
    key = hashlib.sha1(seed.encode("utf-8", "replace")).hexdigest()[:20]
    return _play_cache_dir() / f"{key}.mp4"


def _companion_file(path: str, local: str, stream: int = 0) -> Path:
    """The cached audio-only conversion for one audio stream of ``path``.

    Stream 0 keeps the original ``<key>.m4a`` name; the other tracks get
    ``<key>.a1.m4a`` and so on, so switching languages reuses each conversion.
    """
    base = _cache_file(path, local).with_suffix("")
    if int(stream or 0) <= 0:
        return base.with_suffix(".m4a")
    return base.with_name(f"{base.name}.a{int(stream)}.m4a")


def _prepared_file(path: str) -> str | None:
    """The cached browser copy for ``path``, if one has already been made."""
    local = _local_video(path)
    if not local:
        return None
    dest = _cache_file(path, local)
    return str(dest) if dest.is_file() else None


def _prepared_audio(path: str, stream: int = 0) -> str | None:
    """The cached audio-only conversion for one audio stream, if one exists."""
    local = _local_video(path)
    if not local:
        return None
    dest = _companion_file(path, local, stream)
    return str(dest) if dest.is_file() else None


def _cache_limits() -> tuple[int, int]:
    """The play-cache retention as ``(max age in seconds, max total bytes)``.

    The Settings page can override the module defaults; a bogus stored value
    falls back to them.
    """
    try:
        days = max(0, int(config.settings.play_cache_keep_days))
    except (TypeError, ValueError):
        days = PLAY_CACHE_MAX_AGE // (24 * 3600)
    try:
        gb = max(0, int(config.settings.play_cache_max_gb))
    except (TypeError, ValueError):
        gb = PLAY_CACHE_MAX_BYTES // 1024**3
    return days * 24 * 3600, gb * 1024**3


def prune_play_cache() -> None:
    """Drop stale player-cache files: older than the configured age, then
    oldest-first over the configured size cap.

    The newest file always stays, even when it alone is over the cap: the video
    stream is copied, so a feature film's copy is nearly as large as the film,
    and deleting the copy just made would remux it again on every play.
    """
    max_age, max_bytes = _cache_limits()
    folder = _play_cache_dir()
    if not folder.is_dir():
        return
    now = time.time()
    files: list[tuple[float, int, Path]] = []
    for f in list(folder.glob("*.mp4")) + list(folder.glob("*.m4a")):
        try:
            st = f.stat()
        except OSError:
            continue
        if now - st.st_mtime > max_age:
            try:
                f.unlink()
            except OSError:
                pass
            continue
        files.append((st.st_mtime, st.st_size, f))
    total = sum(size for _m, size, _f in files)
    for _m, size, f in sorted(files)[:-1]:
        if total <= max_bytes:
            break
        try:
            f.unlink()
            total -= size
        except OSError:
            pass
    for part in list(folder.glob("*.part.mp4")) + list(folder.glob("*.part.m4a")):
        try:
            if now - part.stat().st_mtime > 3600:
                part.unlink()
        except OSError:
            pass


async def _duration_for(path: str, local: str) -> float:
    """Total runtime, from the scan store when it has it, else a quick ffprobe."""
    from .subtitles import _state as sub_state

    stored = ((sub_state.get("files") or {}).get(path) or {}).get("duration") or 0
    if stored:
        return float(stored)
    ffprobe = resolve_ffprobe()
    if not ffprobe:
        return 0.0
    _tracks, duration, _err = await asyncio.to_thread(_probe_subtitles, ffprobe, local)
    return float(duration or 0.0)


def _run_ffmpeg_with_progress(cmd: list[str], duration: float) -> tuple[int, str]:
    """Run ffmpeg, keeping ``_prepare["percent"]`` up to date. Returns (code, stderr)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_no_window(),
    )
    tail = ""
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key == "out_time" and duration > 0:
                seconds = _hms_to_seconds(value)
                percent = int(max(0.0, min(99.0, seconds / duration * 100)))
                _prepare["percent"] = percent
            elif key == "progress" and value.strip() == "end":
                _prepare["percent"] = 99
        tail = (proc.stderr.read() if proc.stderr else "") or ""
    finally:
        code = proc.wait()
    return code, tail


async def _run_prepare(
    ffmpeg: str, path: str, local: str, kind: str, stream: int = 0
) -> None:
    """Prepare a playback aid, then swap it into the cache.

    ``kind`` is ``"audio"`` (a fast audio-only AAC conversion the player pairs
    with the original video when its audio cannot be decoded) or ``"copy"`` (a
    full remux into a browser-friendly MP4, for files whose video itself will
    not play). ``stream`` is the zero-based audio ordinal converted for
    ``kind="audio"``, so each language can be cached separately.
    """
    stream = max(0, int(stream or 0))
    dest = (
        _cache_file(path, local)
        if kind == "copy"
        else _companion_file(path, local, stream)
    )
    tmp = dest.with_name(f"{dest.stem}.part{dest.suffix}")
    what = "browser copy" if kind == "copy" else "audio conversion"
    try:
        prune_play_cache()
        dest.parent.mkdir(parents=True, exist_ok=True)
        if tmp.is_file():
            tmp.unlink()
        duration = await _duration_for(path, local)
        if kind == "audio":
            cmd = [
                ffmpeg, "-v", "error", "-y",
                "-i", local,
                "-map", f"0:a:{stream}?",
                "-vn",
                "-c:a", "aac", "-b:a", "192k",
                "-progress", "pipe:1", "-nostats",
                str(tmp),
            ]
            what = "audio conversion"
        else:
            cmd = [
                ffmpeg, "-v", "error", "-y",
                "-i", local,
                "-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-sn", "-dn",
                "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats",
                str(tmp),
            ]
            what = "browser copy"
        log("Player", "INFO", f"Making a {what} of {os.path.basename(local)}")
        code, tail = await asyncio.to_thread(
            _run_ffmpeg_with_progress, cmd, duration
        )
        if code != 0 or not tmp.is_file():
            detail = (tail or "").strip().splitlines()
            _prepare.update({
                "status": "error",
                "percent": 0,
                "error": "ffmpeg could not convert this file"
                         + (f": {detail[-1][:200]}" if detail else "."),
            })
            log("Player", "WARN", f"{what} failed for {os.path.basename(local)}")
            return
        os.replace(tmp, dest)
        _prepare.update({"status": "done", "percent": 100, "error": None})
        log("Player", "INFO", f"{what} ready: {dest.name}")
    except Exception as exc:  # noqa: BLE001
        _prepare.update({
            "status": "error", "percent": 0,
            "error": f"Could not make the {what}: {exc}",
        })
    finally:
        try:
            if tmp.is_file():
                tmp.unlink()
        except OSError:
            pass
