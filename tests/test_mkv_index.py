"""Matroska seek-index detection for the Formats corrupt flag."""
from pathlib import Path

from app.mkv_index import check_seek_index, is_matroska


def _vint(value: int) -> bytes:
    """Encode an EBML size (the marker bit included)."""
    for length in range(1, 9):
        if value < (1 << (7 * length)) - 1:
            return (value | (1 << (7 * length))).to_bytes(length, "big")
    raise ValueError("too large")


def _element(element_id: int, payload: bytes) -> bytes:
    raw_id = element_id.to_bytes((element_id.bit_length() + 7) // 8, "big")
    return raw_id + _vint(len(payload)) + payload


def _seek(target_id: int) -> bytes:
    return _element(
        0x4DBB,
        _element(0x53AB, target_id.to_bytes(4, "big"))
        + _element(0x53AC, b"\x00"),
    )


def _mkv(*seek_ids: int, extra: bytes = b"") -> bytes:
    seek_head = _element(0x114D9B74, b"".join(_seek(i) for i in seek_ids))
    segment = _element(0x18538067, extra + seek_head + b"\x00" * 8)
    return _element(0x1A45DFA3, b"\x42\x86\x81\x01") + segment


def _write(tmp_path: Path, data: bytes, name: str = "movie.mkv") -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_first_seek_head_naming_cues_is_fine(tmp_path):
    local = _write(tmp_path, _mkv(0x1549A966, 0x1654AE6B, 0x1C53BB6B))
    assert check_seek_index(local) == ""


def test_cues_wins_even_when_a_nested_seek_head_is_listed_too(tmp_path):
    local = _write(tmp_path, _mkv(0x114D9B74, 0x1C53BB6B))
    assert check_seek_index(local) == ""


def test_nested_seek_head_is_flagged(tmp_path):
    # The layout MKVToolNix produces when an in-place header edit does not fit:
    # the first SeekHead names only a second SeekHead, which names the Cues.
    local = _write(tmp_path, _mkv(0x114D9B74, 0x1254C367))
    assert check_seek_index(local) == "nested"


def test_seek_head_without_cues_is_flagged(tmp_path):
    local = _write(tmp_path, _mkv(0x1549A966, 0x1254C367))
    assert check_seek_index(local) == "missing"


def test_info_and_tracks_before_the_seek_head_are_skipped(tmp_path):
    extra = _element(0x1549A966, b"\x00" * 4) + _element(0x1654AE6B, b"\x00" * 4)
    local = _write(tmp_path, _mkv(0x1C53BB6B, extra=extra))
    assert check_seek_index(local) == ""


def test_non_matroska_garbage_and_missing_files_are_unknown(tmp_path):
    assert is_matroska("movie.MKV") is True
    assert is_matroska("movie.mka") is True
    assert is_matroska("movie.webm") is True
    assert is_matroska("movie.mp4") is False

    assert check_seek_index(str(tmp_path / "missing.mkv")) is None
    assert check_seek_index(_write(tmp_path, b"", "empty.mkv")) is None
    assert check_seek_index(_write(tmp_path, b"not ebml at all", "junk.mkv")) is None
    assert check_seek_index(_write(tmp_path, _mkv(0x1C53BB6B), "movie.mp4")) is None


def test_a_seek_head_after_the_first_cluster_is_left_alone(tmp_path):
    # Not enough information to judge, and not the nested-SeekHead bug.
    cluster = _element(0x1F43B675, b"\x00" * 8)
    seek_head = _element(0x114D9B74, _seek(0x1C53BB6B))
    data = _element(0x1A45DFA3, b"\x42\x86\x81\x01") + _element(
        0x18538067, cluster + seek_head
    )
    assert check_seek_index(_write(tmp_path, data)) is None
