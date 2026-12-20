"""Radarr/Sonarr client: URL normalisation, rescan commands, path sync."""
import json

import httpx
import pytest

from app import arr
from app.config import config


def test_normalize_base_url_strips_the_search_link():
    assert arr.normalize_base_url("http://h:7878/add/new?term=") == "http://h:7878"
    assert arr.normalize_base_url("http://h:8989/add/new?term=x") == "http://h:8989"
    assert arr.normalize_base_url("http://h:7878") == "http://h:7878"
    assert arr.normalize_base_url("http://h:7878/") == "http://h:7878"
    assert arr.normalize_base_url("http://h/radarr/add/new?term=") == "http://h/radarr"
    assert arr.normalize_base_url("") == ""
    # A malformed host is kept as typed instead of raising on save.
    assert arr.normalize_base_url("http://[::1") == "http://[::1"


def test_is_ancestor_uses_path_boundaries():
    assert arr._is_ancestor("/movies/2 Guns", "/movies/2 Guns/file.mkv") is True
    assert arr._is_ancestor("/movies/2 Guns", "/movies/2 Guns") is True
    assert arr._is_ancestor("/movies/2 Guns", "/movies/2 Guns Other/file.mkv") is False


def test_ancestors_walks_up_to_the_root():
    assert arr._ancestors("/tv/Show/Season 1/ep.mkv") == [
        "/tv/Show/Season 1/ep.mkv",
        "/tv/Show/Season 1",
        "/tv/Show",
        "/tv",
    ]


def _client(kind, handler):
    return arr.ArrClient(
        kind, "http://h:7878/add/new?term=", "key", transport=httpx.MockTransport(handler)
    )


async def test_radarr_rescan_posts_the_movie_id():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": 5})

    await _client("radarr", handler).rescan(3004)
    assert seen["body"] == {"name": "RescanMovie", "movieId": 3004}


async def test_sonarr_rescan_posts_the_series_id():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": 7})

    await _client("sonarr", handler).rescan(163)
    assert seen["body"] == {"name": "RescanSeries", "seriesId": 163}


async def test_radarr_file_language_update_uses_the_by_id_endpoint():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json={})

    payload = {"id": 6, "languages": [{"id": 18, "name": "Portuguese"}]}
    await _client("radarr", handler).put_file(6, payload)

    assert seen["method"] == "PUT"
    assert seen["url"] == "http://h:7878/api/v3/moviefile/6"
    assert seen["body"] == payload


async def test_sonarr_file_language_update_uses_the_bulk_endpoint():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json=[])

    payload = {"id": 6, "languages": [{"id": 1, "name": "English"}]}
    await _client("sonarr", handler).put_file(6, payload)

    assert seen["method"] == "PUT"
    assert seen["url"] == "http://h:7878/api/v3/episodefile/bulk"
    assert seen["body"] == [payload]


async def test_movie_by_tmdb_uses_the_tmdb_filter():
    def handler(request):
        assert request.url.params["tmdbId"] == "8329"
        return httpx.Response(200, json=[{"id": 1, "title": "[REC]"}])

    items = await _client("radarr", handler).movie_by_tmdb("8329")
    assert items[0]["id"] == 1


async def test_unauthorized_raises_arr_error():
    def handler(request):
        return httpx.Response(401)

    with pytest.raises(arr.ArrError):
        await _client("radarr", handler).lookup("x")


class _FakeArr:
    def __init__(self, kind):
        self.kind = kind
        self.base_url = "http://h"
        self.api_key = "k"
        self.rescanned = []

    async def movie_by_tmdb(self, tmdb):
        return [{"id": 3004, "title": "2 Guns"}] if tmdb == "1671" else []

    async def lookup(self, term):
        return []

    async def series(self):
        return [
            {"id": 163, "title": "Blackadder", "path": "/tv/Blackadder"},
            {"id": 999, "title": "Other", "path": "/tv/Other"},
        ]

    async def rescan(self, arr_id):
        self.rescanned.append(arr_id)
        return {"id": arr_id}


