"""Shared media rewrite and swap helpers.

The audio editor, remux and the internal-track editor all write a new file next
to the original, validate it, then swap it into place. Keeping the retry,
backup, validation and restore rules in one module means a failed edit can never
leave a damaged video behind, whichever feature started it.

The helpers are synchronous: callers run them in a worker thread.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import shutil
import stat
import subprocess
import time

from .logs import log
from .media_probe import _probe_streams

# One rewrite at a time per file: two edits racing would each copy the old file
# and the second replace would undo the first.
_delete_locks: dict[str, asyncio.Lock] = {}

# ---- committing the rewritten file ------------------------------------------

# Renaming over an existing file is the step that fails on shares when a
# player, scanner or network client still has the old file open. Retry those
# errors briefly, then give up without touching the original.
_RENAME_RETRY_DELAYS = (0.3, 0.7, 1.5)


def _is_transient_lock(exc: OSError) -> bool:
    """True for errors that commonly mean "another process has the file"."""
    if exc.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
        getattr(errno, "ETXTBSY", errno.EBUSY),
    ):
        return True
    # Windows reports sharing violations as 32/33 rather than errno values.
    return getattr(exc, "winerror", None) in (5, 32, 33)


def _retry_rename(src: str, dst: str) -> None:
    """``os.rename`` with a short retry window for transient file locks."""
    last: OSError | None = None
    for delay in (*_RENAME_RETRY_DELAYS, None):
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            last = exc
            if not _is_transient_lock(exc) or delay is None:
                raise
            time.sleep(delay)
    if last is not None:  # pragma: no cover - the loop always returns or raises
        raise last


def _swap_error(
    action: str,
    exc: OSError,
    *,
    restored: bool = False,
    backup: str | None = None,
) -> str:
    if _is_transient_lock(exc):
        text = (
            "The video is in use by another program or the network share is "
            "blocking changes. Close the player, Jellyfin scan or network "
            "folder showing it and retry."
        )
    else:
        text = f"Could not {action}."
    if restored:
        text += " The original was restored."
    elif backup:
        text += f" The original is preserved at {backup}."
    else:
        text += " The original was left unchanged."
    return f"{text} ({exc})"


def _file_key(local: str) -> str:
    """A short, stable key so a backup can be found after a crash."""
    value = os.path.normcase(os.path.abspath(local)).encode("utf-8", "replace")
    return hashlib.sha1(value).hexdigest()[:12]


def _backup_path(local: str) -> str:
    folder, name = os.path.split(local)
    suffix = os.path.splitext(name)[1]
    return os.path.join(folder, f".jftools-original-{_file_key(local)}{suffix}")


def _failed_path(local: str) -> str:
    folder, name = os.path.split(local)
    suffix = os.path.splitext(name)[1]
    stamp = time.time_ns()
    return os.path.join(folder, f".jftools-failed-{_file_key(local)}-{stamp}{suffix}")


def _validate_media(ffprobe: str | None, path: str) -> str | None:
    """Return an error when ``path`` is missing, empty or unreadable."""
    try:
        info = os.stat(path)
    except OSError as exc:
        return f"the new file is missing ({exc})"
    if not stat.S_ISREG(info.st_mode):
        return "the new file is not a regular file."
    if info.st_size <= 0:
        return "the new file is empty."
    if not ffprobe:
        return None
    subtitles, audio, duration, error = _probe_streams(ffprobe, path)
    if error:
        return f"ffprobe could not read it: {error}"
    if not subtitles and not audio and duration <= 0:
        return "ffprobe found no playable streams."
    return None


# The copy is written to a temporary file on the same share as the media. Some
# network mounts return a spurious error when the finished output is closed
# ("Error closing file: Bad address") even though ffmpeg already wrote the
# trailer. If the temp file probes cleanly, keep it; otherwise retry the copy
# before reporting a failure the next attempt would not repeat.
_FFMPEG_RETRY_DELAYS = (0.5, 1.5)
_TRANSIENT_FFMPEG_ERRORS = (
    "error closing file",
    "bad address",
    "input/output error",
    "stale file handle",
    "resource temporarily unavailable",
    "device or resource busy",
    "transport endpoint is not connected",
    "connection reset",
    "connection timed out",
    "broken pipe",
)


def _transient_ffmpeg_error(text: str) -> bool:
    lower = (text or "").lower()
    return any(marker in lower for marker in _TRANSIENT_FFMPEG_ERRORS)


def _run_ffmpeg_copy(
    cmd: list[str],
    timeout: float,
    ffprobe: str | None,
    tmp: str,
    *,
    creationflags: int = 0,
) -> tuple[bool, str]:
    """Run an ffmpeg copy, tolerating transient errors on the output file.

    A share can fail the final close after the copy is complete. When the temp
    file probes cleanly the copy is kept; a genuinely incomplete file is retried
    a couple of times before the error is returned.
    """
    last = ""
    for delay in (*_FFMPEG_RETRY_DELAYS, None):
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, creationflags=creationflags,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"ffmpeg error: {exc}"
        if result.returncode == 0:
            return True, ""
        lines = (result.stderr or "").strip().splitlines()
        last = lines[-1] if lines else f"ffmpeg exit {result.returncode}"
        if not _transient_ffmpeg_error(last):
            return False, last
        # Only trust a completed copy when ffprobe can actually read it; a
        # size check alone would accept a truncated file.
        if ffprobe and _validate_media(ffprobe, tmp) is None:
            log(
                "Search",
                "INFO",
                f"ffmpeg reported a transient output error but the copy is "
                f"valid; continuing ({last})",
            )
            return True, ""
        if delay is None:
            return False, last
        log(
            "Search",
            "INFO",
            f"ffmpeg hit a transient output error; retrying ({last})",
        )
        time.sleep(delay)
    return False, last


def _copy_media_metadata(src: str, dst: str) -> None:
    """Keep the replacement's mode, owner and timestamps like the original."""
    try:
        info = os.stat(src)
    except OSError:
        return
    if hasattr(os, "chown"):
        try:
            os.chown(dst, info.st_uid, info.st_gid)
        except OSError as exc:
            # A non-root process cannot change the owner, but it can often
            # still keep the original group so Jellyfin can read the file.
            try:
                os.chown(dst, -1, info.st_gid)
            except OSError:
                if info.st_uid != os.geteuid():
                    log(
                        "Search",
                        "WARN",
                        f"Could not preserve the owner of {os.path.basename(dst)}: {exc}",
                    )
    try:
        os.chmod(dst, stat.S_IMODE(info.st_mode))
    except OSError:
        pass
    try:
        os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError:
        pass
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass


