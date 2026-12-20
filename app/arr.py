"""A thin async client for the Radarr/Sonarr HTTP APIs, plus the path sync.

Radarr and Sonarr share one API shape (``X-Api-Key`` header, ``/api/v3/...``,
commands dispatched through ``POST /api/v3/command``). The only differences are
the resource name (movie/series) and the id field on the rescan command
(``movieId``/``seriesId``), so one client covers both.

The URL stored on the Settings page is normally the plain base URL
(``http://host:7878``); older settings may still hold the Movie Match "Open"
link (``.../add/new?term=``), so :func:`normalize_base_url` derives the API root
by dropping that suffix and the query string.
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from .config import config
from .languages import language_family, language_name
from .logs import log
from .paths import arr_mapping, has_arr_mapping

# How long the Sonarr series list (used to map a file path to a series id) is
# kept in memory before it is refetched. It is small (a few MB), so the cache is
# cheap and spares a full list request on every subtitle rename.
_SERIES_TTL = 30 * 60
# Radarr's movie list is bigger, but the Search page needs each movie's
# original language; a short cache keeps that lookup off the per-row path.
_MOVIE_TTL = 30 * 60

# A file path is walked up at most this many levels to find the movie/series
# folder (file → season folder → series folder → library root).
_MAX_DEPTH = 4

# Radarr and Sonarr each expose the languages they know as a short list that
# only changes on an app upgrade, so it is cached for an hour per app.
_LANGUAGE_TTL = 60 * 60


class ArrError(Exception):
    """Raised for configuration or upstream Radarr/Sonarr errors."""


def normalize_base_url(url: str) -> str:
    """The API root, dropping the UI search link's ``/add/new?term=`` suffix."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:  # a half-typed IPv6 host and the like: keep what we have
        return raw.rstrip("/")
    path = parts.path.rstrip("/")
    if path.endswith("/add/new"):
        path = path[: -len("/add/new")]
    elif path.endswith("/add"):
        path = path[: -len("/add")]
    return urlunsplit((parts.scheme, parts.netloc, path.rstrip("/"), "", ""))


def _norm(p: str) -> str:
    """POSIX-normalised path for comparison (no trailing slash)."""
    return (p or "").replace("\\", "/").rstrip("/")


def _is_ancestor(folder: str, path: str) -> bool:
    """True when ``path`` is inside (or equal to) ``folder``."""
    f, p = _norm(folder), _norm(path)
    if not f or not p:
        return False
    return p == f or p.startswith(f + "/")


def _ancestors(path: str) -> list[str]:
    """The path itself, then each parent folder, up to ``_MAX_DEPTH`` levels."""
    out = []
    cur = _norm(path)
    for _ in range(_MAX_DEPTH + 1):
        if not cur:
            break
        out.append(cur)
        cut = cur.rfind("/")
        if cut < 0:
            break
        cur = cur[:cut]
    return out