@pytest.fixture
def _configured(monkeypatch):
    monkeypatch.setattr(config._settings, "radarr_url", "http://h:7878/add/new?term=")
    monkeypatch.setattr(config._settings, "radarr_api_key", "rk")
    monkeypatch.setattr(config._settings, "sonarr_url", "http://h:8989/add/new?term=")
    monkeypatch.setattr(config._settings, "sonarr_api_key", "sk")


async def test_find_and_rescan_skips_when_unconfigured(monkeypatch):
    monkeypatch.setattr(config._settings, "radarr_url", "")
    monkeypatch.setattr(config._settings, "radarr_api_key", "")
    monkeypatch.setattr(config._settings, "sonarr_url", "")
    monkeypatch.setattr(config._settings, "sonarr_api_key", "")
    result = await arr.find_and_rescan("radarr", "/Filmer/a.mkv")
    assert result == {"ok": False, "status": "skipped", "reason": "not configured"}


async def test_find_and_rescan_skips_when_the_path_is_unmapped(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [
            {"from": "/Filmer", "to": "/m/Filmer", "radarr": "/movies"},
            {"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"},
        ],
    )
    # Radarr has a mapping configured, but this path only matches Sonarr.
    result = await arr.find_and_rescan("radarr", "/Serier/Show/a.mkv")
    assert result["ok"] is False
    assert result["status"] == "skipped"
    assert "path mapping" in result["reason"]


async def test_find_and_rescan_radarr_by_tmdb(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings, "path_maps", [{"from": "/Filmer", "to": "/m/Filmer", "radarr": "/movies"}]
    )
    fake = _FakeArr("radarr")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan("radarr", "/Filmer/2 Guns (2013)/a.mkv", tmdb="1671")

    assert result["ok"] is True
    assert result["id"] == 3004
    assert fake.rescanned == [3004]


async def test_find_and_rescan_sonarr_by_series_path(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings, "path_maps", [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}]
    )
    fake = _FakeArr("sonarr")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan("sonarr", "/Serier/Blackadder/Season 1/a.mkv")

    assert result["ok"] is True
    assert result["id"] == 163
    assert fake.rescanned == [163]


async def test_find_and_rescan_sonarr_missing_series(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings, "path_maps", [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}]
    )
    fake = _FakeArr("sonarr")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan("sonarr", "/Serier/Unknown Show/a.mkv")

    assert result["ok"] is False
    assert result["status"] == "skipped"
    assert "Not in Sonarr" in result["reason"]


def test_language_resources_map_codes_through_names_and_families():
    index = {
        "portuguese": {"id": 18, "name": "Portuguese"},
        "english": {"id": 1, "name": "English"},
        "norwegian": {"id": 15, "name": "Norwegian"},
        "chinese": {"id": 10, "name": "Chinese"},
    }

    resources = arr._language_resources(
        index, ["por", "eng", "por", "und", "nob", "cmn", "xyz"]
    )

    assert resources == [
        {"id": 18, "name": "Portuguese"},
        {"id": 1, "name": "English"},
        {"id": 15, "name": "Norwegian"},
        {"id": 10, "name": "Chinese"},
    ]


class _FileArr:
    """A client stand-in that serves one movie/episode file resource."""

    def __init__(self, kind="radarr", languages=None):
        self.kind = kind
        self.base_url = "http://h"
        self.api_key = "k"
        self.rescanned = []
        self.puts = []
        self._languages = languages or [
            {"id": 1, "name": "English"},
            {"id": 18, "name": "Portuguese"},
        ]
        self.file = {
            "id": 6,
            "size": 123,
            "mediaInfo": {"audioLanguages": "eng"},
            "languages": [{"id": 5, "name": "Italian"}],
            "path": (
                "/movies/2 Guns (2013)/a.mkv"
                if kind == "radarr"
                else "/tv/Show/Season 1/a.mkv"
            ),
        }

    async def movie_by_tmdb(self, tmdb):
        return [{"id": 3004, "title": "2 Guns"}] if tmdb == "1671" else []

    async def series(self):
        return [{"id": 163, "title": "Show", "path": "/tv/Show"}]

    async def rescan(self, arr_id):
        self.rescanned.append(arr_id)
        return {"id": arr_id}

    async def languages(self):
        return self._languages

    async def files(self, arr_id):
        return [self.file]

    async def put_file(self, file_id, payload):
        self.puts.append((file_id, payload))
        return payload


