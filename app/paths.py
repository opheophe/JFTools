"""Resolve Jellyfin-reported paths to paths this machine can actually open.

Jellyfin reports each item's ``Path`` from inside its own container (e.g.
``/Filmer/Movie/movie.mkv``). When JFTools runs somewhere else — a Windows box,
or a container with different mounts — that path may not exist. The "Media
paths" settings translate a Jellyfin path prefix to a local prefix so the app
(and tools like ffmpeg) can open the real file.

A mapping may also carry an optional ``local`` path: the same folder as other
apps on this machine see it (e.g. a UNC share for Subber). It is used only by
features that hand a path to those apps (``Queue in Subber``); an item whose
mapping has no ``local`` path simply does not offer them.

Matching is longest-prefix and path-boundary aware, case-insensitive on
Windows, and normalises separators to the host OS.
"""
from __future__ import annotations


def _norm(p: str) -> str:
    """Forward slashes only, no trailing slash (used for comparison)."""
    return (p or "").replace("\\", "/").rstrip("/")


def _is_windows() -> bool:
    import os

    return os.name == "nt"


def _best_mapping(
    path: str, path_maps: list[dict] | None, key: str
) -> tuple[str | None, str | None]:
    """The longest mapping for ``path`` whose ``key`` is set.

    Returns ``(from, destination)`` with the original casing, or
    ``(None, None)`` when nothing matches.
    """
    if not path or not path_maps:
        return None, None

    path_norm = _norm(path)
    windows = _is_windows()

    best_len = -1
    best_src = None  # original "from" string (case preserved)
    best_dst = None  # original destination string
    for m in path_maps:
        if not isinstance(m, dict):
            continue
        src = str(m.get("from") or "").strip()
        dst = str(m.get(key) or "").strip()
        if not src or not dst:
            continue
        src_norm = _norm(src)
        if windows:
            p, s = path_norm.casefold(), src_norm.casefold()
        else:
            p, s = path_norm, src_norm
        if p == s or (s and p.startswith(s + "/")):
            if len(src_norm) > best_len:
                best_len = len(src_norm)
                best_src = src
                best_dst = dst
    return best_src, best_dst


def _apply(path: str, src: str, dst: str) -> str:
    """Replace the ``src`` prefix of ``path`` with ``dst``."""
    src_norm = _norm(src)
    rest = _norm(path)[len(src_norm):]  # "/sub/..." or ""
    joined = _norm(dst) + rest
    return joined.replace("/", "\\") if _is_windows() else joined


def resolve_path(path: str, path_maps: list[dict] | None = None) -> str:
    """Map ``path`` through ``path_maps`` and return a local path.

    Each mapping is ``{"from": "/Filmer", "to": "Z:\\Filmer"}``. The longest
    matching ``from`` prefix wins; the matched prefix is replaced with ``to``.
    If nothing matches the input is returned unchanged (e.g. when the container
    already mounts media at the same targets Jellyfin uses).
    """
    src, dst = _best_mapping(path, path_maps, "to")
    if src is None:
        return path
    return _apply(path, src, dst)


def resolve_local_path(path: str, path_maps: list[dict] | None = None) -> str:
    """Map ``path`` to the local path other apps (Subber) use, or ``""``.

    Only mappings with a non-empty ``local`` participate, so an item is offered
    to Subber only when its library has a local path configured. The longest
    matching ``from`` prefix wins, exactly as in :func:`resolve_path`.
    """
    src, dst = _best_mapping(path, path_maps, "local")
    if src is None:
        return ""
    return _apply(path, src, dst)


def _apply_posix(path: str, src: str, dst: str) -> str:
    """Like :func:`_apply` but always POSIX separators.

    Radarr/Sonarr run in Linux containers, so their paths are always forward
    slash regardless of the host JFTools runs on.
    """
    src_norm = _norm(src)
    rest = _norm(path)[len(src_norm):]
    return _norm(dst) + rest