class ArrClient:
    def __init__(
        self,
        kind: str,
        base_url: str,
        api_key: str,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if kind not in ("radarr", "sonarr"):
            raise ArrError(f"Unknown arr kind: {kind}")
        self.kind = kind
        self.base_url = normalize_base_url(base_url)
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self._transport = transport
        self._resource = "movie" if kind == "radarr" else "series"
        self._command = ("RescanMovie", "movieId") if kind == "radarr" else ("RescanSeries", "seriesId")

    def _check(self) -> None:
        if not self.base_url:
            raise ArrError(f"{self.kind.title()} URL is not configured.")
        if not self.api_key:
            raise ArrError(f"{self.kind.title()} API key is not configured.")

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key, "Accept": "application/json"}

    async def _get(self, path: str, params: dict | None = None) -> list | dict:
        self._check()
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            try:
                resp = await client.get(self.base_url + path, headers=self._headers(), params=params)
            except httpx.HTTPError as exc:
                raise ArrError(f"Could not reach {self.kind.title()} at {self.base_url}: {exc}") from exc
            return self._parse(resp, path)

    async def _post(self, path: str, json: dict) -> dict:
        self._check()
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            try:
                resp = await client.post(self.base_url + path, headers=self._headers(), json=json)
            except httpx.HTTPError as exc:
                raise ArrError(f"Could not reach {self.kind.title()} at {self.base_url}: {exc}") from exc
            return self._parse(resp, path) or {}

    async def _put(self, path: str, json) -> list | dict:
        self._check()
        async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
            try:
                resp = await client.put(self.base_url + path, headers=self._headers(), json=json)
            except httpx.HTTPError as exc:
                raise ArrError(f"Could not reach {self.kind.title()} at {self.base_url}: {exc}") from exc
            return self._parse(resp, path) or {}

    def _parse(self, resp: httpx.Response, path: str) -> list | dict:
        if resp.status_code == 401:
            raise ArrError(f"Unauthorized — check the {self.kind.title()} API key.")
        if resp.status_code >= 400:
            raise ArrError(f"{self.kind.title()} returned HTTP {resp.status_code} for {path}.")
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    async def movie_by_tmdb(self, tmdb: str) -> list:
        """Radarr only: the library movie(s) with this TMDb id (empty if none)."""
        if self.kind != "radarr" or not tmdb:
            return []
        result = await self._get("/api/v3/movie", params={"tmdbId": tmdb})
        return result if isinstance(result, list) else []

    async def lookup(self, term: str) -> list:
        """Radarr/Sonarr's TMDb/TVDB search, including in-library results."""
        result = await self._get(
            f"/api/v3/{self._resource}/lookup", params={"term": term}
        )
        return result if isinstance(result, list) else []

    async def series(self) -> list:
        """Sonarr only: every series (used to build the path index)."""
        result = await self._get("/api/v3/series")
        return result if isinstance(result, list) else []

    async def movies(self) -> list:
        """Radarr only: every movie (used to build the language index)."""
        result = await self._get("/api/v3/movie")
        return result if isinstance(result, list) else []

    async def languages(self) -> list:
        """Every language resource the app knows (``{id, name, nameLower}``)."""
        result = await self._get("/api/v3/language")
        return result if isinstance(result, list) else []

    async def files(self, arr_id: int) -> list:
        """The media files of one movie (Radarr) or series (Sonarr)."""
        if self.kind == "radarr":
            path, param = "/api/v3/moviefile", "movieId"
        else:
            path, param = "/api/v3/episodefile", "seriesId"
        result = await self._get(path, params={param: int(arr_id)})
        return result if isinstance(result, list) else []

    async def put_file(self, file_id: int, payload: dict) -> list | dict:
        """Replace one movie/episode file resource (only ``languages`` changes).

        Radarr updates a movie file by id. Sonarr's by-id PUT only writes the
        quality and release fields, so its language change goes through the
        bulk endpoint as a one-item list.
        """
        if self.kind == "radarr":
            return await self._put(f"/api/v3/moviefile/{int(file_id)}", payload)
        return await self._put("/api/v3/episodefile/bulk", [payload])

    async def rescan(self, arr_id: int) -> dict:
        name, id_field = self._command
        return await self._post("/api/v3/command", {"name": name, id_field: int(arr_id)})


# ---- shared state -----------------------------------------------------------
# The Sonarr series index (path -> series) is cached in memory for _SERIES_TTL;
# it only changes when series are added/removed in Sonarr, which is rare.

_series_cache: dict[tuple[str, str, str], tuple[float, dict[str, dict]]] = {}

# Radarr original languages, indexed by TMDb id and mapped movie folder.
_movie_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}

# Language resources by lowercased display name, also cached hourly.
_language_cache: dict[tuple[str, str, str], tuple[float, dict[str, dict]]] = {}


def configured(kind: str) -> bool:
    """True when the URL and API key for ``kind`` are both set."""
    if kind == "radarr":
        return bool(config.settings.radarr_url and config.settings.radarr_api_key)
    if kind == "sonarr":
        return bool(config.settings.sonarr_url and config.settings.sonarr_api_key)
    return False


def _settings_for(kind: str) -> tuple[str, str]:
    if kind == "radarr":
        return config.settings.radarr_url, config.settings.radarr_api_key
    return config.settings.sonarr_url, config.settings.sonarr_api_key


