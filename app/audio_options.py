"""Parsing and disposition helpers for the track editor.

The execute route accepts comma-separated stream indices and file names and may
set one default audio and one default subtitle. These helpers validate that
input and work out which output ordinals need a ``-disposition`` override.
"""
from __future__ import annotations


# Disposition flags ffmpeg can write back. The two newer ffprobe-only flags
# (still_image, multilayer) are deliberately left out: older bundled ffmpeg
# builds reject them. Everything else a normal video carries is preserved.
_DISPOSITION_FLAGS = (
    "default", "dub", "original", "comment", "lyrics", "karaoke", "forced",
    "hearing_impaired", "visual_impaired", "clean_effects", "attached_pic",
    "timed_thumbnails", "non_diegetic", "captions", "descriptions", "metadata",
    "dependent",
)

def _parse_index_list(raw: str) -> tuple[list[int] | None, str | None]:
    """Parse ``"1,3,4"`` into unique non-negative stream indices."""
    values: list[int] = []
    raw = raw if isinstance(raw, str) else ""
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError:
            return None, f"“{part}” is not a stream index."
        if value < 0:
            return None, "Stream indices cannot be negative."
        if value not in values:
            values.append(value)
    return values, None


def _parse_file_list(raw: str) -> tuple[list[str] | None, str | None]:
    """Parse a comma-separated list of external subtitle file names."""
    values: list[str] = []
    raw = raw if isinstance(raw, str) else ""
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part not in values:
            values.append(part)
    return values, None


def _parse_optional_index(raw: str, label: str) -> tuple[int | None, str | None]:
    raw = raw.strip() if isinstance(raw, str) else ""
    if not raw:
        return None, None
    try:
        value = int(raw)
    except ValueError:
        return None, f"The {label} index must be a number."
    if value < 0:
        return None, f"The {label} index cannot be negative."
    return value, None


def _output_ordinals(tracks: list[dict], deleted: set[int]) -> dict[int, int]:
    """Map each surviving input stream index to its output type ordinal.

    ``-map 0`` preserves stream order, so the nth surviving audio stream is
    ``-disposition:a:n``.
    """
    ordinal = 0
    out: dict[int, int] = {}
    for track in tracks:
        index = track.get("index")
        if index in deleted:
            continue
        out[index] = ordinal
        ordinal += 1
    return out


def _default_target(
    tracks: list[dict], selected: int | None, deleted: set[int]
) -> int | None:
    """The index that should carry the default flag after the rewrite.

    An explicit selection wins. Otherwise an existing default survives; if it
    was deleted, the first remaining track of that type is promoted.
    """
    if selected is not None:
        return selected
    current = [t for t in tracks if t.get("default")]
    surviving = [t for t in current if t.get("index") not in deleted]
    if surviving:
        return surviving[0].get("index")
    if current:
        remaining = [t for t in tracks if t.get("index") not in deleted]
        return remaining[0].get("index") if remaining else None
    return None


def _disposition_value(disposition: dict, add_default: bool) -> str:
    """A ``-disposition`` value with every known flag preserved.

    Setting a default with ``-disposition`` replaces the whole flag set, so the
    original flags (forced, comment, dub, ...) have to be put back too.
    """
    flags = [
        name for name in _DISPOSITION_FLAGS if (disposition or {}).get(name)
    ]
    if add_default:
        if "default" not in flags:
            flags.append("default")
    else:
        flags = [name for name in flags if name != "default"]
    return "+".join(flags) if flags else "0"


def _default_overrides(
    tracks: list[dict], selected: int | None, deleted: set[int]
) -> tuple[list[tuple[int, str]], int | None]:
    """``((output ordinal, disposition value), ...), target index``.

    Only tracks whose default bit actually changes are emitted, so ffmpeg's
    normal copy leaves every other stream's dispositions untouched.
    """
    ordinals = _output_ordinals(tracks, deleted)
    target = _default_target(tracks, selected, deleted)
    edits: list[tuple[int, str]] = []
    for track in tracks:
        index = track.get("index")
        if index in deleted:
            continue
        want_default = index == target
        if bool(track.get("default")) == want_default:
            continue
        disposition = track.get("disposition")
        if disposition is None:
            disposition = {
                "default": bool(track.get("default")),
                "forced": bool(track.get("forced")),
            }
        edits.append((ordinals[index], _disposition_value(disposition, want_default)))
    return edits, target
