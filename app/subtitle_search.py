"""OpenSubtitles search and download routes.

The dialog's three search buttons and the download action live here. File
management and the same-origin CSRF header are still required before a
download writes into a media folder.
"""
from __future__ import annotations

import asyncio
import os
import re
from datetime import date
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Header
from fastapi.responses import JSONResponse

from . import notifications, subtitle_cache
from .config import config
from .logs import log
from .paths import resolve_path
from .scan import _stub
from .scan_store import _save_state, _state
from .subtitles import _library_row, _media_search_url, _write_gate
from .web import require_login

router = APIRouter()

# A download is a POST /download followed by a file fetch; both are covered by
# this deadline so a stalled service cannot leave the dialog spinning.
_DOWNLOAD_TIMEOUT_SECONDS = 55


class _SubtitleBackupError(OSError):
    """The existing subtitle could not be kept, so the overwrite was refused."""


def _season_episode(path: str) -> tuple[int | None, int | None]:
    """Season/episode numbers parsed from a file path (``SxxExx``/``1x02``)."""
    m = re.search(r"[sS](\d{1,2})[eE](\d{1,2})", path or "")
    if not m:
        m = re.search(r"(?:^|[^0-9])(\d{1,2})[xX](\d{2})(?:[^0-9]|$)", path or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return None, None


def _download_languages(requested: str) -> list[str]:
    from .opensubtitles import normalize_languages

    langs = normalize_languages(requested) or normalize_languages(
        config.settings.opensubtitles_languages
    )
    return langs or ["en"]


def _language_code(language: str) -> str:
    """The code used in the downloaded filename and the cache key."""
    return re.sub(r"[^a-z0-9]", "", (_download_languages(language)[0] or "").lower()) or "und"

def _mark_unscanned(path: str) -> None:
    """Flag a library item for a fresh scan after its subtitles change.

    The Search tab then shows "Not scanned", the flag filters stop matching
    stale data, and the next scan (the Media scan button, closing the dialog,
    or the scheduled job) re-probes it. The embedded tracks are kept so the
    dialog can still list them without a fresh probe. The manual "Subtitle Ok"
    mark is dropped too — the state changed.
    """
    entry = _state["files"].get(path) or _stub(path)
    entry["scanned"] = False
    entry["external"] = []
    entry["subs"] = []
    entry["flags"] = None
    entry["error"] = None
    _state["files"][path] = entry
    _state["ok"] = [k for k in _state["ok"] if k != path]
    _save_state()

def _jellyfin_query(row: dict) -> str:
    """The OpenSubtitles query for a Movie Match row.

    Episodes are searched by their series, everything else by the item's title.
    """
    if (row.get("type") or "") in ("Episode", "Series"):
        return (row.get("series") or "").strip()
    return (row.get("name") or row.get("display") or "").strip()


def _filename_query(path: str) -> str:
    """The release name of a file, without its extension.

    Dots and underscores separate words in release names, so they read as spaces
    here. This is the last-resort query when neither GuessIt nor the local
    parser could find a clean title.
    """
    stem = Path(path).stem
    return " ".join(stem.replace("_", " ").replace(".", " ").split())


# Release tags that separate the title from the encoding details in a scene
# name; the name search stops at the first one it meets.
_RELEASE_TAGS = {
    "2160p", "1080p", "1080i", "720p", "576p", "480p", "4k", "uhd",
    "bluray", "blu-ray", "bdrip", "brrip", "webrip", "web-dl", "webdl", "web",
    "hdtv", "dvdrip", "dvd", "hdrip", "cam", "telesync", "xvid", "divx",
    "x264", "x265", "h264", "h265", "hevc", "avc", "aac", "ac3", "dts", "ddp",
    "remux", "proper", "repack", "extended", "unrated", "directors", "cut",
    "multi", "dubbed", "subbed", "subs", "yts", "yify", "rarbg",
}

_MEDIA_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".webm",
    ".srt", ".sub", ".ass", ".ssa", ".vtt", ".txt",
}


def _release_stem(name: str) -> str:
    """The name without a media/subtitle extension, keeping release dots.

    ``Path.stem`` also eats a trailing ``.2008`` from a release name that has
    no extension, so only known media and subtitle extensions are removed.
    """
    base = os.path.basename(name or "")
    root, ext = os.path.splitext(base)
    return root if ext.lower() in _MEDIA_EXTENSIONS else base


def _plausible_release_year(word: str) -> int | None:
    if not re.fullmatch(r"(19|20)\d{2}", word):
        return None
    year = int(word)
    # A far-future year is more likely part of the title:
    # "Blade Runner 2049" is a title, not a release year.
    return year if 1900 <= year <= date.today().year + 1 else None