def base_url(kind: str) -> str:
    """The configured base URL without the UI search suffix (``""`` if unset)."""
    url, _ = _settings_for(kind)
    return normalize_base_url(url)


def _client(kind: str) -> ArrClient:
    url, key = _settings_for(kind)
    return ArrClient(kind, url, key)


async def _series_index(client: ArrClient) -> dict[str, dict]:
    """The Sonarr series index, cached briefly in memory."""
    cache_key = ("sonarr", client.base_url, client.api_key)
    now = time.monotonic()
    cached = _series_cache.get(cache_key)
    if cached and now - cached[0] < _SERIES_TTL:
        return cached[1]
    items = await client.series()
    index = {
        _norm(s["path"]): s
        for s in items
        if isinstance(s, dict) and s.get("id") and s.get("path")
    }
    _series_cache[cache_key] = (now, index)
    return index


def _match_series(index: dict[str, dict], mapped: str) -> dict | None:
    best, best_len = None, -1
    for spath, series in index.items():
        if _is_ancestor(spath, mapped) and len(spath) > best_len:
            best, best_len = series, len(spath)
    return best


def _original_language_name(item: dict) -> str:
    """Canonical display name of an arr item's ``originalLanguage``, or ``""``."""
    raw = item.get("originalLanguage") if isinstance(item, dict) else None
    if isinstance(raw, dict):
        raw = raw.get("name")
    name = language_name(str(raw or "").strip())
    return "" if name == "Unknown" else name


async def _movie_index(client: ArrClient) -> dict:
    """Radarr original languages keyed by TMDb id and normalized movie folder."""
    cache_key = ("radarr", client.base_url, client.api_key)
    now = time.monotonic()
    cached = _movie_cache.get(cache_key)
    if cached and now - cached[0] < _MOVIE_TTL:
        return cached[1]
    by_tmdb: dict[str, str] = {}
    by_path: dict[str, str] = {}
    for item in await client.movies():
        if not isinstance(item, dict):
            continue
        name = _original_language_name(item)
        if not name:
            continue
        tmdb = str(item.get("tmdbId") or "").strip()
        if tmdb:
            by_tmdb[tmdb] = name
        path = _norm(item.get("path") or "")
        if path:
            by_path[path] = name
    index = {"by_tmdb": by_tmdb, "by_path": by_path}
    _movie_cache[cache_key] = (now, index)
    return index


def _movie_language_for_row(row: dict, index: dict, maps) -> str:
    tmdb = str(row.get("tmdb") or "").strip()
    if tmdb:
        name = index["by_tmdb"].get(tmdb)
        if name:
            return name
    mapped, matched = arr_mapping(row.get("path") or "", maps, "radarr")
    if has_arr_mapping(maps, "radarr") and not matched:
        return ""
    for candidate in _ancestors(mapped):
        name = index["by_path"].get(candidate)
        if name:
            return name
    return ""


def _series_language_for_row(row: dict, index: dict, maps) -> str:
    mapped, matched = arr_mapping(row.get("path") or "", maps, "sonarr")
    if has_arr_mapping(maps, "sonarr") and not matched:
        return ""
    series = _match_series(index, mapped)
    return _original_language_name(series) if series else ""


async def original_languages(rows: list[dict]) -> dict[str, dict]:
    """Map Jellyfin paths to the Radarr/Sonarr original language for each row.

    The arr lists are cached, so a Search page load costs no per-row requests.
    An unconfigured or unreachable app is skipped; rows simply get no language.
    """
    if not rows:
        return {}
    maps = config.settings.path_maps

    async def load_radarr():
        if not configured("radarr"):
            return None
        try:
            return await _movie_index(_client("radarr"))
        except ArrError as exc:
            log("Arr", "WARN", f"Radarr language lookup failed: {exc}")
            return None

    async def load_sonarr():
        if not configured("sonarr"):
            return None
        try:
            return await _series_index(_client("sonarr"))
        except ArrError as exc:
            log("Arr", "WARN", f"Sonarr language lookup failed: {exc}")
            return None

    radarr_index, series_index = await asyncio.gather(load_radarr(), load_sonarr())
    out: dict[str, dict] = {}
    for row in rows:
        path = row.get("path") or ""
        if not path or path in out:
            continue
        kind = row.get("type") or ""
        name = ""
        source = ""
        if radarr_index is not None and kind in ("Movie", "Video"):
            name = _movie_language_for_row(row, radarr_index, maps)
            source = "radarr"
        elif series_index is not None and kind == "Episode":
            name = _series_language_for_row(row, series_index, maps)
            source = "sonarr"
        if not name:
            continue
        out[path] = {
            "name": name,
            "family": language_family(name),
            "source": source,
        }
    return out


