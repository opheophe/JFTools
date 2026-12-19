import json

import app.media as media
from app.media import _image_ref, _image_refs, _item_details, _item_label


def test_item_label_episode_prefixes_series():
    assert _item_label({"Type": "Episode", "Name": "Pilot", "SeriesName": "Show"}) == "Show — Pilot"


def test_item_label_episode_code_when_requested():
    ep = {
        "Type": "Episode", "Name": "Pilot", "SeriesName": "Show",
        "ParentIndexNumber": 2, "IndexNumber": 14,
    }
    assert _item_label(ep, episode=True) == "Show — S02E14 — Pilot"
    # Without the numbers it falls back to the plain label.
    assert _item_label({"Type": "Episode", "Name": "Pilot", "SeriesName": "Show"}, episode=True) == "Show — Pilot"
    # Movies never grow an episode code.
    assert _item_label({"Type": "Movie", "Name": "Dune"}, episode=True) == "Dune"


def test_item_label_movie_uses_name():
    assert _item_label({"Type": "Movie", "Name": "Dune"}) == "Dune"


def test_image_ref_uses_series_poster_for_episode():
    np = {"Type": "Episode", "Id": "ep1", "SeriesId": "se1", "SeriesPrimaryImageTag": "t"}
    assert _image_ref(np) == {"item_id": "se1", "tag": "t"}


def test_image_ref_uses_own_primary_for_movie():
    np = {"Type": "Movie", "Id": "m1", "ImageTags": {"Primary": "p"}}
    assert _image_ref(np) == {"item_id": "m1", "tag": "p"}


def test_image_ref_falls_back_to_series_poster():
    np = {"Type": "Episode", "Id": "ep1", "SeriesId": "se1", "SeriesPrimaryImageTag": "t", "ImageTags": {}}
    assert _image_ref(np) == {"item_id": "se1", "tag": "t"}


def test_image_ref_none_without_images():
    assert _image_ref({"Type": "Movie", "Id": "m1", "ImageTags": {}}) is None


def test_image_refs_movie_backdrop_and_still():
    refs = _image_refs({
        "Type": "Movie",
        "Id": "m1",
        "ImageTags": {"Primary": "p"},
        "BackdropImageTags": ["b1"],
        "ThumbImageTags": ["t1"],
    })
    assert refs["primary"] == {"item_id": "m1", "tag": "p"}
    assert refs["backdrop"] == {"item_id": "m1", "tag": "b1"}
    assert refs["thumb"] == {"item_id": "m1", "tag": "t1"}


def test_image_refs_episode_falls_back_to_parent_images():
    refs = _image_refs({
        "Type": "Episode",
        "Id": "ep1",
        "SeriesId": "se1",
        "SeriesPrimaryImageTag": "sp",
        "ParentBackdropItemId": "pb",
        "ParentBackdropImageTags": ["bt"],
        "ParentThumbItemId": "pt",
        "ParentThumbImageTags": ["tt"],
    })
    assert refs["primary"] == {"item_id": "se1", "tag": "sp"}
    assert refs["backdrop"] == {"item_id": "pb", "tag": "bt"}
    assert refs["thumb"] == {"item_id": "pt", "tag": "tt"}


def test_item_details_shapes_fields():
    d = _item_details({
        "Id": "m1",
        "Type": "Movie",
        "Name": "Dune",
        "ProductionYear": 2021,
        "Overview": "  A mythic hero.  ",
        "Genres": ["Sci-Fi", "Adventure"],
        "CommunityRating": 8.15,
        "CriticRating": 83,
        "OfficialRating": "PG-13",
        "RunTimeTicks": 15_600_000_000,
        "Studios": [{"Name": "Legendary"}],
        "People": [
            {"Name": "Denis V.", "Type": "Director"},
            {"Name": "Timothée C.", "Type": "Actor"},
        ],
        "ImageTags": {"Primary": "p"},
        "ProviderIds": {"Imdb": "tt1160419"},
    })
    assert d["name"] == "Dune"
    assert d["overview"] == "A mythic hero."
    assert d["runtime_s"] == 1560
    assert d["studios"] == ["Legendary"]
    assert d["directors"] == ["Denis V."]
    assert d["cast"] == ["Timothée C."]
    assert d["images"]["primary"] == {"item_id": "m1", "tag": "p"}
    assert d["imdb"] == "tt1160419"


def test_item_details_without_an_imdb_id():
    d = _item_details({"Type": "Movie", "Name": "Unknown"})
    assert d["imdb"] == ""