def _parse_release_name(path: str) -> tuple[str, int | None]:
    """Best-effort title and year from a release filename.

    A fallback for when the GuessIt lookup is unavailable: cut the name at the
    last plausible release year (``Chemical.Wedding.2008…``) or at the first
    release tag. A leading year is treated as part of the title (``1917``,
    ``2012``), and ``Blade Runner 2049`` keeps its number while 2017 is the
    release year.
    """
    cleaned = re.sub(r"[\[\](){}]", " ", _release_stem(path))
    words = [w for w in re.split(r"[\s._\-]+", cleaned) if w]

    year: int | None = None
    year_index: int | None = None
    for i, word in enumerate(words):
        found = _plausible_release_year(word)
        if found is not None:
            year = found
            year_index = i

    end = len(words)
    for i, word in enumerate(words):
        if word.lower() in _RELEASE_TAGS:
            end = min(end, i)
            break
    if year_index is not None:
        end = min(end, year_index)

    title = [w for w in words[:end] if w]
    if not title and words and _plausible_release_year(words[0]) is not None:
        # A name that is only the title-as-year (``1917``, ``2012``).
        title = [words[0]]
    return " ".join(title).strip(), year


async def _name_search(client, path: str) -> tuple[str, int | None]:
    """The title and year to search for a file's name.

    GuessIt (the endpoint VLSub uses) parses the release name first; the local
    parser covers an unreachable GuessIt. The raw release name is only used when
    both come up empty.
    """
    data = await client.guessit(Path(path).name)
    title = str((data or {}).get("title") or "").strip()
    year = (data or {}).get("year")
    try:
        year = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    if not title:
        title, local_year = _parse_release_name(path)
        if year is None:
            year = local_year
    return title or _filename_query(path), year


# Short words that carry no identifying weight in a title ("The", "of", ...).
_TITLE_STOP_WORDS = {
    "the", "a", "an", "and", "or", "of", "for", "to", "in", "on", "with",
    "at", "by", "from", "la", "le", "les", "el", "los", "las", "de", "del",
    "der", "die", "das", "een", "och", "og",
}


def _title_words(text: str) -> set[str]:
    return {
        w for w in re.split(r"[^a-z0-9]+", (text or "").lower())
        if w and w not in _TITLE_STOP_WORDS
    }


def _candidate_year(candidate: dict) -> int | None:
    """The year OpenSubtitles reports, or one parsed from its release name."""
    try:
        year = int(candidate.get("year"))
    except (TypeError, ValueError):
        year = None
    if year and 1900 <= year <= 2100:
        return year
    for field in ("release", "file_name"):
        _, parsed = _parse_release_name(candidate.get(field) or "")
        if parsed:
            return parsed
    return None


def _title_relevance(candidate: dict, words: set[str]) -> int:
    """2 = every query word is in the title, 1 = plausible, 0 = unrelated."""
    if not words:
        return 1
    title_words = _title_words(candidate.get("title") or "")
    if title_words:
        if words <= title_words:
            return 2
        if title_words <= words:
            return 1
        # A foreign or alternate title can still be identified by its release.
    for field in ("release", "file_name"):
        if words <= _title_words(candidate.get(field) or ""):
            return 1
    # No feature metadata at all: keep it rather than hide a valid subtitle we
    # cannot classify. Candidates that name a different title are dropped.
    return 1 if not title_words else 0


def _filter_candidates(
    candidates: list[dict], title: str = "", year: int | None = None
) -> list[dict]:
    """Drop results that clearly belong to another film, then rank the rest.

    OpenSubtitles' title search is fuzzy: a query for "Chemical Wedding" also
    returns other films with one of those words. The API's feature details give
    us the candidate's own title and year, so filter on those and fall back to
    the release/file name when the metadata is missing. If nothing matches, the
    original list is returned rather than leaving the dialog empty.
    """
    words = _title_words(title)
    try:
        wanted_year = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        wanted_year = None
    if not words and wanted_year is None:
        return list(candidates)

    kept: list[tuple[int, dict]] = []
    for candidate in candidates:
        hash_match = bool(candidate.get("moviehash_match"))
        score = 2 if hash_match else (_title_relevance(candidate, words) if words else 1)
        if not hash_match and words and score == 0:
            continue
        candidate_year = _candidate_year(candidate)
        if not hash_match and wanted_year and candidate_year is not None:
            if abs(candidate_year - wanted_year) > 1:
                continue
            if candidate_year == wanted_year:
                score += 1
        kept.append((score, candidate))

    if not kept:
        return list(candidates)
    kept.sort(key=lambda pair: (
        -pair[0],
        -bool(pair[1].get("from_trusted")),
        -int(pair[1].get("download_count") or 0),
    ))
    return [candidate for _score, candidate in kept]