async def test_find_and_rescan_updates_the_movie_file_languages(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Filmer", "to": "/m/Filmer", "radarr": "/movies"}],
    )
    fake = _FileArr("radarr")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan(
        "radarr", "/Filmer/2 Guns (2013)/a.mkv", tmdb="1671", languages=["por"]
    )

    assert result["ok"] is True
    assert fake.rescanned == [3004]
    assert len(fake.puts) == 1
    file_id, payload = fake.puts[0]
    assert file_id == 6
    assert payload["languages"] == [{"id": 18, "name": "Portuguese"}]
    # Everything else in the fetched resource is sent back untouched.
    assert payload["mediaInfo"] == {"audioLanguages": "eng"}
    assert payload["path"] == "/movies/2 Guns (2013)/a.mkv"


async def test_find_and_rescan_leaves_an_unchanged_language_list_alone(
    _configured, monkeypatch
):
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Filmer", "to": "/m/Filmer", "radarr": "/movies"}],
    )
    fake = _FileArr("radarr")
    fake.file["languages"] = [{"id": 18, "name": "Portuguese"}]
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan(
        "radarr", "/Filmer/2 Guns (2013)/a.mkv", tmdb="1671", languages=["por"]
    )

    assert result["ok"] is True
    assert fake.puts == []


async def test_find_and_rescan_updates_the_episode_file_languages(
    _configured, monkeypatch
):
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}],
    )
    fake = _FileArr("sonarr")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    result = await arr.find_and_rescan(
        "sonarr", "/Serier/Show/Season 1/a.mkv", languages=["eng"]
    )

    assert result["ok"] is True
    assert fake.rescanned == [163]
    assert fake.puts == [(6, fake.file)]
    assert fake.file["languages"] == [{"id": 1, "name": "English"}]


async def test_languages_are_not_updated_without_configuration(monkeypatch):
    monkeypatch.setattr(config._settings, "radarr_url", "")
    monkeypatch.setattr(config._settings, "radarr_api_key", "")
    monkeypatch.setattr(config._settings, "sonarr_url", "")
    monkeypatch.setattr(config._settings, "sonarr_api_key", "")
    called = []
    monkeypatch.setattr(arr, "_client", lambda kind: called.append(kind))

    result = await arr.find_and_rescan(
        "radarr", "/Filmer/a.mkv", languages=["por"]
    )

    assert result == {"ok": False, "status": "skipped", "reason": "not configured"}
    assert called == []


async def test_sync_file_passes_the_edited_languages_to_both_apps(
    _configured, monkeypatch
):
    seen = []

    async def recording(kind, path, tmdb="", languages=None):
        seen.append((kind, languages))
        return {"ok": False, "status": "skipped", "reason": "not in app"}

    monkeypatch.setattr(arr, "find_and_rescan", recording)

    assert await arr.sync_file("/Filmer/a.mkv", languages=["por"]) is None
    assert seen == [("radarr", ["por"]), ("sonarr", ["por"])]


async def test_sync_file_reports_upstream_failures(_configured, monkeypatch):
    async def failing(kind, path, tmdb="", languages=None):
        return {"ok": False, "status": "error", "error": "Could not reach Radarr."}

    monkeypatch.setattr(arr, "find_and_rescan", failing)
    error = await arr.sync_file("/Filmer/a.mkv")
    assert "Radarr: Could not reach Radarr." in error
    assert "Sonarr: Could not reach Radarr." in error


async def test_sync_file_is_quiet_when_skipped(_configured, monkeypatch):
    async def skipping(kind, path, tmdb="", languages=None):
        return {"ok": False, "status": "skipped", "reason": "not in app"}

    monkeypatch.setattr(arr, "find_and_rescan", skipping)
    assert await arr.sync_file("/Filmer/a.mkv") is None