def test_item_details_episode_numbering():
    d = _item_details({"Type": "Episode", "Name": "Pilot", "SeriesName": "Show", "ParentIndexNumber": 1, "IndexNumber": 3})
    assert (d["series"], d["season"], d["episode"]) == ("Show", 1, 3)
    assert d["overview"] == ""
    assert d["runtime_s"] == 0


class _FakeJellyfin:
    def __init__(self):
        self.scans = []
        self.deleted = []
        self.refreshed = []
        self.fetched = []
        self.item = None

    async def scan_paths(self, paths, deleted=None):
        self.scans.append(paths)
        if deleted:
            self.deleted.append(deleted)

    async def refresh_item(self, item_id):
        self.refreshed.append(item_id)

    async def get_users(self):
        return [{"Id": "u1", "Policy": {"IsAdministrator": True}}]

    async def get_item_any(self, item_id, fields="", user_id=""):
        self.fetched.append(item_id)
        return dict(self.item or {}, Id=item_id)


async def test_sync_path_scans_and_refreshes_the_cached_item(monkeypatch):
    from app.jellyfin_id import _state

    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)
    monkeypatch.setitem(_state, "rows", [{"path": "/Media/Movie.mkv", "id": "i1"}])

    error = await media.sync_path("/Media/Movie.mkv")

    assert error is None
    assert fake.scans == [["/Media/Movie.mkv"]]
    assert fake.deleted == []
    assert fake.refreshed == ["i1"]


async def test_sync_path_reports_a_renamed_path_as_deleted(monkeypatch):
    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    error = await media.sync_path(
        "/Media/Movie (2021).mkv", "i1", old_path="/Media/Movie (2020).mkv"
    )

    assert error is None
    assert fake.scans == [["/Media/Movie (2021).mkv"]]
    assert fake.deleted == [["/Media/Movie (2020).mkv"]]
    assert fake.refreshed == ["i1"]


async def test_sync_path_accepts_an_explicit_item_id(monkeypatch):
    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    error = await media.sync_path("/Media/Movie.mkv", "i2")

    assert error is None
    assert fake.refreshed == ["i2"]


async def test_sync_path_reports_either_failure(monkeypatch):
    class Offline(_FakeJellyfin):
        async def scan_paths(self, paths, deleted=None):
            raise media.JellyfinError("scan offline")

        async def refresh_item(self, item_id):
            raise media.JellyfinError("refresh offline")

    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: Offline())

    error = await media.sync_path("/Media/Movie.mkv", "i1")

    assert "scan offline" in error
    assert "refresh offline" in error


async def test_sync_path_also_rescans_the_arrs(monkeypatch):
    from app.jellyfin_id import _state

    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)
    monkeypatch.setitem(_state, "rows", [])

    calls = {}

    async def fake_sync(path, old_path="", languages=None):
        calls["path"] = path
        calls["old_path"] = old_path
        calls["languages"] = languages
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    error = await media.sync_path("/Media/Movie.mkv")

    assert error is None
    assert calls == {
        "path": "/Media/Movie.mkv", "old_path": "", "languages": None
    }


async def test_sync_path_forwards_the_edited_languages(monkeypatch):
    from app.jellyfin_id import _state

    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)
    monkeypatch.setitem(_state, "rows", [])

    calls = {}

    async def fake_sync(path, old_path="", languages=None):
        calls["languages"] = languages
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    error = await media.sync_path("/Media/Movie.mkv", "i1", languages=["swe"])

    assert error is None
    assert calls == {"languages": ["swe"]}


async def test_sync_path_merges_arr_errors(monkeypatch):
    from app.jellyfin_id import _state

    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)
    monkeypatch.setitem(_state, "rows", [])

    async def fake_sync(path, old_path="", languages=None):
        return "Radarr: offline"

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    assert await media.sync_path("/Media/Movie.mkv") == "Radarr: offline"


async def test_sync_deleted_reports_the_path_as_deleted(monkeypatch):
    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    async def fake_sync(path, old_path="", languages=None):
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    error = await media.sync_deleted("/Media/Movie.mkv")

    assert error is None
    assert fake.scans == [[]]
    assert fake.deleted == [["/Media/Movie.mkv"]]
    assert fake.refreshed == []


# ---- missing files on sync ---------------------------------------------------


def test_path_presence_reports_present_and_missing(tmp_path, monkeypatch):
    from app.config import config

    movie_dir = tmp_path / "Movies"
    movie_dir.mkdir()
    present = movie_dir / "Movie.mkv"
    present.write_bytes(b"x")
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])

    assert media._path_presence("/Filmer/Movies/Movie.mkv") == "present"
    assert media._path_presence("/Filmer/Movies/Gone.mkv") == "missing"
    # An unreachable folder says nothing about the file.
    assert media._path_presence("/Elsewhere/Movies/Gone.mkv") == "unknown"


