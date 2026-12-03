"""Check a Matroska file's seek index the way strict players do.

ExoPlayer (Jellyfin for Android TV, several smart-TV players) only reads the
first ``SeekHead`` in a Matroska file. MKVToolNix can rewrite a header so that
the first ``SeekHead`` merely points at a second ``SeekHead`` near the end of
the file, and the ``Cues`` (the seek index) are named only there. Such a file
plays normally but every seek jumps back to the start: the player believes the
file has no index. ffmpeg finds the Cues anyway by scanning the end, which is
why a local ffmpeg seek works while the TV cannot seek.

This module reads only the first 64 KB, enough for the first ``SeekHead``, and
reports whether it names ``Cues`` directly.
"""
from __future__ import annotations

from pathlib import Path

# The first SeekHead sits at the very start in practice (within the first
# hundred bytes in this library). 64 KB leaves room for a padded header while
# keeping the one-time library backfill to a few hundred MB of reads.
_HEAD_BYTES = 64 * 1024

_EBML = 0x1A45DFA3
_SEGMENT = 0x18538067
_SEEK_HEAD = 0x114D9B74
_SEEK = 0x4DBB
_SEEK_ID = 0x53AB
_CUES = 0x1C53BB6B
_CLUSTER = 0x1F43B675

_MATROSKA_SUFFIXES = {".mkv", ".mka", ".webm"}


def is_matroska(path: str) -> bool:
    return Path(path).suffix.lower() in _MATROSKA_SUFFIXES


def _read_vint(buf: bytes, pos: int) -> tuple[int, int]:
    """Read an EBML variable-length integer; return (value, next position)."""
    if pos >= len(buf):
        raise ValueError("truncated vint")
    first = buf[pos]
    mask = 0x80
    length = 1
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(buf):
        raise ValueError("bad vint")
    value = first & (mask - 1)
    for i in range(1, length):
        value = (value << 8) | buf[pos + i]
    return value, pos + length


def _read_id(buf: bytes, pos: int) -> tuple[int, int]:
    """Read an EBML element id (marker bit kept); return (id, next position)."""
    if pos >= len(buf):
        raise ValueError("truncated id")
    first = buf[pos]
    mask = 0x80
    length = 1
    while length <= 4 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 4 or pos + length > len(buf):
        raise ValueError("bad id")
    return int.from_bytes(buf[pos:pos + length], "big"), pos + length


def _children(buf: bytes, start: int, end: int):
    """Yield (id, data_start, data_end) for the elements between start and end."""
    pos = start
    while pos < end:
        eid, after_id = _read_id(buf, pos)
        size, data_start = _read_vint(buf, after_id)
        data_end = data_start + size
        if data_end > end:
            # Unknown-size elements use every value bit set; treat them as
            # running to the end of the buffer we read.
            if data_start <= end:
                data_end = end
            else:
                return
        yield eid, data_start, data_end
        pos = data_end


def _seek_ids(buf: bytes, start: int, end: int) -> set[int]:
    """The ids named by the Seek entries inside one SeekHead."""
    ids: set[int] = set()
    for eid, data_start, data_end in _children(buf, start, end):
        if eid != _SEEK:
            continue
        for child, cstart, cend in _children(buf, data_start, data_end):
            if child == _SEEK_ID:
                ids.add(int.from_bytes(buf[cstart:cend], "big"))
    return ids


def _first_seek_head(buf: bytes) -> tuple[int, int] | None:
    """Find the first SeekHead inside the Segment; return (start, end)."""
    for eid, data_start, data_end in _children(buf, 0, len(buf)):
        if eid != _SEGMENT:
            continue
        for child, cstart, cend in _children(buf, data_start, data_end):
            if child == _SEEK_HEAD:
                return cstart, cend
            if child in (_CLUSTER, _CUES):
                # The file reaches media (or the index itself) without a
                # SeekHead first: leave it alone rather than guess.
                return None
        return None
    return None


def check_seek_index(local: str) -> str | None:
    """Report a Matroska seek-index layout strict players cannot follow.

    Returns ``""`` when the first SeekHead names ``Cues`` directly, ``"nested"``
    when it only points at another SeekHead (the MKVToolNix layout ExoPlayer
    mishandles), ``"missing"`` when it names neither, and ``None`` when the file
    is not Matroska, cannot be read, or is too unusual to judge.
    """
    if not is_matroska(local):
        return None
    try:
        with open(local, "rb") as fh:
            buf = fh.read(_HEAD_BYTES)
    except OSError:
        return None
    try:
        found = _first_seek_head(buf)
        if not found:
            return None
        ids = _seek_ids(buf, found[0], found[1])
    except (ValueError, IndexError):
        return None
    if not ids:
        return None
    if _CUES in ids:
        return ""
    if _SEEK_HEAD in ids:
        return "nested"
    return "missing"