async def _find_radarr(client: ArrClient, mapped: str, tmdb: str) -> dict | None:
    """The Radarr movie for ``mapped``, by TMDb id with a path-lookup fallback."""
    if tmdb:
        for item in await client.movie_by_tmdb(tmdb):
            if item.get("id"):
                return item
        return None
    for folder in _ancestors(mapped):
        term = folder.rsplit("/", 1)[-1]
        if not term:
            continue
        for item in await client.lookup(term):
            if item.get("id") and _is_ancestor(item.get("path"), mapped):
                return item
    return None


async def _find_sonarr(client: ArrClient, mapped: str) -> dict | None:
    index = await _series_index(client)
    return _match_series(index, mapped)


async def _language_index(client: ArrClient) -> dict[str, dict]:
    """The app's language resources keyed by lowercased display name."""
    cache_key = (client.kind, client.base_url, client.api_key)
    now = time.monotonic()
    cached = _language_cache.get(cache_key)
    if cached and now - cached[0] < _LANGUAGE_TTL:
        return cached[1]
    index: dict[str, dict] = {}
    for item in await client.languages():
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        name = str(item.get("name") or "").strip()
        if name:
            index[name.casefold()] = item
    _language_cache[cache_key] = (now, index)
    return index


def _language_resources(index: dict[str, dict], codes) -> list[dict]:
    """The app's ``{id, name}`` language list for a set of ISO codes.

    Track tags often are regional (``pt-BR``) or more specific than the app's
    choice (``nob`` vs ``Norwegian``), so a code falls back to its language
    family (``Norwegian``/``Chinese``/``Dutch``) when the exact name is absent.
    Codes the app does not know are left out instead of guessing.
    """
    out: list[dict] = []
    seen: set[int] = set()
    for code in codes or []:
        name = language_name(code)
        item = index.get(name.casefold()) if name != "Unknown" else None
        if item is None:
            family = language_family(code)
            item = index.get(family.casefold()) if family != "Unknown" else None
        if item is None:
            continue
        resource_id = int(item["id"])
        if resource_id in seen:
            continue
        seen.add(resource_id)
        out.append({"id": resource_id, "name": item.get("name") or name})
    return out


async def _set_file_languages(
    client: ArrClient, arr_id: int, mapped: str, codes
) -> str | None:
    """Give the arr file at ``mapped`` the languages of its audio tracks.

    Radarr/Sonarr only set a file's languages at import time; their rescan
    refreshes media info alone. A track edit therefore has to update the file
    resource itself, or the UI keeps showing every language the release name
    implied. Only ``languages`` is changed: the file resource is fetched and
    sent back whole, the way the apps' own UI does it.

    Best-effort: returns an error string for an upstream failure, and ``None``
    when the file was updated, already matched, or could not be mapped.
    """
    wanted = None
    codes = [str(code).strip() for code in codes or [] if str(code).strip()]
    if not codes:
        return None
    try:
        wanted = _language_resources(await _language_index(client), codes)
    except ArrError as exc:
        return str(exc)
    if not wanted:
        return None
    try:
        files = await client.files(arr_id)
    except ArrError as exc:
        return str(exc)
    wanted_ids = sorted(int(language["id"]) for language in wanted)
    for file in files:
        if not isinstance(file, dict) or file.get("id") is None:
            continue
        path = _norm(file.get("path"))
        if path.casefold() != _norm(mapped).casefold():
            continue
        current = file.get("languages") or []
        current_ids = sorted(
            int(language.get("id"))
            for language in current
            if isinstance(language, dict) and language.get("id") is not None
        )
        if current_ids == wanted_ids:
            return None
        file["languages"] = wanted
        try:
            await client.put_file(file["id"], file)
        except ArrError as exc:
            return str(exc)
        names = ", ".join(language["name"] for language in wanted)
        log("Arr", "INFO", f"{client.kind.title()} languages updated ({path}): {names}")
        return None
    log("Arr", "INFO", f"{client.kind.title()} language update skipped: no file at {mapped}")
    return None