def _restore_original(
    backup: str, local: str, tmp: str | None = None
) -> tuple[bool, str]:
    """Put ``backup`` back at ``local``, moving any bad replacement aside."""
    side = None
    if os.path.lexists(local):
        side = tmp if tmp and not os.path.lexists(tmp) else _failed_path(local)
        try:
            _retry_rename(local, side)
        except OSError as exc:
            return (
                False,
                f"could not move the failed replacement aside ({exc}); "
                f"the original is at {backup}",
            )
    try:
        _retry_rename(backup, local)
    except OSError as exc:
        return (
            False,
            f"could not restore the original ({exc}); it is still at {backup}",
        )
    if side:
        try:
            os.remove(side)
        except OSError:
            pass
    return True, ""


def _recover_previous_swap(local: str, ffprobe: str | None) -> str | None:
    """Finish or undo a swap that was interrupted by a crash.

    The backup only remains when the process died between the two renames, or
    when the old file could not be deleted after a successful edit.
    """
    backup = _backup_path(local)
    if not os.path.lexists(backup):
        return None
    if not os.path.exists(local):
        try:
            _retry_rename(backup, local)
        except OSError as exc:
            return (
                f"A previous edit left the original at {backup}, and it could "
                f"not be restored: {exc}"
            )
        log(
            "Search",
            "INFO",
            f"Recovered the original after an interrupted edit: {os.path.basename(local)}",
        )
        return None

    local_error = _validate_media(ffprobe, local)
    if local_error:
        backup_error = _validate_media(ffprobe, backup)
        if backup_error:
            return (
                f"A previous edit left two copies of {os.path.basename(local)}, "
                f"and neither could be validated. The original is at {backup}."
            )
        ok, error = _restore_original(backup, local)
        if not ok:
            return f"A previous edit could not be completed: {error}"
        log(
            "Search",
            "INFO",
            f"Restored the original after an interrupted edit: {os.path.basename(local)}",
        )
        return None

    # Both files are valid: the swap finished, only the cleanup was interrupted.
    if not ffprobe:
        return (
            f"A previous edit left a backup at {backup}, and ffprobe is "
            "unavailable to verify the new file."
        )
    try:
        os.remove(backup)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (
            f"A previous edit left a backup at {backup}, and it could not be "
            f"removed: {exc}. Close anything using the old file and retry."
        )
    return None


def _commit_media(
    tmp: str, local: str, ffprobe: str | None
) -> tuple[bool, str]:
    """Validate ``tmp`` and swap it into place without losing the original."""
    error = _validate_media(ffprobe, tmp)
    if error:
        return (
            False,
            f"The new file was not valid: {error}. The original was left unchanged.",
        )

    _copy_media_metadata(local, tmp)
    backup = _backup_path(local)
    try:
        _retry_rename(local, backup)
    except OSError as exc:
        return False, _swap_error("move the original aside", exc)

    try:
        _retry_rename(tmp, local)
    except OSError as exc:
        ok, restore_error = _restore_original(backup, local, tmp)
        if ok:
            return False, _swap_error("replace the video", exc, restored=True)
        return False, (
            _swap_error("replace the video", exc, backup=backup)
            + f" Restoring it also failed: {restore_error}"
        )

    error = _validate_media(ffprobe, local)
    if error:
        ok, restore_error = _restore_original(backup, local, tmp)
        if ok:
            return (
                False,
                f"The new file failed validation ({error}). "
                "The original was restored.",
            )
        return False, (
            f"The new file failed validation ({error}). The original is at "
            f"{backup}; restoring it also failed: {restore_error}"
        )

    try:
        os.remove(backup)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log(
            "Search",
            "WARN",
            f"Could not remove the track-edit backup {backup}: {exc}",
        )
    return True, ""
