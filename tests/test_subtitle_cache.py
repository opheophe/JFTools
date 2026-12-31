import json
import os
import time

import app.subtitle_cache as cache


def test_download_cache_round_trip_and_expiry(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_cache_dir", lambda: tmp_path / "subtitle_cache")

    cache.store_download(11, "en", ".srt", b"hello")
    assert cache.has_download(11, "en", ".srt") is True
    assert cache.get_download(11, "en", ".srt") == b"hello"

    path = cache._download_path(11, "en", ".srt")
    old = time.time() - cache.SUBTITLE_CACHE_MAX_AGE - 1
    os.utime(path, (old, old))

    assert cache.has_download(11, "en", ".srt") is False
    assert not path.exists()
    assert cache.get_download(11, "en", ".srt") is None


def test_previous_versions_store_list_read_delete(monkeypatch, tmp_path):
    cache_dir = tmp_path / "subtitle_cache"
    monkeypatch.setattr(cache, "_cache_dir", lambda: cache_dir)
    video = tmp_path / "Movie.mkv"
    video.write_bytes(b"video")

    version_id = cache.store_previous(
        "/Media/Movie.mkv", str(video), "Movie.en.srt", b"original"
    )

    versions = cache.list_versions("/Media/Movie.mkv", str(video))
    assert [v["id"] for v in versions] == [version_id]
    assert versions[0]["file"] == "Movie.en.srt"
    assert versions[0]["size"] == len(b"original")

    meta, content = cache.read_version("/Media/Movie.mkv", str(video), version_id)
    assert meta["filename"] == "Movie.en.srt"
    assert content == b"original"

    cache.delete_version("/Media/Movie.mkv", str(video), version_id)
    assert cache.list_versions("/Media/Movie.mkv", str(video)) == []
    assert cache.read_version("/Media/Movie.mkv", str(video), version_id) is None


def test_previous_versions_expire_and_are_pruned(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_cache_dir", lambda: tmp_path / "subtitle_cache")
    video = tmp_path / "Movie.mkv"
    video.write_bytes(b"video")
    version_id = cache.store_previous(
        "/Media/Movie.mkv", str(video), "Movie.en.srt", b"original"
    )
    folder = cache._versions_dir() / cache._video_key(str(video))
    meta_path = folder / f"{version_id}.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["saved_at"] = time.time() - cache.SUBTITLE_CACHE_MAX_AGE - 1
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert cache.list_versions("/Media/Movie.mkv", str(video)) == []
    assert cache.read_version("/Media/Movie.mkv", str(video), version_id) is None


def test_previous_versions_are_not_returned_for_another_video(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_cache_dir", lambda: tmp_path / "subtitle_cache")
    one = tmp_path / "One.mkv"
    two = tmp_path / "Two.mkv"
    one.write_bytes(b"1")
    two.write_bytes(b"2")
    version_id = cache.store_previous(
        "/Media/One.mkv", str(one), "One.en.srt", b"original"
    )

    assert cache.list_versions("/Media/Two.mkv", str(two)) == []
    assert cache.read_version("/Media/Two.mkv", str(two), version_id) is None