async def test_arr_rescan_route_resolves_a_movie(monkeypatch):
    from app.media import api_arr_rescan

    async def fake_find(kind, path, tmdb="", languages=None):
        return {"ok": True, "kind": kind, "id": 3004, "title": "2 Guns"}

    monkeypatch.setattr(arr, "find_and_rescan", fake_find)

    resp = await api_arr_rescan(kind="radarr", path="/Filmer/2 Guns/a.mkv", user="tester")

    data = json.loads(resp.body)
    assert data["ok"] is True
    assert data["title"] == "2 Guns"


async def test_arr_rescan_route_reports_a_missing_item(monkeypatch):
    from app.media import api_arr_rescan

    async def fake_find(kind, path, tmdb="", languages=None):
        return {"ok": False, "status": "skipped", "reason": "Not in Radarr (/movies/a.mkv)."}

    monkeypatch.setattr(arr, "find_and_rescan", fake_find)

    resp = await api_arr_rescan(kind="radarr", path="/Filmer/a.mkv", user="tester")

    assert resp.status_code == 404
    assert json.loads(resp.body)["error"] == "Not in Radarr (/movies/a.mkv)."


async def test_arr_rescan_route_rejects_a_bad_kind():
    from app.media import api_arr_rescan

    resp = await api_arr_rescan(kind="lidarr", path="/x", user="tester")

    assert resp.status_code == 400


# ---- deep links -------------------------------------------------------------


class _LinkArr:
    """A client stand-in that answers lookups from a fixed table."""

    def __init__(self, base_url="http://h:7878", movies=None):
        self.kind = "radarr"
        self.base_url = base_url
        self.api_key = "k"
        self.movies = movies or {}
        self.asked = []

    async def movie_by_tmdb(self, tmdb):
        self.asked.append(tmdb)
        return self.movies.get(tmdb, [])

    async def series(self):
        return [
            {"id": 163, "title": "Blackadder", "titleSlug": "blackadder", "path": "/tv/Blackadder"},
            {"id": 999, "title": "Other", "titleSlug": "other-show", "path": "/tv/Other"},
        ]


@pytest.fixture(autouse=True)
def _fresh_arr_caches():
    arr._series_cache.clear()
    arr._movie_cache.clear()
    arr._link_cache.clear()
    arr._language_cache.clear()
    yield
    arr._series_cache.clear()
    arr._movie_cache.clear()
    arr._link_cache.clear()
    arr._language_cache.clear()


class _LanguageArr:
    """Fake arr client exposing the language lists only."""

    def __init__(self, kind, fail=False):
        self.kind = kind
        self.fail = fail
        self.calls = 0
        self.base_url = "http://r:7878" if kind == "radarr" else "http://s:8989"
        self.api_key = "k"

    async def movies(self):
        self.calls += 1
        if self.fail:
            raise arr.ArrError("Radarr offline")
        return [
            {
                "id": 1, "tmdbId": 1671, "path": "/movies/2 Guns (2013)",
                "originalLanguage": {"id": 1, "name": "English"},
            },
            {
                "id": 2, "tmdbId": 42, "path": "/movies/Norwegian Film (2020)",
                "originalLanguage": {"id": 2, "name": "Norwegian"},
            },
        ]

    async def series(self):
        self.calls += 1
        if self.fail:
            raise arr.ArrError("Sonarr offline")
        return [
            {
                "id": 163, "path": "/tv/Blackadder",
                "originalLanguage": {"id": 1, "name": "English"},
            },
        ]