async def find_and_rescan(
    kind: str, path: str, tmdb: str = "", languages=None
) -> dict:
    """Resolve ``path`` in ``kind`` and start its rescan.

    ``languages`` is the post-edit audio-track language list (ISO codes). When
    given, the arr file's language list is replaced as well, because a rescan
    never refreshes it.

    Returns ``{"ok": True, "kind", "id", "title"}`` on success, or a dict with
    ``"status"`` of ``"skipped"`` (not configured / no mapping / not in the app)
    or ``"error"`` (upstream failure). A missing item is normal, not a fault.
    """
    if not configured(kind):
        return {"ok": False, "status": "skipped", "reason": "not configured"}
    maps = config.settings.path_maps
    mapped, matched = arr_mapping(path, maps, kind)
    if has_arr_mapping(maps, kind) and not matched:
        return {
            "ok": False,
            "status": "skipped",
            "reason": f"No {kind.title()} path mapping covers this file.",
        }
    client = _client(kind)
    try:
        item = (
            await _find_radarr(client, mapped, tmdb)
            if kind == "radarr"
            else await _find_sonarr(client, mapped)
        )
        if not item:
            return {"ok": False, "status": "skipped", "reason": f"Not in {kind.title()} ({mapped})."}
        await client.rescan(item["id"])
    except ArrError as exc:
        return {"ok": False, "status": "error", "error": str(exc)}
    if languages is not None:
        language_error = await _set_file_languages(client, item["id"], mapped, languages)
        if language_error:
            return {"ok": False, "status": "error", "error": language_error}
    return {
        "ok": True,
        "kind": kind,
        "id": item["id"],
        "title": item.get("title") or item.get("path") or str(item["id"]),
    }


async def sync_file(path: str, old_path: str = "", languages=None) -> str | None:
    """Best-effort Radarr/Sonarr rescan for a changed or deleted file.

    Tries each configured app whose path mapping covers ``path``. ``languages``
    carries the audio-track language codes of an edited file so the arr file's
    language list can be corrected too. Returns a combined error string (only
    for real upstream failures), or ``None`` when every applicable app was
    synced or skipped. Failures never propagate: a file operation must not fail
    because an arr is down.
    """
    tmdb = ""
    try:
        from .jellyfin_id import row_for_path

        row = row_for_path(path) or (row_for_path(old_path) if old_path else None)
        if row:
            tmdb = str(row.get("tmdb") or "")
    except Exception:  # noqa: BLE001 — the arr sync must not depend on the cache
        row = None

    errors: list[str] = []
    for kind in ("radarr", "sonarr"):
        result = await find_and_rescan(kind, path, tmdb, languages=languages)
        if result.get("ok"):
            log("Arr", "INFO", f"{kind.title()} rescan started: {result.get('title')} ({path})")
        elif result.get("status") == "error":
            error = result.get("error") or "failed"
            log("Arr", "WARN", f"{kind.title()} sync failed ({path}): {error}")
            errors.append(f"{kind.title()}: {error}")
        else:
            # Not configured, no mapping, or not in that app — all normal.
            log("Arr", "INFO", f"{kind.title()} sync skipped ({path}): {result.get('reason')}")
    return " ".join(errors) or None


# ---- deep links -------------------------------------------------------------
# The row "Open" menu links straight to a movie/series page when the item is in
# Radarr/Sonarr, and to the app's search page otherwise. Resolving one movie is
# a single tiny request (`?tmdbId=`), so answers are cached for an hour: a page
# of rows costs one batch the first time and nothing afterwards. A miss is
# cached too, so a renamed or removed movie is not re-queried on every render.

