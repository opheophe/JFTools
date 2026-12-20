"""ffprobe/ffmpeg resolution, stream probing and external subtitle files.

Everything here reads the filesystem or runs a bundled tool; none of it keeps
state. The scan store (:mod:`app.scan_store`) and the routes call these helpers.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .languages import language_family
from .subtitle_lang import (
    _SUBTITLE_NOISE_TOKENS,
    _language_from_text,
    _subtitle_label,
    _subtitle_lang_name,
)

# External subtitle file extensions.
SUBTITLE_EXTENSIONS = {
    ".srt", ".ass", ".ssa", ".sub", ".vtt", ".sup", ".idx", ".sbv", ".ttml",
}

# Files below this size (bytes) are placeholders: they never count as a
# usable subtitle, but the Search filter can still list them as "Tiny".
TINY_SUBTITLE_MAX_BYTES = 1024

# ---- ffprobe -----------------------------------------------------------------


def _resolve_tool(env_var: str, name: str) -> str | None:
    """Locate an external binary.

    Resolution order: ``env_var`` -> ``name`` on PATH -> the bundled
    ``Tools/<name>`` (Windows ``.exe`` first) next to the app.
    """
    candidates = []
    env = (os.environ.get(env_var) or "").strip()
    if env:
        candidates.append(env)
    on_path = shutil.which(name)
    if on_path:
        candidates.append(on_path)
    root = Path(__file__).resolve().parent.parent
    for folder in ("Tools", "tools"):
        for suffix in (".exe", ""):
            candidates.append(str(root / folder / f"{name}{suffix}"))
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def resolve_ffprobe() -> str | None:
    """Return a path to a working ffprobe binary, or ``None``."""
    return _resolve_tool("JFTOOLS_FFPROBE", "ffprobe")


def resolve_ffmpeg() -> str | None:
    """Return a path to a working ffmpeg binary, or ``None``."""
    return _resolve_tool("JFTOOLS_FFMPEG", "ffmpeg")


def resolve_ffsubsync() -> str | None:
    """Return a path to ffsubsync (subtitle auto-sync), or ``None``.

    ffsubsync aligns a subtitle to the video's audio waveform; it is what makes
    "Sync" in the subtitle dialog work. Bundled ``Tools/ffsubsync.exe`` or on
    PATH is fine.
    """
    return _resolve_tool("JFTOOLS_FFSUBSYNC", "ffsubsync")

# ---- audio formatting -------------------------------------------------------


# ffprobe's codec names to the short labels people know from their player.
_AUDIO_CODEC_NAMES = {
    "aac": "AAC", "ac3": "AC3", "eac3": "E-AC-3", "dts": "DTS",
    "truehd": "TrueHD", "flac": "FLAC", "opus": "Opus", "mp3": "MP3",
    "vorbis": "Vorbis", "alac": "ALAC", "pcm_s16le": "PCM", "pcm_s24le": "PCM",
    "pcm_s16be": "PCM", "pcm_s24be": "PCM",
}


def _audio_codec_name(codec: str) -> str:
    c = (codec or "").strip().lower()
    if not c:
        return "Unknown"
    return _AUDIO_CODEC_NAMES.get(c) or c.upper()


def _audio_layout(channels, layout) -> str:
    """A compact channel description: ``5.1``, ``stereo``, ``7.1``, ``6ch``."""
    lay = (layout or "").strip().lower()
    if lay in ("mono", "stereo", "5.1", "7.1"):
        return lay
    try:
        n = int(channels)
    except (TypeError, ValueError):
        return lay
    return {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(n, f"{n}ch")


def _audio_line(track: dict) -> str:
    """``English — RiffTrax (Opus stereo)*`` — the star marks the default.

    The container title is the only place many releases put "RiffTrax",
    "Unriffed feature" or "Commentary"; without it two audio tracks can look
    identical in the Search Audio column.
    """
    lang = track.get("lang") or "Unknown"
    title = (track.get("title") or "").strip()
    label = lang
    if title and title.casefold() != lang.casefold():
        # Some files already put the language in the title
        # ("English (RiffTrax)"); do not repeat it as "English — English ...".
        prefix = title.casefold().startswith(lang.casefold())
        boundary = len(title) == len(lang) or (
            prefix and title[len(lang)] in " ([-–—:,/."
        )
        label = title if prefix and boundary else f"{lang} — {title}"
    tech = _audio_codec_name(track.get("codec"))
    layout = _audio_layout(track.get("channels"), track.get("layout"))
    if layout:
        tech += " " + layout
    if tech:
        label += f" ({tech})"
    if track.get("default"):
        label += "*"
    return label


def _refresh_subtitle_track(track: dict) -> dict:
    """Recompute a stored subtitle label from its saved ISO code.

    Entries written before version 4 have no ``code``; the load-time migration
    marks those for a re-probe. Entries with a code get future table fixes for
    free, without another ffprobe.
    """
    code = (track.get("code") or "").strip()
    if not code:
        return track
    lang, name = _subtitle_label(code, track.get("title") or "")
    if lang == track.get("lang") and name == track.get("name"):
        return track
    return {**track, "lang": lang, "name": name}


def _refresh_audio_track(track: dict) -> dict:
    """Recompute a stored audio label from its saved code and title."""
    code = (track.get("code") or "").strip()
    lang = _subtitle_lang_name(code)
    if lang == "Unknown" and track.get("title"):
        lang = _language_from_text(track["title"]) or "Unknown"
    refreshed = {**track, "lang": lang}
    refreshed["name"] = _audio_line(refreshed)
    family = language_family(lang)
    if (
        lang == track.get("lang")
        and refreshed["name"] == track.get("name")
        and family == track.get("family")
    ):
        return track
    refreshed["family"] = family
    return refreshed

# ---- ffprobe -----------------------------------------------------------------


def _probe_streams(
    ffprobe: str, video_path: str
) -> tuple[list[dict], list[dict], float, str | None]:
    """Probe one file once for its subtitle and audio streams.

    Returns ``(subtitles, audio, duration, error)``. Both lists carry the
    absolute ffprobe stream index, which is what the player and the audio
    delete use to address exactly one stream.
    """
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries",
        "stream=index,codec_type,codec_name,channels,channel_layout"
        ":stream_tags=language,title"
        # Every disposition flag, not just forced/default: the Internal track
        # editor re-applies the original flags when it changes the default, so
        # setting a default must not clear commentary/dub/etc.
        ":stream_disposition:format=duration",
        "-of", "json",
        video_path,
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace", creationflags=creationflags,
        )
    except Exception as exc:  # noqa: BLE001
        return [], [], 0.0, f"ffprobe error: {exc}"
    if result.returncode != 0:
        return [], [], 0.0, f"ffprobe exit {result.returncode}: {(result.stderr or '').strip()}"
    try:
        data = json.loads(result.stdout)
    except Exception as exc:  # noqa: BLE001
        return [], [], 0.0, f"ffprobe JSON parse failed: {exc}"

    internal = []
    audio = []
    for s in data.get("streams") or []:
        kind = s.get("codec_type")
        tags = s.get("tags") or {}
        disposition = s.get("disposition") or {}
        if kind == "subtitle":
            code = (tags.get("language") or "").strip().lower()
            title = (tags.get("title") or "").strip()
            lang, name = _subtitle_label(code, title)
            forced = bool(disposition.get("forced")) or "forced" in title.lower()
            internal.append({
                # The absolute stream index, so the player can map this track
                # exactly (``-map 0:<index>``) when it extracts it to WebVTT.
                "index": s.get("index"),
                "lang": lang,
                "name": name,
                "code": code,
                "title": title,
                "forced": forced,
                "default": bool(disposition.get("default")),
                "codec": s.get("codec_name") or "",
                # Kept for the Internal editor's rewrite; the scan store drops
                # it because only the flags themselves are needed there.
                "disposition": disposition,
            })
        elif kind == "audio":
            code = (tags.get("language") or "").strip().lower()
            title = (tags.get("title") or "").strip()
            lang = _subtitle_lang_name(code)
            if lang == "Unknown" and title:
                lang = _language_from_text(title) or "Unknown"
            track = {
                "index": s.get("index"),
                "lang": lang,
                "family": language_family(lang),
                "code": code,
                "title": title,
                "codec": s.get("codec_name") or "",
                "channels": s.get("channels"),
                "layout": s.get("channel_layout") or "",
                "default": bool(disposition.get("default")),
                "commentary": "commentary" in title.lower(),
                "disposition": disposition,
            }
            track["name"] = _audio_line(track)
            audio.append(track)

    duration = 0.0
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return internal, audio, duration, None


def _probe_subtitles(ffprobe: str, video_path: str) -> tuple[list[dict], float, str | None]:
    """Subtitle-only view of :func:`_probe_streams` (used by the player)."""
    internal, _audio, duration, err = _probe_streams(ffprobe, video_path)
    return internal, duration, err


def _list_dir(folder: Path) -> list[os.DirEntry] | None:
    """Directory entries, or ``None`` when the folder cannot be listed.

    ``None`` and ``[]`` mean different things to the change check: an empty
    folder really has no subtitles, an unreachable one says nothing at all.
    """
    try:
        with os.scandir(folder) as it:
            return list(it)
    except OSError:
        return None


def _external_subtitles_in(children: list[os.DirEntry], stem: str) -> list[dict]:
    """External subtitle files for ``stem`` among already-listed ``children``.

    Split out from :func:`_external_subtitles` so a caller checking many videos
    that share a folder lists that folder once instead of once per video.
    """
    if not stem:
        return []
    stem_lower = stem.lower()
    entries: list[dict] = []
    for f in children:
        try:
            if not f.is_file() or Path(f.name).suffix.lower() not in SUBTITLE_EXTENSIONS:
                continue
        except OSError:
            continue
        name = f.name.lower()
        if not name.startswith(stem_lower):
            continue
        rest = name[len(stem_lower):]
        if rest and not rest.startswith("."):
            continue
        tokens = [t for t in rest.split(".") if t]
        if tokens and ("." + tokens[-1]) in SUBTITLE_EXTENSIONS:
            tokens = tokens[:-1]
        is_ai = any(t.endswith("_ai") for t in tokens)
        forced = "forced" in tokens
        lang = "Unknown"
        for t in reversed(tokens):
            base = t[:-3] if t.endswith("_ai") else t
            if base in _SUBTITLE_NOISE_TOKENS:
                continue
            lang = _subtitle_lang_name(base)
            break
        # A filename like "Movie.Norsk.Bokmål.srt" has its language in plain
        # words the tag list does not know; let the title parser read it.
        if lang == "Unknown" and tokens:
            lang = _language_from_text(" ".join(tokens)) or "Unknown"
        try:
            tiny = f.stat().st_size < TINY_SUBTITLE_MAX_BYTES
        except OSError:
            # Gone between the listing and the stat: treat it as absent rather
            # than failing the whole scan.
            continue
        entries.append({"file": f.name, "lang": lang, "forced": forced, "ai": is_ai, "tiny": tiny})
    return entries


def _external_subtitles(movie_path: str) -> list[dict]:
    """External subtitle files next to ``movie_path`` (same base name)."""
    p = Path(movie_path)
    if not p.stem:
        return []
    children = _list_dir(p.parent)
    if children is None:
        return []
    return _external_subtitles_in(children, p.stem)


def _external_signature(external: list[dict] | None) -> list[tuple]:
    """Order-independent summary of an external subtitle list.

    Only what the scan stores is compared, so a re-listing that returns the
    same files in another order is not a change.
    """
    return sorted(
        (
            str(e.get("file") or ""),
            str(e.get("lang") or ""),
            bool(e.get("forced")),
            bool(e.get("ai")),
            bool(e.get("tiny")),
        )
        for e in (external or [])
    )


def _display_lines(internal: list[dict], external: list[dict]) -> list[str]:
    lines = []
    for t in internal:
        name = t.get("name") or t.get("lang") or "Unknown"
        line = name + (" (Forced)" if t.get("forced") else "")
        lines.append(line)
    for e in external:
        star = "*" if e.get("tiny") else ""
        fmark = " (Forced)" if e.get("forced") else ""
        amark = " (AI)" if e.get("ai") else ""
        lines.append(f"{e['lang']}{star}{fmark}{amark} (Ext)")
    return lines
