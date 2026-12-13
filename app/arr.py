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
from .logs import log
from .paths import arr_mapping, has_arr_mapping

# How long the Sonarr series list (used to map a file path to a series id) is
# kept in memory before it is refetched. It is small (a few MB), so the cache is
# cheap and spares a full list request on every subtitle rename.
_SERIES_TTL = 30 * 60

# A file path is walked up at most this many levels to find the movie/series
# folder (file → season folder → series folder → library root).
_MAX_DEPTH = 4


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

    async def rescan(self, arr_id: int) -> dict:
        name, id_field = self._command
        return await self._post("/api/v3/command", {"name": name, id_field: int(arr_id)})


# ---- shared state -----------------------------------------------------------
# The Sonarr series index (path -> series) is cached in memory for _SERIES_TTL;
# it only changes when series are added/removed in Sonarr, which is rare.

_series_cache: dict[tuple[str, str, str], tuple[float, dict[str, dict]]] = {}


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


async def find_and_rescan(kind: str, path: str, tmdb: str = "") -> dict:
    """Resolve ``path`` in ``kind`` and start its rescan.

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
    return {
        "ok": True,
        "kind": kind,
        "id": item["id"],
        "title": item.get("title") or item.get("path") or str(item["id"]),
    }


async def sync_file(path: str, old_path: str = "") -> str | None:
    """Best-effort Radarr/Sonarr rescan for a changed or deleted file.

    Tries each configured app whose path mapping covers ``path``. Returns a
    combined error string (only for real upstream failures), or ``None`` when
    every applicable app was synced or skipped. Failures never propagate: a
    file operation must not fail because an arr is down.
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
        result = await find_and_rescan(kind, path, tmdb)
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