_LINK_TTL = 60 * 60
_MAX_LINKS = 250

_link_cache: dict[tuple[str, str, str], tuple[float, str | None]] = {}


async def _movie_link(client: ArrClient, tmdb: str) -> str | None:
    """The Radarr page URL for a TMDb id, or ``None`` when it is not in Radarr."""
    key = ("radarr", client.base_url, tmdb)
    now = time.monotonic()
    cached = _link_cache.get(key)
    if cached and now - cached[0] < _LINK_TTL:
        return cached[1]
    url = None
    for item in await client.movie_by_tmdb(tmdb):
        slug = str(item.get("titleSlug") or "").strip()
        if slug:
            url = f"{client.base_url}/movie/{slug}"
            break
    _link_cache[key] = (now, url)
    return url


def _clean(values) -> list[str]:
    """Deduplicated non-empty strings, in order, capped at _MAX_LINKS."""
    out: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
        if len(out) >= _MAX_LINKS:
            break
    return out


async def movie_links(tmdbs) -> dict[str, str]:
    """TMDb id -> Radarr movie page URL, for the ids that are in Radarr."""
    if not configured("radarr"):
        return {}
    ids = _clean(tmdbs)
    if not ids:
        return {}
    client = _client("radarr")
    gate = asyncio.Semaphore(8)

    async def one(tmdb: str) -> tuple[str, str | None]:
        async with gate:
            try:
                return tmdb, await _movie_link(client, tmdb)
            except ArrError as exc:
                log("Arr", "WARN", f"Radarr link lookup failed ({tmdb}): {exc}")
                return tmdb, None

    results = await asyncio.gather(*(one(t) for t in ids))
    return {t: url for t, url in results if url}


async def series_links(paths) -> dict[str, str]:
    """Jellyfin path -> Sonarr series page URL, for paths inside a known series."""
    if not configured("sonarr"):
        return {}
    wanted = _clean(paths)
    if not wanted:
        return {}
    maps = config.settings.path_maps
    client = _client("sonarr")
    try:
        index = await _series_index(client)
    except ArrError as exc:
        log("Arr", "WARN", f"Sonarr link lookup failed: {exc}")
        return {}
    out: dict[str, str] = {}
    for path in wanted:
        mapped, matched = arr_mapping(path, maps, "sonarr")
        if has_arr_mapping(maps, "sonarr") and not matched:
            continue
        series = _match_series(index, mapped) or {}
        slug = str(series.get("titleSlug") or "").strip()
        if slug:
            out[path] = f"{client.base_url}/series/{slug}"
    return out


def _tmdb_for_path(path: str) -> str:
    """The cached TMDb id for a Jellyfin path, or ``""`` (the cache is optional)."""
    try:
        from .jellyfin_id import row_for_path

        row = row_for_path(path) or {}
    except Exception:  # noqa: BLE001 — a missing cache just means no deep link
        return ""
    return str(row.get("tmdb") or "")


async def movie_links_for_paths(paths) -> dict[str, str]:
    """Jellyfin path -> Radarr movie page URL, for the paths that are movies in Radarr."""
    if not configured("radarr"):
        return {}
    wanted = _clean(paths)
    if not wanted:
        return {}
    tmdbs = {path: _tmdb_for_path(path) for path in wanted}
    found = await movie_links(t for t in tmdbs.values() if t)
    return {path: found[tmdb] for path, tmdb in tmdbs.items() if tmdb in found}


async def links_for_paths(movie_paths, show_paths) -> dict[str, dict[str, str]]:
    """Both link maps for one page of rows: ``{"radarr": {...}, "sonarr": {...}}``.

    Movie rows are looked up by their cached TMDb id, series and episode rows by
    the series folder their path lives in. The keys are the Jellyfin paths, so
    the caller can patch each rendered row without knowing anything else.
    """
    movies, series = await asyncio.gather(
        movie_links_for_paths(movie_paths), series_links(show_paths)
    )
    return {"radarr": movies, "sonarr": series}