async def test_api_media_sync_drops_a_missing_cached_row(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(
        _state,
        "rows",
        [
            {"path": "/Filmer/Movies/Gone.mkv", "id": "i1", "file": "Gone.mkv"},
            {"path": "/Filmer/Movies/Kept.mkv", "id": "i2", "file": "Kept.mkv"},
        ],
    )
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")
    import app.scan_store as scan_store

    monkeypatch.setattr(
        scan_store,
        "_state",
        {
            "files": {
                "/Filmer/Movies/Gone.mkv": {"scanned": True},
                "/Filmer/Movies/Kept.mkv": {"scanned": True},
            },
            "ok": ["/Filmer/Movies/Gone.mkv"],
            "full_scan_at": None,
            "change_scan_at": None,
            "legacy": False,
        },
    )
    monkeypatch.setattr(scan_store, "_SCANS_FILE", tmp_path / "scans.json")

    fake = _FakeJellyfin()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    calls = {}

    async def fake_sync_file(path, old_path="", languages=None):
        calls["path"] = path
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync_file)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Gone.mkv", "i1")).body)

    assert data["ok"] is True
    assert data["missing"] is True
    assert data["removed"] is True
    assert [r["path"] for r in _state["rows"]] == ["/Filmer/Movies/Kept.mkv"]
    assert fake.scans == [[]]
    assert fake.deleted == [["/Filmer/Movies/Gone.mkv"]]
    assert fake.refreshed == []
    assert calls == {"path": "/Filmer/Movies/Gone.mkv"}
    assert _state["marks"] == set()
    assert list(scan_store._state["files"]) == ["/Filmer/Movies/Kept.mkv"]
    assert scan_store._state["ok"] == []