async def test_original_languages_maps_movies_and_episodes(_configured, monkeypatch):
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [
            {"from": "/Filmer", "to": "/m/Filmer", "radarr": "/movies"},
            {"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"},
        ],
    )
    fakes = {
        "radarr": _LanguageArr("radarr"),
        "sonarr": _LanguageArr("sonarr"),
    }
    monkeypatch.setattr(arr, "_client", lambda kind: fakes[kind])
    rows = [
        {"type": "Movie", "path": "/Filmer/2 Guns (2013)/a.mkv", "tmdb": "1671"},
        {"type": "Movie", "path": "/Filmer/Norwegian Film (2020)/b.mkv", "tmdb": ""},
        {"type": "Movie", "path": "/Filmer/Unknown/c.mkv", "tmdb": "999999"},
        {"type": "Episode", "path": "/Serier/Blackadder/Season 1/e.mkv"},
        {"type": "Episode", "path": "/Serier/Other/Season 1/e.mkv"},
        {"type": "MusicVideo", "path": "/Filmer/Video/x.mkv"},
    ]

    found = await arr.original_languages(rows)

    assert found["/Filmer/2 Guns (2013)/a.mkv"] == {
        "name": "English", "family": "English", "source": "radarr",
    }
    # Fallback to the movie folder when Jellyfin has no TMDb id.
    assert found["/Filmer/Norwegian Film (2020)/b.mkv"]["name"] == "Norwegian"
    assert found["/Serier/Blackadder/Season 1/e.mkv"] == {
        "name": "English", "family": "English", "source": "sonarr",
    }
    assert "/Filmer/Unknown/c.mkv" not in found
    assert "/Serier/Other/Season 1/e.mkv" not in found
    assert "/Filmer/Video/x.mkv" not in found
    # Second call reuses the cached lists.
    await arr.original_languages(rows)
    assert fakes["radarr"].calls == 1
    assert fakes["sonarr"].calls == 1


async def test_original_languages_tolerates_one_app_failing(_configured, monkeypatch):
    monkeypatch.setattr(arr, "log", lambda *a: None)
    fakes = {
        "radarr": _LanguageArr("radarr", fail=True),
        "sonarr": _LanguageArr("sonarr"),
    }
    monkeypatch.setattr(arr, "_client", lambda kind: fakes[kind])
    rows = [
        {"type": "Movie", "path": "/Filmer/2 Guns (2013)/a.mkv", "tmdb": "1671"},
        {"type": "Episode", "path": "/Serier/Blackadder/Season 1/e.mkv"},
    ]

    found = await arr.original_languages(rows)

    assert list(found) == ["/Serier/Blackadder/Season 1/e.mkv"]


def test_original_language_skips_unknown_or_empty():
    assert arr._original_language_name({"originalLanguage": {"name": "English"}}) == "English"
    assert arr._original_language_name({"originalLanguage": {"name": "Unknown"}}) == ""
    assert arr._original_language_name({}) == ""


def test_base_url_uses_the_plain_setting(_configured):
    assert arr.base_url("radarr") == "http://h:7878"
    assert arr.base_url("sonarr") == "http://h:8989"


def test_base_url_strips_a_legacy_search_suffix(monkeypatch):
    monkeypatch.setattr(config._settings, "radarr_url", "http://h:7878/add/new?term=")
    monkeypatch.setattr(config._settings, "sonarr_url", "")
    assert arr.base_url("radarr") == "http://h:7878"
    assert arr.base_url("sonarr") == ""


async def test_movie_links_build_the_movie_page_and_cache_the_answer(_configured, monkeypatch):
    fake = _LinkArr(movies={"136400": [{"id": 3004, "titleSlug": "136400"}]})
    monkeypatch.setattr(arr, "_client", lambda kind: fake)

    assert await arr.movie_links(["136400"]) == {"136400": "http://h:7878/movie/136400"}
    # A second page of rows does not ask Radarr again, misses included.
    assert await arr.movie_links(["136400", "5"]) == {"136400": "http://h:7878/movie/136400"}
    assert fake.asked == ["136400", "5"]


async def test_movie_links_for_paths_uses_the_cached_tmdb(_configured, monkeypatch):
    fake = _LinkArr(movies={"136400": [{"id": 3004, "titleSlug": "136400"}]})
    monkeypatch.setattr(arr, "_client", lambda kind: fake)
    monkeypatch.setattr(
        arr, "_tmdb_for_path", lambda p: "136400" if p == "/Filmer/2 Guns/a.mkv" else ""
    )

    links = await arr.movie_links_for_paths(["/Filmer/2 Guns/a.mkv", "/Filmer/Unknown/a.mkv"])

    assert links == {"/Filmer/2 Guns/a.mkv": "http://h:7878/movie/136400"}


