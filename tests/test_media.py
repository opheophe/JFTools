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
    })
    assert d["name"] == "Dune"
    assert d["overview"] == "A mythic hero."
    assert d["runtime_s"] == 1560
    assert d["studios"] == ["Legendary"]
    assert d["directors"] == ["Denis V."]
    assert d["cast"] == ["Timothée C."]
    assert d["images"]["primary"] == {"item_id": "m1", "tag": "p"}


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

    async def scan_paths(self, paths, deleted=None):
        self.scans.append(paths)
        if deleted:
            self.deleted.append(deleted)

    async def refresh_item(self, item_id):
        self.refreshed.append(item_id)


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

    async def fake_sync(path, old_path=""):
        calls["path"] = path
        calls["old_path"] = old_path
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    error = await media.sync_path("/Media/Movie.mkv")

    assert error is None
    assert calls == {"path": "/Media/Movie.mkv", "old_path": ""}


async def test_sync_path_merges_arr_errors(monkeypatch):
    from app.jellyfin_id import _state

    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)
    monkeypatch.setitem(_state, "rows", [])

    async def fake_sync(path, old_path=""):
        return "Radarr: offline"

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    assert await media.sync_path("/Media/Movie.mkv") == "Radarr: offline"


async def test_sync_deleted_reports_the_path_as_deleted(monkeypatch):
    fake = _FakeJellyfin()
    monkeypatch.setattr("app.jellyfin.client.get_client", lambda: fake)

    async def fake_sync(path, old_path=""):
        return None

    monkeypatch.setattr("app.arr.sync_file", fake_sync)

    error = await media.sync_deleted("/Media/Movie.mkv")

    assert error is None
    assert fake.scans == [[]]
    assert fake.deleted == [["/Media/Movie.mkv"]]
    assert fake.refreshed == []