async def test_api_media_sync_refreshes_an_existing_file(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    (folder / "Movie.mkv").write_bytes(b"x")
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(
        _state,
        "rows",
        [
            {
                "path": "/Filmer/Movies/Movie.mkv",
                "id": "i1",
                "file": "Movie.mkv",
                "name": "Old name",
                "display": "Old name",
                "favorited_by": ["bjoda"],
            }
        ],
    )
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")
    monkeypatch.setattr(media, "_any_user_id", "u1")

    fake = _FakeJellyfin()
    fake.item = {
        "Id": "i1",
        "Type": "Movie",
        "Path": "/Filmer/Movies/Movie.mkv",
        "Name": "New name",
        "ProductionYear": 2026,
        "ProviderIds": {"Tmdb": "123", "Imdb": "tt1"},
        "MediaSources": [
            {
                "Container": "mkv",
                "MediaStreams": [
                    {"Type": "Video", "Codec": "hevc", "Profile": "Main", "Width": 1920, "Height": 1080},
                    {"Type": "Audio", "Codec": "aac", "Channels": 2, "Language": "eng"},
                ],
            }
        ],
    }
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Movie.mkv", "i1")).body)

    assert data["ok"] is True
    assert "missing" not in data
    assert fake.refreshed == ["i1"]
    assert fake.fetched == ["i1"]
    assert fake.deleted == []
    assert data["row"]["display"] == "New name (2026)"
    assert data["row"]["tmdb"] == "123"
    assert data["row"]["fmt"]["v"]["c"] == "hevc"
    row = _state["rows"][0]
    assert row["display"] == "New name (2026)"
    assert row["tmdb"] == "123"
    assert row["fmt"]["v"]["c"] == "hevc"
    assert row["favorited_by"] == ["bjoda"]


async def test_api_media_sync_waits_for_an_async_refresh_to_settle(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    (folder / "Movie.mkv").write_bytes(b"x")
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(
        _state,
        "rows",
        [
            {
                "path": "/Filmer/Movies/Movie.mkv",
                "id": "i1",
                "file": "Movie.mkv",
                "name": "Old name",
                "display": "Old name (2026)",
                "tmdb": "123",
                "fmt": {"c": "mkv", "v": {"c": "h264"}, "a": []},
                "favorited_by": ["bjoda"],
            }
        ],
    )
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")
    monkeypatch.setattr(media, "_any_user_id", "u1")
    monkeypatch.setattr(media, "_REFRESH_POLL_INTERVAL", 0)
    monkeypatch.setattr(media, "_REFRESH_POLL_TIMEOUT", 1)

    stale = {
        "Id": "i1",
        "Type": "Movie",
        "Path": "/Filmer/Movies/Movie.mkv",
        "Name": "Movie.mkv",
        "ProviderIds": {},
        "MediaSources": [{"Container": "mkv", "MediaStreams": []}],
    }
    fresh = {
        "Id": "i1",
        "Type": "Movie",
        "Path": "/Filmer/Movies/Movie.mkv",
        "Name": "New name",
        "ProductionYear": 2026,
        "ProviderIds": {"Tmdb": "456", "Imdb": "tt2"},
        "MediaSources": [
            {
                "Container": "mkv",
                "MediaStreams": [
                    {"Type": "Video", "Codec": "hevc", "Profile": "Main", "Width": 1920, "Height": 1080},
                    {"Type": "Audio", "Codec": "aac", "Channels": 2, "Language": "eng"},
                ],
            }
        ],
    }

    class SequenceJellyfin(_FakeJellyfin):
        async def get_item_any(self, item_id, fields="", user_id=""):
            self.fetched.append(item_id)
            return dict(stale if len(self.fetched) == 1 else fresh)

    fake = SequenceJellyfin()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Movie.mkv", "i1")).body)

    assert data["ok"] is True
    assert fake.fetched == ["i1", "i1"]
    assert data["row"]["display"] == "New name (2026)"
    assert data["row"]["tmdb"] == "456"
    assert data["row"]["fmt"]["v"]["c"] == "hevc"
    row = _state["rows"][0]
    assert row["display"] == "New name (2026)"
    assert row["tmdb"] == "456"
    assert row["favorited_by"] == ["bjoda"]


def test_update_cached_item_keeps_values_missing_from_a_partial_response(monkeypatch, tmp_path):
    from app.jellyfin_id import _state

    monkeypatch.setitem(
        _state,
        "rows",
        [
            {
                "path": "/Filmer/Movies/Movie.mkv",
                "id": "i1",
                "file": "Movie.mkv",
                "name": "Kept",
                "display": "Kept (2026)",
                "tmdb": "123",
                "fmt": {"c": "mkv", "v": {"c": "h264"}, "a": []},
                "favorited_by": ["bjoda"],
            }
        ],
    )
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")

    from app import jellyfin_id

    updated = jellyfin_id.update_cached_item(
        "i1",
        {"Id": "i1", "Path": "/Filmer/Movies/Movie.mkv", "MediaSources": [{"Container": "mkv", "MediaStreams": []}]},
    )

    assert updated["name"] == "Kept"
    assert updated["display"] == "Kept (2026)"
    assert updated["tmdb"] == "123"
    assert updated["fmt"]["v"]["c"] == "h264"
    assert updated["favorited_by"] == ["bjoda"]


async def test_api_media_sync_keeps_refresh_success_if_cache_update_fails(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    (folder / "Movie.mkv").write_bytes(b"x")
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(_state, "rows", [{"path": "/Filmer/Movies/Movie.mkv", "id": "i1"}])
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr(media, "_any_user_id", "u1")
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")

    class NoFetch(_FakeJellyfin):
        async def get_item_any(self, item_id, fields="", user_id=""):
            raise media.JellyfinError("read offline")

    fake = NoFetch()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Movie.mkv", "i1")).body)

    assert data["ok"] is True
    assert fake.refreshed == ["i1"]
    assert data["row"]["path"] == "/Filmer/Movies/Movie.mkv"


async def test_api_media_sync_drops_a_stale_jellyfin_item(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    (folder / "Movie.mkv").write_bytes(b"x")
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(_state, "rows", [{"path": "/Filmer/Movies/Movie.mkv", "id": "i1"}])
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")

    class MissingItem(_FakeJellyfin):
        async def refresh_item(self, item_id):
            raise media.JellyfinError("Jellyfin returned HTTP 404 for /Items/i1/Refresh.", status=404)

    fake = MissingItem()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Movie.mkv", "i1")).body)

    assert data["ok"] is True
    assert data["missing"] is True
    assert data["stale"] is True
    assert _state["rows"] == []
    assert fake.scans == [["/Filmer/Movies/Movie.mkv"]]
    assert fake.deleted == []


async def test_api_media_sync_missing_keeps_arr_failure_as_warning(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(_state, "rows", [{"path": "/Filmer/Movies/Gone.mkv", "id": "i1"}])
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")

    fake = _FakeJellyfin()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    async def fake_sync_file(path, old_path="", languages=None):
        return "Radarr: offline"

    monkeypatch.setattr("app.arr.sync_file", fake_sync_file)

    data = json.loads((await media.api_media_sync("/Filmer/Movies/Gone.mkv", "i1")).body)

    assert data["ok"] is True
    assert data["missing"] is True
    assert data["removed"] is True
    assert "Radarr: offline" in data["message"]
    assert _state["rows"] == []


async def test_api_media_rescan_drops_a_missing_cached_row(monkeypatch, tmp_path):
    from app.config import config
    from app.jellyfin_id import _state

    folder = tmp_path / "Movies"
    folder.mkdir()
    monkeypatch.setattr(config._settings, "path_maps", [{"from": "/Filmer", "to": str(tmp_path)}])
    monkeypatch.setitem(_state, "rows", [{"path": "/Filmer/Movies/Gone.mkv", "id": "i1"}])
    monkeypatch.setitem(_state, "marks", set())
    monkeypatch.setattr("app.jellyfin_id._ID_FILE", tmp_path / "jellyfin_id.json")

    fake = _FakeJellyfin()
    monkeypatch.setattr(media, "get_client", lambda: fake)
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    async def fake_sync_file(path, old_path="", languages=None):
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync_file)

    data = json.loads((await media.api_media_rescan("/Filmer/Movies/Gone.mkv")).body)

    assert data["ok"] is True
    assert data["missing"] is True
    assert data["removed"] is True
    assert _state["rows"] == []
    assert fake.scans == [[]]
    assert fake.deleted == [["/Filmer/Movies/Gone.mkv"]]


# ---- the hover popup --------------------------------------------------------


class _ItemClient:
    """A Jellyfin client stand-in that returns one item."""

    def __init__(self, item):
        self.item = item

    async def get_users(self):
        return [{"Id": "u1", "Policy": {"IsAdministrator": True}}]

    async def get_item_any(self, item_id, fields, user_id):
        return dict(self.item, Id=item_id)


def _arr_configured(monkeypatch):
    monkeypatch.setattr(media.config._settings, "radarr_url", "http://h:7878")
    monkeypatch.setattr(media.config._settings, "radarr_api_key", "rk")
    monkeypatch.setattr(media.config._settings, "sonarr_url", "http://h:8989")
    monkeypatch.setattr(media.config._settings, "sonarr_api_key", "sk")
    monkeypatch.setattr(media, "_any_user_id", "u1")


async def test_api_item_links_a_movie_to_its_radarr_page(monkeypatch):
    from app import arr

    _arr_configured(monkeypatch)
    item = {"Name": "2 Guns", "Type": "Movie", "Path": "/Filmer/2 Guns/a.mkv"}
    monkeypatch.setattr(media, "get_client", lambda: _ItemClient(item))

    async def fake_links(movies, shows):
        assert movies == ["/Filmer/2 Guns/a.mkv"]
        assert shows == []
        return {"radarr": {"/Filmer/2 Guns/a.mkv": "http://h:7878/movie/136400"}, "sonarr": {}}

    monkeypatch.setattr(arr, "links_for_paths", fake_links)

    data = json.loads((await media.api_item("abc123", None, user="tester")).body)

    assert data["radarr_url"] == "http://h:7878"
    assert data["radarr_link"] == "http://h:7878/movie/136400"
    assert data["sonarr_link"] == ""


async def test_api_item_links_an_episode_to_its_sonarr_series(monkeypatch):
    from app import arr

    _arr_configured(monkeypatch)
    item = {
        "Name": "The British 'ave Come",
        "Type": "Episode",
        "SeriesName": "Blackadder",
        "Path": "/Serier/Blackadder/Season 1/a.mkv",
    }
    monkeypatch.setattr(media, "get_client", lambda: _ItemClient(item))

    async def fake_links(movies, shows):
        assert shows == ["/Serier/Blackadder/Season 1/a.mkv"]
        return {"radarr": {}, "sonarr": {shows[0]: "http://h:8989/series/blackadder"}}

    monkeypatch.setattr(arr, "links_for_paths", fake_links)

    data = json.loads((await media.api_item("abc123", None, user="tester")).body)

    assert data["sonarr_url"] == "http://h:8989"
    assert data["sonarr_link"] == "http://h:8989/series/blackadder"


async def test_api_item_opens_even_when_the_arr_lookup_fails(monkeypatch):
    from app import arr

    _arr_configured(monkeypatch)
    item = {"Name": "2 Guns", "Type": "Movie", "Path": "/Filmer/2 Guns/a.mkv"}
    monkeypatch.setattr(media, "get_client", lambda: _ItemClient(item))

    async def broken(movies, shows):
        raise arr.ArrError("offline")

    monkeypatch.setattr(arr, "links_for_paths", broken)

    data = json.loads((await media.api_item("abc123", None, user="tester")).body)

    assert data["ok"] is True
    assert data["radarr_link"] == ""
    # The client still has a base URL to build the search page from.
    assert data["radarr_url"] == "http://h:7878"