async def test_series_links_build_the_series_page(_configured, monkeypatch):
    fake = _LinkArr(base_url="http://h:8989")
    monkeypatch.setattr(arr, "_client", lambda kind: fake)
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}],
    )

    links = await arr.series_links(["/Serier/Blackadder/Season 1/a.mkv", "/Filmer/a.mkv"])

    assert links == {"/Serier/Blackadder/Season 1/a.mkv": "http://h:8989/series/blackadder"}


async def test_links_for_paths_combines_both_apps(_configured, monkeypatch):
    fake = _LinkArr(movies={"136400": [{"id": 3004, "titleSlug": "136400"}]})
    monkeypatch.setattr(arr, "_client", lambda kind: fake)
    monkeypatch.setattr(arr, "_tmdb_for_path", lambda p: "136400")
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}],
    )

    links = await arr.links_for_paths(["/Filmer/a.mkv"], ["/Serier/Blackadder/a.mkv"])

    assert links == {
        "radarr": {"/Filmer/a.mkv": "http://h:7878/movie/136400"},
        "sonarr": {"/Serier/Blackadder/a.mkv": "http://h:7878/series/blackadder"},
    }


async def test_links_are_empty_when_the_apps_are_unconfigured(monkeypatch):
    monkeypatch.setattr(config._settings, "radarr_url", "")
    monkeypatch.setattr(config._settings, "radarr_api_key", "")
    monkeypatch.setattr(config._settings, "sonarr_url", "")
    monkeypatch.setattr(config._settings, "sonarr_api_key", "")

    assert await arr.links_for_paths(["/Filmer/a.mkv"], ["/Serier/x/a.mkv"]) == {
        "radarr": {},
        "sonarr": {},
    }


async def test_links_survive_an_arr_error(_configured, monkeypatch):
    class Offline(_LinkArr):
        async def movie_by_tmdb(self, tmdb):
            raise arr.ArrError("offline")

    monkeypatch.setattr(arr, "_client", lambda kind: Offline())
    monkeypatch.setattr(
        config._settings,
        "path_maps",
        [{"from": "/Serier", "to": "/m/Serier", "sonarr": "/tv"}],
    )

    links = await arr.links_for_paths(["/Filmer/a.mkv"], [])

    assert links == {"radarr": {}, "sonarr": {}}


def _json_request(payload):
    """A Starlette request carrying a JSON body, for the route tests."""
    from starlette.requests import Request

    body = json.dumps(payload).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/arr/links",
            "headers": [(b"content-type", b"application/json")],
        },
        receive,
    )


async def test_arr_links_route_answers_with_both_maps(monkeypatch):
    from app.media import api_arr_links

    async def fake_links(movies, shows):
        assert movies == ["/m/a.mkv"]
        assert shows == ["/tv/b.mkv"]
        return {
            "radarr": {"/m/a.mkv": "http://h/movie/1"},
            "sonarr": {"/tv/b.mkv": "http://h/series/2"},
        }

    monkeypatch.setattr(arr, "links_for_paths", fake_links)

    resp = await api_arr_links(
        _json_request({"radarr": ["/m/a.mkv"], "sonarr": ["/tv/b.mkv"]}), user="tester"
    )

    data = json.loads(resp.body)
    assert data == {
        "ok": True,
        "radarr": {"/m/a.mkv": "http://h/movie/1"},
        "sonarr": {"/tv/b.mkv": "http://h/series/2"},
    }


async def test_arr_links_route_ignores_a_malformed_body():
    from app.media import api_arr_links

    resp = await api_arr_links(_json_request(["not", "a", "dict"]), user="tester")

    assert json.loads(resp.body) == {"ok": True, "radarr": {}, "sonarr": {}}


async def test_arr_links_route_keeps_search_links_on_failure(monkeypatch):
    from app.media import api_arr_links

    async def broken(movies, shows):
        raise arr.ArrError("offline")

    monkeypatch.setattr(arr, "links_for_paths", broken)

    resp = await api_arr_links(_json_request({"radarr": ["/m/a.mkv"]}), user="tester")

    assert json.loads(resp.body) == {"ok": True, "radarr": {}, "sonarr": {}}