def arr_mapping(
    path: str, path_maps: list[dict] | None, key: str
) -> tuple[str, bool]:
    """Map ``path`` to the path Radarr/Sonarr see, plus whether a rule matched.

    Only mappings with a non-empty ``key`` participate. When nothing matches
    the input is returned unchanged (a server whose containers mount the same
    folders as Jellyfin works without a dedicated mapping), but ``matched`` is
    then ``False`` so callers can tell the two cases apart.
    """
    src, dst = _best_mapping(path, path_maps, key)
    if src is None:
        return _norm(path), False
    return _apply_posix(path, src, dst), True


def has_arr_mapping(path_maps: list[dict] | None, key: str) -> bool:
    """True when at least one mapping carries the ``key`` (radarr/sonarr) path."""
    return any(
        isinstance(m, dict) and bool(str(m.get(key) or "").strip())
        for m in (path_maps or [])
    )


def resolve_radarr_path(path: str, path_maps: list[dict] | None = None) -> str:
    """Map ``path`` to the path Radarr sees (POSIX separators)."""
    mapped, _ = arr_mapping(path, path_maps, "radarr")
    return mapped


def resolve_sonarr_path(path: str, path_maps: list[dict] | None = None) -> str:
    """Map ``path`` to the path Sonarr sees (POSIX separators)."""
    mapped, _ = arr_mapping(path, path_maps, "sonarr")
    return mapped


def resolve_jellyfin_path(path: str, path_maps: list[dict] | None = None) -> str:
    """Map a local path back to the path Jellyfin reports.

    The File browser shows this machine's paths (mapping ``to``); syncs need the
    Jellyfin form instead. The reverse of :func:`resolve_path`: the longest
    matching ``to`` prefix is replaced with ``from``. Unchanged when nothing
    matches (the two sides may already be identical).
    """
    if not path or not path_maps:
        return _norm(path)
    p = _norm(path)
    windows = _is_windows()
    best_src, best_dst, best_len = None, None, -1
    for m in path_maps:
        if not isinstance(m, dict):
            continue
        dst = str(m.get("to") or "").strip()
        src = str(m.get("from") or "").strip()
        if not dst or not src:
            continue
        d = _norm(dst)
        if windows:
            pp, dd = p.casefold(), d.casefold()
        else:
            pp, dd = p, d
        if pp == dd or (dd and pp.startswith(dd + "/")):
            if len(d) > best_len:
                best_len, best_src, best_dst = len(d), src, dst
    if best_src is None:
        return _norm(path)
    return _norm(best_src) + _norm(path)[len(_norm(best_dst)):]


def folder_of(path: str, is_dir: bool = False) -> str:
    """The folder holding ``path``.

    ``is_dir`` marks a path that is already a folder (a series row), so it is
    returned unchanged. Everything else loses its final segment. Both separator
    styles are understood, which matters because a Windows path can arrive on a
    Linux host through a mapping.
    """
    raw = (path or "").strip()
    if not raw:
        return ""
    trimmed = raw.rstrip("/\\")
    if not trimmed:
        return raw  # a root such as "/"
    if is_dir:
        return trimmed
    cut = max(trimmed.rfind("/"), trimmed.rfind("\\"))
    if cut < 0:
        return trimmed
    parent = trimmed[:cut]
    if not parent:
        return raw[0]  # POSIX root
    if len(parent) == 2 and parent[1] == ":":
        return parent + "\\"  # drive root: "C:" -> "C:\\"
    return parent


def display_path(path: str) -> str:
    """Render a mapped path the way Windows expects when it is Windows-style.

    A ``local`` mapping can be a UNC share or a drive path even when JFTools
    itself runs on Linux; the mapping helpers then return it with forward
    slashes. Copying that into Explorer works poorly, so normalise it for
    display without touching genuine POSIX paths.
    """
    value = (path or "").strip()
    if not value:
        return ""
    windows_style = value.startswith("//") or (
        len(value) > 1 and value[0].isalpha() and value[1] == ":"
    )
    return value.replace("/", "\\") if windows_style else value
