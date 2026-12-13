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


async def test_sync_file_reports_upstream_failures(_configured, monkeypatch):
    async def failing(kind, path, tmdb=""):
        return {"ok": False, "status": "error", "error": "Could not reach Radarr."}

    monkeypatch.setattr(arr, "find_and_rescan", failing)
    error = await arr.sync_file("/Filmer/a.mkv")
    assert "Radarr: Could not reach Radarr." in error
    assert "Sonarr: Could not reach Radarr." in error


async def test_sync_file_is_quiet_when_skipped(_configured, monkeypatch):
    async def skipping(kind, path, tmdb=""):
        return {"ok": False, "status": "skipped", "reason": "not in app"}

    monkeypatch.setattr(arr, "find_and_rescan", skipping)
    assert await arr.sync_file("/Filmer/a.mkv") is None


async def test_arr_rescan_route_resolves_a_movie(monkeypatch):
    from app.media import api_arr_rescan

    async def fake_find(kind, path, tmdb=""):
        return {"ok": True, "kind": kind, "id": 3004, "title": "2 Guns"}

    monkeypatch.setattr(arr, "find_and_rescan", fake_find)

    resp = await api_arr_rescan(kind="radarr", path="/Filmer/2 Guns/a.mkv", user="tester")

    data = json.loads(resp.body)
    assert data["ok"] is True
    assert data["title"] == "2 Guns"


async def test_arr_rescan_route_reports_a_missing_item(monkeypatch):
    from app.media import api_arr_rescan

    async def fake_find(kind, path, tmdb=""):
        return {"ok": False, "status": "skipped", "reason": "Not in Radarr (/movies/a.mkv)."}

    monkeypatch.setattr(arr, "find_and_rescan", fake_find)

    resp = await api_arr_rescan(kind="radarr", path="/Filmer/a.mkv", user="tester")

    assert resp.status_code == 404
    assert json.loads(resp.body)["error"] == "Not in Radarr (/movies/a.mkv)."


async def test_arr_rescan_route_rejects_a_bad_kind():
    from app.media import api_arr_rescan

    resp = await api_arr_rescan(kind="lidarr", path="/x", user="tester")

    assert resp.status_code == 400
