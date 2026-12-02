"""Low-level ffmpeg rewrites for embedded track edits.

Each rewrite copies every stream (minus the deleted ones) into a temporary file
next to the video, validates the copy, then swaps it into place. The shared
swap, backup and restore rules live in :mod:`app.media_edit`.
"""
from __future__ import annotations

import os
import subprocess
import tempfile

from .media_edit import _commit_media, _recover_previous_swap, _run_ffmpeg_copy


def _remove_track(
    ffmpeg: str,
    local: str,
    index: int,
    set_default: bool,
    ffprobe: str | None = None,
) -> tuple[bool, str]:
    """Rewrite ``local`` without stream ``index``; ``(ok, error)``.

    The copy goes to a temporary file in the same folder and is validated
    before the original is moved aside. A failed swap restores the original.
    """
    recovered = _recover_previous_swap(local, ffprobe)
    if recovered:
        return False, recovered

    folder = os.path.dirname(local)
    suffix = os.path.splitext(local)[1]
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=".jftools-audio-", suffix=suffix, dir=folder
        )
        os.close(fd)
    except OSError as exc:
        return False, f"Could not create a temporary file next to the video: {exc}"

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", local,
        # Everything, then subtract the one stream. Positive mapping would drop
        # attachments, chapters and unknown streams the file may carry.
        "-map", "0", "-map", f"-0:{index}",
        "-c", "copy",
    ]
    if set_default:
        cmd += ["-disposition:a:0", "default"]
    cmd.append(tmp)

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        ok, error = _run_ffmpeg_copy(
            cmd, 7200, ffprobe, tmp, creationflags=creationflags
        )
        if not ok:
            return False, error
        try:
            return _commit_media(tmp, local, ffprobe)
        except Exception as exc:  # noqa: BLE001
            return False, f"could not replace the video: {exc}"
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _rewrite_tracks(
    ffmpeg: str,
    local: str,
    deleted: set[int],
    audio_edits: list[tuple[int, str]],
    subtitle_edits: list[tuple[int, str]],
    ffprobe: str | None = None,
) -> tuple[bool, str]:
    """Rewrite ``local`` deleting streams and applying default dispositions.

    Every stream is mapped, then the deleted ones are subtracted. The copy goes
    to a temporary file in the same folder and is validated before the original
    is moved aside. A failed swap restores the original.
    """
    recovered = _recover_previous_swap(local, ffprobe)
    if recovered:
        return False, recovered

    folder = os.path.dirname(local)
    suffix = os.path.splitext(local)[1]
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=".jftools-internal-", suffix=suffix, dir=folder
        )
        os.close(fd)
    except OSError as exc:
        return False, f"Could not create a temporary file next to the video: {exc}"

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", local,
        # Everything, then subtract the deleted streams. Positive mapping would
        # drop attachments, chapters and unknown streams the file may carry.
        "-map", "0",
    ]
    for index in sorted(deleted):
        cmd += ["-map", f"-0:{index}"]
    cmd += ["-c", "copy"]
    for ordinal, value in audio_edits:
        cmd += [f"-disposition:a:{ordinal}", value]
    for ordinal, value in subtitle_edits:
        cmd += [f"-disposition:s:{ordinal}", value]
    cmd.append(tmp)

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        ok, error = _run_ffmpeg_copy(
            cmd, 7200, ffprobe, tmp, creationflags=creationflags
        )
        if not ok:
            return False, error
        try:
            return _commit_media(tmp, local, ffprobe)
        except Exception as exc:  # noqa: BLE001
            return False, f"could not replace the video: {exc}"
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
