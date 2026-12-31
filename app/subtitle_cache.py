"""Short-lived cache for downloaded and overwritten subtitle files.

Downloaded OpenSubtitles files live under ``data/subtitle_cache/downloads``,
keyed by file id, language and format. Before an overwrite, the existing
subtitle is copied under ``data/subtitle_cache/versions`` for its video so
Subfind can restore it. Both live outside the media folders, expire after
``SUBTITLE_CACHE_MAX_AGE`` and share a total size cap.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from .config import config

SUBTITLE_CACHE_MAX_AGE = 24 * 3600
SUBTITLE_CACHE_MAX_BYTES = 100 * 1024 * 1024

_VERSION_ID_RE = re.compile(r"^[0-9a-z-]+$")


def _cache_dir() -> Path:
    return config.data_dir / "subtitle_cache"


def _downloads_dir() -> Path:
    return _cache_dir() / "downloads"


def _versions_dir() -> Path:
    return _cache_dir() / "versions"


def _norm_ext(ext: str) -> str:
    ext = (ext or ".srt").lower()
    return ext if ext.startswith(".") else "." + ext


def _ext_of(filename: str) -> str:
    return Path(filename).suffix or ".srt"


def _write_atomic(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        with open(tmp, "wb") as fh:
            fh.write(content)
        os.replace(tmp, dest)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _download_key(file_id, lang_code: str, ext: str) -> str:
    ext = _norm_ext(ext)
    raw = f"{file_id}|{lang_code}|{ext}".encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:24]


def _download_path(file_id, lang_code: str, ext: str) -> Path:
    ext = _norm_ext(ext)
    return _downloads_dir() / f"{_download_key(file_id, lang_code, ext)}{ext}"


def _fresh(path: Path) -> os.stat_result | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    if time.time() - st.st_mtime > SUBTITLE_CACHE_MAX_AGE:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return st


def store_download(file_id, lang_code: str, ext: str, content: bytes) -> None:
    """Keep a downloaded candidate for a restore without another API call."""
    prune_subtitle_cache()
    _write_atomic(_download_path(file_id, lang_code, ext), content)


def get_download(file_id, lang_code: str, ext: str) -> bytes | None:
    """The cached bytes for a candidate, or None when missing or expired."""
    path = _download_path(file_id, lang_code, ext)
    if _fresh(path) is None:
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def has_download(file_id, lang_code: str, ext: str) -> bool:
    """Whether a candidate is currently available in the download cache."""
    return _fresh(_download_path(file_id, lang_code, ext)) is not None


def _video_key(local_video: str) -> str:
    seed = os.path.normcase(os.path.abspath(local_video))
    return hashlib.sha1(seed.encode("utf-8", "replace")).hexdigest()[:24]


def _safe_version_id(version_id: str) -> bool:
    return bool(version_id and _VERSION_ID_RE.fullmatch(version_id))


def _safe_filename(filename: str) -> bool:
    return (
        bool(filename)
        and filename == os.path.basename(filename)
        and "/" not in filename
        and "\\" not in filename
        and filename not in (".", "..")
    )


def _read_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _new_version_id() -> str:
    return f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"


def _delete_version_files(folder: Path, version_id: str, filename: str = "") -> None:
    paths = [folder / f"{version_id}.json"]
    if filename:
        paths.append(folder / f"{version_id}{_ext_of(filename)}")
    else:
        paths.extend(folder.glob(f"{version_id}.*"))
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


def store_previous(
    video_path: str,
    local_video: str,
    filename: str,
    content: bytes,
    *,
    source: str = "overwrite",
) -> str:
    """Keep the subtitle that is about to be overwritten.

    Returns the new version id. Raises OSError if the copy cannot be stored, so
    the caller can refuse the overwrite rather than lose the original.
    """
    name = (filename or "").strip()
    if not _safe_filename(name):
        raise OSError("Invalid subtitle filename.")
    prune_subtitle_cache()
    folder = _versions_dir() / _video_key(local_video)
    folder.mkdir(parents=True, exist_ok=True)
    version_id = _new_version_id()
    data_path = folder / f"{version_id}{_ext_of(name)}"
    meta_path = folder / f"{version_id}.json"
    meta = {
        "id": version_id,
        "video_path": video_path,
        "filename": name,
        "saved_at": time.time(),
        "size": len(content),
        "source": source,
    }
    try:
        _write_atomic(data_path, content)
        _write_atomic(
            meta_path,
            json.dumps(meta, indent=2).encode("utf-8"),
        )
    except Exception:
        _delete_version_files(folder, version_id, name)
        raise
    return version_id


def list_versions(video_path: str, local_video: str) -> list[dict]:
    """Previous subtitle versions for one video, newest first."""
    prune_subtitle_cache()
    folder = _versions_dir() / _video_key(local_video)
    if not folder.is_dir():
        return []
    out: list[dict] = []
    now = time.time()
    for meta_path in folder.glob("*.json"):
        meta = _read_meta(meta_path)
        if not meta:
            continue
        version_id = str(meta.get("id") or "")
        filename = str(meta.get("filename") or "")
        if (
            meta.get("video_path") != video_path
            or not _safe_version_id(version_id)
            or version_id != meta_path.stem
            or not _safe_filename(filename)
        ):
            continue
        data_path = folder / f"{version_id}{_ext_of(filename)}"
        try:
            st = data_path.stat()
            saved_at = float(meta.get("saved_at") or st.st_mtime)
        except (OSError, TypeError, ValueError):
            continue
        if now - saved_at > SUBTITLE_CACHE_MAX_AGE:
            continue
        out.append(
            {
                "id": version_id,
                "file": filename,
                "saved_at": saved_at,
                "size": st.st_size,
                "source": str(meta.get("source") or "overwrite"),
            }
        )
    out.sort(key=lambda item: item["saved_at"], reverse=True)
    return out


def read_version(
    video_path: str, local_video: str, version_id: str
) -> tuple[dict, bytes] | None:
    """The metadata and bytes of a previous version, if it is still available."""
    if not _safe_version_id(version_id):
        return None
    folder = _versions_dir() / _video_key(local_video)
    meta = _read_meta(folder / f"{version_id}.json")
    if not meta or meta.get("video_path") != video_path:
        return None
    filename = str(meta.get("filename") or "")
    if not _safe_filename(filename):
        return None
    data_path = folder / f"{version_id}{_ext_of(filename)}"
    try:
        content = data_path.read_bytes()
        saved_at = float(meta.get("saved_at") or data_path.stat().st_mtime)
    except (OSError, TypeError, ValueError):
        return None
    if time.time() - saved_at > SUBTITLE_CACHE_MAX_AGE:
        _delete_version_files(folder, version_id, filename)
        return None
    return meta, content


def delete_version(video_path: str, local_video: str, version_id: str) -> None:
    """Drop one version after it has been restored."""
    if not _safe_version_id(version_id):
        return
    folder = _versions_dir() / _video_key(local_video)
    meta = _read_meta(folder / f"{version_id}.json")
    if meta and meta.get("video_path") != video_path:
        return
    filename = str((meta or {}).get("filename") or "")
    _delete_version_files(folder, version_id, filename)


def prune_subtitle_cache() -> None:
    """Drop expired cache entries and trim the oldest beyond the size cap."""
    folder = _cache_dir()
    if not folder.is_dir():
        return
    now = time.time()
    max_age = SUBTITLE_CACHE_MAX_AGE
    max_bytes = SUBTITLE_CACHE_MAX_BYTES
    groups: list[tuple[float, int, list[Path]]] = []

    downloads = _downloads_dir()
    if downloads.is_dir():
        for path in downloads.iterdir():
            if not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if path.name.startswith(".") or ".part" in path.name:
                if now - st.st_mtime > 3600:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                continue
            if now - st.st_mtime > max_age:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            groups.append((st.st_mtime, st.st_size, [path]))

    versions = _versions_dir()
    if versions.is_dir():
        for vfolder in versions.iterdir():
            if not vfolder.is_dir():
                continue
            referenced: set[Path] = set()
            for meta_path in vfolder.glob("*.json"):
                meta = _read_meta(meta_path)
                if not meta:
                    try:
                        if now - meta_path.stat().st_mtime > 3600:
                            meta_path.unlink()
                    except OSError:
                        pass
                    continue
                version_id = str(meta.get("id") or "")
                filename = str(meta.get("filename") or "")
                if (
                    not _safe_version_id(version_id)
                    or version_id != meta_path.stem
                    or not _safe_filename(filename)
                ):
                    try:
                        meta_path.unlink()
                    except OSError:
                        pass
                    continue
                data_path = vfolder / f"{version_id}{_ext_of(filename)}"
                try:
                    dst = data_path.stat()
                except OSError:
                    try:
                        meta_path.unlink()
                    except OSError:
                        pass
                    continue
                try:
                    saved_at = float(meta.get("saved_at") or dst.st_mtime)
                except (TypeError, ValueError):
                    saved_at = dst.st_mtime
                if now - saved_at > max_age:
                    _delete_version_files(vfolder, version_id, filename)
                    continue
                try:
                    meta_size = meta_path.stat().st_size
                except OSError:
                    meta_size = 0
                referenced.add(meta_path)
                referenced.add(data_path)
                groups.append(
                    (saved_at, dst.st_size + meta_size, [meta_path, data_path])
                )
            for path in vfolder.iterdir():
                if path in referenced or not path.is_file():
                    continue
                try:
                    if now - path.stat().st_mtime > 3600:
                        path.unlink()
                except OSError:
                    pass

    if len(groups) <= 1:
        return
    total = sum(size for _ts, size, _paths in groups)
    for _ts, size, paths in sorted(groups, key=lambda g: g[0])[:-1]:
        if total <= max_bytes:
            break
        for path in paths:
            try:
                path.unlink()
            except OSError:
                pass
        total -= size