@router.post("/api/subtitles/search")
async def subtitles_search(
    user: str = Depends(require_login),
    path: str = Form(""),
    language: str = Form(""),
    method: str = Form(""),
):
    """Search OpenSubtitles for a library file.

    ``method`` picks the search and is what the dialog's three search buttons
    send: "hash" (the moviehash plus file size), "filename" (the title and year
    parsed from the release name) or "jellyfin" (the Jellyfin item name and
    year). Empty means the default search: the moviehash first, the Jellyfin
    name when that finds nothing.
    """
    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    method = method.strip().lower()
    if method not in ("", "hash", "filename", "jellyfin"):
        return JSONResponse(
            {"ok": False, "error": f"Unknown search method '{method}'."},
            status_code=400,
        )
    if not config.settings.opensubtitles_api_key:
        return JSONResponse(
            {
                "ok": False,
                "configured": False,
                "error": (
                    "OpenSubtitles is not configured. Add an API key on the "
                    "Settings page (opensubtitles.com → Consumers)."
                ),
            },
            status_code=400,
        )

    from .opensubtitles import OpenSubtitlesError, get_opensubtitles, opensubtitles_hash

    client = get_opensubtitles()
    langs = _download_languages(language)
    base = {
        "ok": True,
        "file": Path(path).name,
        "languages": langs,
        "file_mgmt": config.settings.file_mgmt,
        "remaining": client.remaining(),
    }

    row_type = row.get("type") or ""
    is_episode = row_type in ("Episode", "Series")
    season, episode = _season_episode(path)
    # Movies and episodes are two different searches for OpenSubtitles.
    kind = (
        {"type": "episode", "season_number": season, "episode_number": episode}
        if is_episode
        else {"type": "movie"}
    )
    local = resolve_path(path, config.settings.path_maps)
    reachable = bool(local) and os.path.isfile(local)
    # The method the run settles on: the one asked for, "name" for the default's
    # fallback. "query" is the text a name search was given, for the dialog.
    used = method or "hash"
    query_used = ""
    filter_title = ""
    filter_year: int | None = None
    result = None

    async def run(label: str, where: str, **params) -> None:
        """Search OpenSubtitles, log it and remember what the search was."""
        nonlocal result, query_used
        result = await client.search(languages=langs, **params)
        query_used = params.get("query") or ""
        log(
            "Search",
            "INFO",
            f"Subtitle {label} search {Path(path).name}: "
            f"{where} -> {result['total_count']} result(s)",
        )

    if method == "hash" and not reachable:
        return JSONResponse(
            {
                **base,
                "ok": False,
                "error": (
                    "The video file is not reachable, so it cannot be hashed. "
                    "Set the Media paths on the Settings page first."
                ),
            },
            status_code=400,
        )

    try:
        if method == "filename":
            query, year = await _name_search(client, path)
            if is_episode:
                # As with the Jellyfin search: the episode's year is not the
                # series year OpenSubtitles wants; the season/episode narrow it.
                year = None
            filter_title, filter_year = query, year
            where = f'"{query}"' + (f" ({year})" if year else "")
            await run("filename", where, query=query, year=year, **kind)
        elif method == "jellyfin":
            # An episode's own year is not the series year OpenSubtitles wants.
            year = None if is_episode else row.get("year")
            query = _jellyfin_query(row)
            if not query:
                query, year = await _name_search(client, path)
            elif not year and not is_episode:
                _, year = _parse_release_name(path)
            filter_title, filter_year = query, year
            where = f'"{query}"' + (f" ({year})" if year else "")
            await run("jellyfin", where, query=query, year=year, **kind)
        elif method == "hash":
            # Hash plus size: an exact match for this release, and nothing else.
            moviehash, size = await asyncio.to_thread(opensubtitles_hash, local)
            await run(
                "hash",
                f"{moviehash} ({size} B)",
                moviehash=moviehash,
                moviebytesize=size,
            )
        else:
            # Default: hash first, name when that finds nothing.
            if reachable:
                moviehash, size = await asyncio.to_thread(opensubtitles_hash, local)
                await run(
                    "hash",
                    f"{moviehash} ({size} B)",
                    moviehash=moviehash,
                    moviebytesize=size,
                )
            else:
                base["note"] = "File unreachable — searched by name only."
            if result is None or result["total_count"] == 0:
                used = "name"
                year = None if is_episode else row.get("year")
                query = _jellyfin_query(row)
                if not query:
                    query, year = await _name_search(client, path)
                elif not year and not is_episode:
                    _, year = _parse_release_name(path)
                filter_title, filter_year = query, year
                where = f'"{query}"' + (f" ({year})" if year else "")
                await run("name", where, query=query, year=year, **kind)
    except OpenSubtitlesError as exc:
        log("Search", "WARN", f"Subtitle search failed {Path(path).name}: {exc}")
        notifications.publish(
            "error",
            "Subtitle search failed",
            f"{Path(path).name} — {exc}",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({**base, "ok": False, "error": str(exc)}, status_code=502)

    raw_candidates = (result or {}).get("data") or []
    candidates = raw_candidates
    if used in ("name", "filename", "jellyfin"):
        # Name searches are fuzzy at the API; keep the subtitles that actually
        # belong to this title/year instead of every film sharing a word.
        candidates = _filter_candidates(raw_candidates, filter_title, filter_year)
    if candidates:
        annotated = []
        for candidate in candidates:
            try:
                cached = subtitle_cache.has_download(
                    candidate.get("file_id"),
                    _language_code(str(candidate.get("language") or "")),
                    ".srt",
                )
            except Exception:  # noqa: BLE001 — cache lookup must never fail a search
                cached = False
            annotated.append({**candidate, "cached": cached})
        candidates = annotated
    total = len(candidates)
    if total:
        notifications.publish(
            "success",
            "Subtitle search complete",
            f"{Path(path).name} — {total} result(s) via the {used} search.",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
    else:
        notifications.publish(
            "warning",
            "No subtitles found",
            f"{Path(path).name} — the {used} search returned no results.",
            source="Search",
            tab="Search",
            detail_match=Path(path).name,
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )

    return JSONResponse(
        {
            **base,
            "remaining": client.remaining(),
            "method": used,
            "query": query_used,
            "total": total,
            "candidates": candidates,
        }
    )


async def _sync_after_download(path: str, item_id: str) -> None:
    """Tell Jellyfin (and Radarr/Sonarr) about the new subtitle, best-effort.

    This is deliberately best-effort: the subtitle is already saved, so a
    Jellyfin outage must not turn a successful download into an error response.
    """
    from .media import sync_path

    try:
        error = await sync_path(path, item_id)
    except Exception as exc:  # noqa: BLE001 — background sync must never escape
        error = str(exc) or exc.__class__.__name__
    if error:
        log("Search", "WARN", f"Sync after download failed: {error}")


@router.post("/api/subtitles/download")
async def subtitles_download(
    background_tasks: BackgroundTasks = None,
    user: str = Depends(require_login),
    x_jftools: str = Header(default=""),
    path: str = Form(""),
    file_id: str = Form(""),
    sub_format: str = Form("srt"),
    language: str = Form(""),
    overwrite: str = Form(""),
):
    """Download one subtitle file and save it next to the video.

    Writing into the media folders requires the File management setting and the
    same-origin CSRF header as the other file mutations.
    """
    gate = _write_gate(x_jftools)
    if gate:
        return gate

    path = path.strip()
    if not path:
        return JSONResponse({"ok": False, "error": "No file path."}, status_code=400)
    row = _library_row(path)
    if row is None:
        return JSONResponse(
            {"ok": False, "error": "Not in the library list."}, status_code=404
        )
    try:
        file_id_int = int(file_id)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Invalid subtitle id."}, status_code=400)

    local = resolve_path(path, config.settings.path_maps)
    if not local or not os.path.isfile(local):
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    "The video file is not reachable. Set the Media paths on "
                    "the Settings page first."
                ),
            },
            status_code=400,
        )

    from .opensubtitles import (
        OpenSubtitlesError,
        get_opensubtitles,
        normalize_languages,
        sub_extension,
    )

    lang_code = _language_code(language)
    ext = sub_extension(sub_format)
    target = os.path.join(os.path.dirname(local), f"{Path(local).stem}.{lang_code}{ext}")
    if os.path.lexists(target) and overwrite.strip().lower() not in ("1", "true", "yes"):
        return JSONResponse(
            {
                "ok": False,
                "exists": True,
                "error": f"{os.path.basename(target)} already exists.",
            },
            status_code=409,
        )

    content = await asyncio.to_thread(
        subtitle_cache.get_download, file_id_int, lang_code, ext
    )
    from_cache = content is not None
    remaining = None
    if from_cache:
        log("Search", "INFO", f"Using cached subtitle: {os.path.basename(target)}")
    else:
        client = get_opensubtitles()
        try:
            data = await asyncio.wait_for(
                client.download(file_id_int, sub_format),
                timeout=_DOWNLOAD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            exc = OpenSubtitlesError(
                "OpenSubtitles did not respond in time. Try again in a moment."
            )
            log("Search", "ERROR", f"Subtitle download failed: {exc}")
            notifications.publish(
                "error",
                "Subtitle download failed",
                f"{Path(path).name} — {exc}",
                source="Search",
                tab="Search",
                detail_match=[Path(path).name, os.path.basename(target)],
                user=user,
                url=_media_search_url(path),
                link_label="Show in Search",
            )
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=504)
        except OpenSubtitlesError as exc:
            log("Search", "ERROR", f"Subtitle download failed: {exc}")
            notifications.publish(
                "error",
                "Subtitle download failed",
                f"{Path(path).name} — {exc}",
                source="Search",
                tab="Search",
                detail_match=[Path(path).name, os.path.basename(target)],
                user=user,
                url=_media_search_url(path),
                link_label="Show in Search",
            )
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        content = data["content"]
        remaining = data.get("remaining")
        try:
            await asyncio.to_thread(
                subtitle_cache.store_download, file_id_int, lang_code, ext, content
            )
        except Exception as exc:  # noqa: BLE001 — cache is best-effort
            log("Search", "WARN", f"Subtitle cache write failed: {exc}")

    def _write_with_backup(body: bytes) -> None:
        if os.path.isfile(target):
            with open(target, "rb") as fh:
                previous = fh.read()
            if previous != body:
                try:
                    subtitle_cache.store_previous(
                        path, local, os.path.basename(target), previous
                    )
                except OSError as exc:
                    raise _SubtitleBackupError(
                        f"Could not back up {os.path.basename(target)}; "
                        f"the existing file was left unchanged: {exc}"
                    ) from exc
        tmp = target + ".part"
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, target)

    try:
        await asyncio.to_thread(_write_with_backup, content)
    except OSError as exc:
        backup_failed = isinstance(exc, _SubtitleBackupError)
        if backup_failed:
            log("Search", "ERROR", f"Subtitle overwrite refused: {target}: {exc}")
            detail = str(exc)
        else:
            log("Search", "ERROR", f"Subtitle write failed: {target}: {exc}")
            detail = f"Could not save the subtitle: {exc}"
        notifications.publish(
            "error",
            "Subtitle download failed",
            f"{os.path.basename(target)} — {detail}",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, os.path.basename(target)],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
        return JSONResponse({"ok": False, "error": detail}, status_code=500)

    if from_cache:
        log("Search", "INFO", f"Restored subtitle from cache: {os.path.basename(target)}")
    else:
        log(
            "Search",
            "INFO",
            f"Downloaded subtitle: {os.path.basename(target)} "
            f"({remaining if remaining is not None else '?'} downloads remaining)",
        )
    # Mark the item for a fresh scan rather than probing now: closing the dialog
    # (or the Media scan button / scheduled job) does the actual ffprobe pass.
    # Until then the Search tab shows "Not scanned".
    _mark_unscanned(path)

    if from_cache:
        notifications.publish(
            "success",
            "Subtitle restored from cache",
            f"{Path(path).name} — Restored {os.path.basename(target)}.",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, os.path.basename(target)],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )
    else:
        notifications.publish(
            "success",
            "Subtitle download complete",
            f"{Path(path).name} — Saved {os.path.basename(target)}.",
            source="Search",
            tab="Search",
            detail_match=[Path(path).name, os.path.basename(target)],
            user=user,
            url=_media_search_url(path),
            link_label="Show in Search",
        )

    # FastAPI injects BackgroundTasks for real requests, so Jellyfin is told
    # about the new file after this response. Tests and any direct caller that
    # omits it still get the sync, just synchronously.
    if background_tasks is not None:
        background_tasks.add_task(_sync_after_download, path, row.get("id") or "")
    else:
        await _sync_after_download(path, row.get("id") or "")

    return JSONResponse(
        {
            "ok": True,
            "message": (
                f"Restored {os.path.basename(target)}."
                if from_cache
                else f"Saved {os.path.basename(target)}."
            ),
            "file": os.path.basename(target),
            "remaining": remaining,
            "unscanned": True,
            "cached": from_cache,
        }
    )
