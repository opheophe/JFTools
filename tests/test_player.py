"""The player: streaming, subtitle conversion, and the path guards.

Playback is read-only, so these routes need a login but not the File management
setting — but they still must never serve a file outside the media roots.
"""
import asyncio
import json
import os
import subprocess
import time

import httpx
import pytest

from app import player, player_cache, player_hls, player_media
from app.config import config
from app.main import app
from app.web import require_login


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def logged_in():
    app.dependency_overrides[require_login] = lambda: "tester"
    yield
    app.dependency_overrides.pop(require_login, None)


@pytest.fixture
def media_root(tmp_path, monkeypatch):
    """One tmp dir acting as the only browsable media root."""
    monkeypatch.setattr(player_media, "browser_roots", lambda: [str(tmp_path)])
    monkeypatch.setattr(config.settings, "path_maps", [])
    return tmp_path


@pytest.fixture(autouse=True)
def _stub_video_probe(monkeypatch):
    """The tracks route probes the video and reads its runtime.

    Tests write fake files, so keep ffprobe out of them; individual tests
    override these when they care about the values.
    """
    monkeypatch.setattr(player, "_video_info", lambda local: {})
    monkeypatch.setattr(player, "_audio_tracks", lambda local: [])
    monkeypatch.setattr(player, "_duration_for", _fixed_duration(0.0))


def _video(root, name="movie.mp4", data=b"RIFF....WAVEfmt "):
    path = root / name
    path.write_bytes(data)
    return path


# ---- subtitle conversion -----------------------------------------------------


def test_srt_to_vtt_rewrites_timestamps_and_adds_the_header():
    text = (
        "1\r\n"
        "00:00:01,000 --> 00:00:03,500\r\n"
        "Hello there.\r\n"
        "\r\n"
        "2\r\n"
        "01:02:03,250 --> 01:02:05,000\r\n"
        "Second cue.\r\n"
    )
    vtt = player.srt_to_vtt(text)
    assert vtt.startswith("WEBVTT\n\n")
    assert "00:00:01.000 --> 00:00:03.500" in vtt
    assert "01:02:03.250 --> 01:02:05.000" in vtt
    assert "Hello there." in vtt
    assert "," not in vtt.split("\n")[2]


def test_srt_to_vtt_strips_a_byte_order_mark():
    vtt = player.srt_to_vtt("\ufeff1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    assert vtt.startswith("WEBVTT")
    assert "\ufeff" not in vtt


def test_srt_to_vtt_copes_with_out_of_spec_timestamps():
    # Hours missing, a dot separator, and a two-digit millisecond field: a
    # browser quietly drops cues it cannot parse, which looks like "no
    # subtitles" rather than an error.
    vtt = player.srt_to_vtt("1\n00:01,5 --> 00:03,25\nOdd one.\n")
    assert "00:00:01.500 --> 00:00:03.250" in vtt
    vtt = player.srt_to_vtt("1\n1:02:03.5 --> 1:02:04.75\nDotted.\n")
    assert "01:02:03.500 --> 01:02:04.750" in vtt


def test_read_text_falls_back_to_cp1252(tmp_path):
    path = tmp_path / "latin.srt"
    path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9\n".encode("cp1252"))
    assert "Café" in player._read_text(str(path))


def test_external_srt_is_served_as_vtt(tmp_path):
    (tmp_path / "movie.mp4").write_bytes(b"x")
    (tmp_path / "movie.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8"
    )
    vtt = player._vtt_external(str(tmp_path / "movie.mp4"), "movie.en.srt")
    assert vtt.startswith("WEBVTT")
    assert "00:00:01.000" in vtt


def test_an_unknown_subtitle_file_is_refused(tmp_path):
    (tmp_path / "movie.mp4").write_bytes(b"x")
    (tmp_path / "other.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    with pytest.raises(player.SubError):
        player._vtt_external(str(tmp_path / "movie.mp4"), "other.srt")


def test_image_subtitle_files_are_refused(tmp_path):
    (tmp_path / "movie.mp4").write_bytes(b"x")
    (tmp_path / "movie.en.sup").write_bytes(b"\x00" * 4096)
    with pytest.raises(player.SubError):
        player._vtt_external(str(tmp_path / "movie.mp4"), "movie.en.sup")


def test_vobsub_sub_file_is_refused_as_image_subtitles(tmp_path, monkeypatch):
    (tmp_path / "movie.mp4").write_bytes(b"x")
    (tmp_path / "movie.en.sub").write_bytes(b"\x00" * 4096)
    monkeypatch.setattr(player_media, "_probe_sub_codec", lambda full: "dvd_subtitle")
    with pytest.raises(player.SubError) as exc:
        player._vtt_external(str(tmp_path / "movie.mp4"), "movie.en.sub")
    assert "image-based subtitles" in str(exc.value)


def test_microdvd_sub_file_converts_with_its_demuxer(tmp_path, monkeypatch):
    (tmp_path / "movie.mp4").write_bytes(b"x")
    (tmp_path / "movie.en.sub").write_text("{25}{100}Hello\n", encoding="utf-8")
    monkeypatch.setattr(player_media, "_probe_sub_codec", lambda full: "microdvd")
    seen = {}

    def fake_convert(args):
        seen["args"] = args
        return "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHello\n"

    monkeypatch.setattr(player_media, "_ffmpeg_to_vtt", fake_convert)
    text = player._vtt_external(str(tmp_path / "movie.mp4"), "movie.en.sub")
    assert text.startswith("WEBVTT")
    assert seen["args"] == ["-f", "microdvd", "-i", str(tmp_path / "movie.en.sub")]


def test_probe_sub_codec_tries_microdvd_and_subviewer(monkeypatch):
    calls = []

    def fake(full, extra=None):
        calls.append(tuple(extra or []))
        if not extra:
            return ""                      # plain probe finds nothing
        if extra == ["-f", "microdvd"]:
            return "microdvd"
        return ""                          # subviewer is not tried further

    monkeypatch.setattr(player_media, "_probe_codec_with", fake)
    assert player._probe_sub_codec("x.sub") == "microdvd"
    assert calls == [(), ("-f", "microdvd")]


# ---- track specs -------------------------------------------------------------


def test_parse_spec_splits_kind_and_key():
    assert player._parse_spec("external:movie.en.srt") == ("external", "movie.en.srt")
    assert player._parse_spec("internal:3") == ("internal", "3")
    assert player._parse_spec("") == ("", "")


def test_internal_spec_prefers_the_stream_index():
    assert player._internal_spec({"index": 4}, 0) == "internal:4"
    # A store written before the index was kept falls back to the ordinal.
    assert player._internal_spec({}, 2) == "sub:2"


def test_hms_to_seconds():
    assert player._hms_to_seconds("00:01:30.5") == 90.5
    assert player._hms_to_seconds("nonsense") == 0.0


# ---- path guard --------------------------------------------------------------


def test_video_outside_the_media_roots_is_refused(media_root, tmp_path_factory):
    inside = _video(media_root)
    assert player._local_video(str(inside)) == os.path.realpath(str(inside))

    outside = tmp_path_factory.mktemp("elsewhere") / "movie.mp4"
    outside.write_bytes(b"x")
    assert player._local_video(str(outside)) is None


def test_missing_and_empty_paths_are_refused(media_root):
    assert player._local_video(str(media_root / "gone.mp4")) is None
    assert player._local_video("") is None


def test_media_type_covers_matroska(media_root):
    assert player._video_media_type("a/b/movie.mkv") == "video/x-matroska"
    assert player._video_media_type("a/b/movie.mp4") == "video/mp4"


# ---- routes ------------------------------------------------------------------


async def test_player_page_requires_a_login():
    async with _client() as client:
        resp = await client.get("/play", params={"path": "/media/movie.mkv"})
    assert resp.status_code == 307
    assert resp.headers["location"] in ("/login", "/setup")


async def test_player_api_requires_a_login():
    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": "/media/movie.mkv"})
    assert resp.status_code == 401


async def test_stream_serves_the_file_and_honours_range(logged_in, media_root):
    video = _video(media_root, data=b"0123456789")
    async with _client() as client:
        full = await client.get("/api/player/stream", params={"path": str(video)})
        part = await client.get(
            "/api/player/stream",
            params={"path": str(video)},
            headers={"Range": "bytes=2-5"},
        )
    assert full.status_code == 200
    assert full.content == b"0123456789"
    assert full.headers["accept-ranges"] == "bytes"
    assert part.status_code == 206
    assert part.content == b"2345"
    assert part.headers["content-range"] == "bytes 2-5/10"


async def test_stream_refuses_a_file_outside_the_media_roots(
    logged_in, media_root, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside") / "movie.mp4"
    outside.write_bytes(b"secret")
    async with _client() as client:
        resp = await client.get("/api/player/stream", params={"path": str(outside)})
    assert resp.status_code == 404


async def test_tracks_list_embedded_and_external(logged_in, media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")
    (media_root / "movie.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8"
    )

    async def fake_tracks(path):
        return (
            [
                {"index": 3, "lang": "Swedish", "name": "Swedish", "forced": False, "codec": "subrip", "code": "swe"},
                {"index": 4, "lang": "English", "name": "English", "forced": False, "codec": "hdmv_pgs_subtitle"},
            ],
            [{"file": "movie.en.srt", "lang": "English", "forced": False, "ai": False, "size": 40}],
        )

    monkeypatch.setattr(player, "subtitle_tracks_for", fake_tracks)

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    assert resp.status_code == 200
    assert data["file"] == "movie.mkv"

    specs = [t["spec"] for t in data["tracks"]]
    assert specs == ["internal:3", "internal:4", "external:movie.en.srt"]
    # Bitmap subtitles can be listed but not shown in a browser.
    assert data["tracks"][1]["playable"] is False
    assert data["tracks"][2]["playable"] is True
    assert data["tracks"][2]["label"] == "English — movie.en.srt"
    # BCP 47 codes for <track srclang>, including the 639-2 -> 639-1 mapping.
    assert data["tracks"][0]["code"] == "sv"
    assert data["tracks"][1]["code"] == "en"
    assert data["tracks"][2]["code"] == "en"
    # The English .srt is what should be showing when the window opens.
    assert data["tracks"][2].get("default") is True
    assert "default" not in data["tracks"][0]
    assert "default" not in data["tracks"][1]


async def test_tracks_route_marks_image_sub_files_unplayable(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")
    (media_root / "movie.en.sub").write_bytes(b"\x00" * 4096)
    (media_root / "movie.sv.sub").write_text("{25}{100}Hej\n", encoding="utf-8")

    async def fake_tracks(path):
        return (
            [],
            [
                {"file": "movie.en.sub", "lang": "English", "forced": False, "ai": False, "size": 40},
                {"file": "movie.sv.sub", "lang": "Swedish", "forced": False, "ai": False, "size": 20},
            ],
        )

    def fake_probe(full):
        return "dvd_subtitle" if full.endswith("movie.en.sub") else "microdvd"

    monkeypatch.setattr(player, "subtitle_tracks_for", fake_tracks)
    monkeypatch.setattr(player, "_probe_sub_codec", fake_probe)

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()

    image = data["tracks"][0]
    text = data["tracks"][1]
    assert image["playable"] is False
    assert "image subtitles" in image["label"]
    assert text["playable"] is True
    # The image file cannot be the auto-selected default.
    assert text.get("default") is True


async def test_tracks_route_needs_a_reachable_video(logged_in, media_root):
    async with _client() as client:
        resp = await client.get(
            "/api/player/tracks", params={"path": str(media_root / "gone.mkv")}
        )
    assert resp.status_code == 404


async def test_tracks_route_reports_audio_the_browser_cannot_decode(
    logged_in, media_root, monkeypatch
):
    """DTS and TrueHD play with picture and no sound, so the page is told."""
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    monkeypatch.setattr(
        player, "_audio_info",
        lambda local: {"codec": "dts", "channels": 6, "layout": "5.1(side)"},
    )

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    assert data["audio"]["codec"] == "dts"
    assert data["needs_copy"] is True
    assert data["copy_reason"] == "DTS audio"
    assert data["copy_ready"] is False
    assert data["audio_ready"] is False


async def test_tracks_route_leaves_audio_the_browser_can_decode_alone(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(
        player, "_audio_info",
        lambda local: {"codec": "aac", "channels": 2, "layout": "stereo"},
    )

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    assert data["needs_copy"] is False
    assert data["copy_reason"] == ""


async def test_tracks_route_lists_every_audio_stream(logged_in, media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(player, "_audio_tracks", lambda local: [
        {
            "index": 1, "lang": "English", "code": "eng", "title": "",
            "name": "English (DTS 5.1)*", "codec": "dts", "channels": 6,
            "layout": "5.1(side)", "default": True, "commentary": False,
            "copy_reason": "DTS audio",
        },
        {
            "index": 2, "lang": "Swedish", "code": "swe", "title": "Commentary",
            "name": "Swedish — Commentary (AAC stereo)", "codec": "aac",
            "channels": 2, "layout": "stereo", "default": False,
            "commentary": True, "copy_reason": "",
        },
    ])
    monkeypatch.setattr(
        player, "_audio_info", lambda local: {"codec": "dts", "channels": 6, "layout": ""}
    )

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    tracks = data["audio_tracks"]
    assert [t["ordinal"] for t in tracks] == [0, 1]
    assert [t["index"] for t in tracks] == [1, 2]
    assert tracks[0]["default"] is True
    assert tracks[0]["copy_reason"] == "DTS audio"
    assert tracks[1]["lang"] == "Swedish"
    assert tracks[1]["commentary"] is True
    assert tracks[1]["copy_reason"] == ""


async def test_tracks_route_reports_a_browser_copy_that_already_exists(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    monkeypatch.setattr(
        player, "_audio_info", lambda local: {"codec": "dts", "channels": 6, "layout": ""}
    )
    cached = player._cache_file(str(video), str(video))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"mp4")

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    assert resp.json()["copy_ready"] is True


async def test_tracks_route_reports_converted_audio_that_already_exists(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    monkeypatch.setattr(
        player, "_audio_info", lambda local: {"codec": "dts", "channels": 6, "layout": ""}
    )
    cached = player._companion_file(str(video), str(video))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"m4a")

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    assert data["audio_ready"] is True
    assert data["copy_ready"] is False


async def test_tracks_route_reports_whether_jellyfin_can_stream(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(
        player, "_audio_info", lambda local: {"codec": "aac", "channels": 2, "layout": "stereo"}
    )
    monkeypatch.setattr(
        player, "_video_info",
        lambda local: {"codec": "h264", "width": 1280, "height": 720, "container": "matroska"},
    )
    monkeypatch.setattr(player, "_duration_for", _fixed_duration(3600.0))
    monkeypatch.setattr(player_hls, "_library_row", lambda p: {"id": "abc123"})
    monkeypatch.setattr(config._settings, "jellyfin_url", "http://jf:8096/")
    monkeypatch.setattr(config._settings, "jellyfin_api_key", "sekret")

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    data = resp.json()
    assert data["hls_available"] is True
    assert data["video"]["codec"] == "h264"
    assert data["container"] == "matroska"
    assert data["duration"] == 3600.0
    assert "transcode_url" not in data


async def test_tracks_route_has_no_hls_without_a_jellyfin_item(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")

    async def no_tracks(path):
        return ([], [])

    monkeypatch.setattr(player, "subtitle_tracks_for", no_tracks)
    monkeypatch.setattr(
        player, "_audio_info", lambda local: {"codec": "aac", "channels": 2, "layout": "stereo"}
    )
    monkeypatch.setattr(player, "_video_info", lambda local: {})
    monkeypatch.setattr(player, "_duration_for", _fixed_duration(0.0))
    monkeypatch.setattr(player_hls, "_library_row", lambda p: None)
    monkeypatch.setattr(config._settings, "jellyfin_url", "http://jf:8096/")
    monkeypatch.setattr(config._settings, "jellyfin_api_key", "sekret")

    async with _client() as client:
        resp = await client.get("/api/player/tracks", params={"path": str(video)})
    assert resp.json()["hls_available"] is False


def test_hls_available_needs_a_row_and_jellyfin(monkeypatch):
    monkeypatch.setattr(player_hls, "_library_row", lambda p: {"id": "abc123"})
    monkeypatch.setattr(config._settings, "jellyfin_url", "http://jf:8096/")
    monkeypatch.setattr(config._settings, "jellyfin_api_key", "sekret")
    assert player._hls_available("/Media/Movie (2020).mkv") is True

    # No library row -> no HLS.
    monkeypatch.setattr(player_hls, "_library_row", lambda p: None)
    assert player._hls_available("/Media/Movie (2020).mkv") is False

    # Jellyfin unconfigured -> no HLS, even with a row.
    monkeypatch.setattr(player_hls, "_library_row", lambda p: {"id": "abc123"})
    monkeypatch.setattr(config._settings, "jellyfin_url", "")
    monkeypatch.setattr(config._settings, "jellyfin_api_key", "")
    assert player._hls_available("/Media/Movie (2020).mkv") is False


# ---- Jellyfin HLS playlist rewriting ----------------------------------------


def _fixed_duration(seconds):
    async def duration_for(path, local):
        return seconds

    return duration_for


def test_asset_urls_round_trip_through_base64():
    url = "http://jf:8096/Videos/abc/main.m3u8?MediaSourceId=abc&api_key=sekret"
    encoded = player._encode_asset(url)
    assert "=" not in encoded
    assert player._decode_asset(encoded) == url


def test_asset_url_drops_the_api_key_and_uses_the_configured_origin(monkeypatch):
    monkeypatch.setattr(player_hls, "_jellyfin_parts", lambda: player.urllib.parse.urlsplit("http://jf:8096/"))
    url = player._asset_url(
        "tok", "http://docker-jellyfin:8096/Videos/abc/seg0.ts?api_key=sekret&x=1"
    )
    assert url.startswith("/api/player/hls/tok/a/")
    upstream = player._decode_asset(url.rsplit("/", 1)[-1])
    assert upstream.startswith("http://jf:8096/Videos/abc/seg0.ts?")
    assert "api_key" not in upstream
    assert "x=1" in upstream

    # Jellyfin's own URLs use capital ApiKey, which must go too.
    url = player._asset_url(
        "tok", "http://jf:8096/Videos/abc/seg1.ts?ApiKey=sekret&PlaySessionId=p1"
    )
    upstream = player._decode_asset(url.rsplit("/", 1)[-1])
    assert "sekret" not in upstream
    assert "PlaySessionId=p1" in upstream


def test_rewrite_playlist_points_every_uri_at_the_proxy(monkeypatch):
    monkeypatch.setattr(player_hls, "_jellyfin_parts", lambda: player.urllib.parse.urlsplit("http://jf:8096/"))
    text = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXTINF:6.0,\n"
        "main0.ts\n"
        "#EXT-X-KEY:METHOD=AES-128,URI=\"key.bin\"\n"
        "#EXTINF:6.0,\n"
        "http://docker-jellyfin:8096/Videos/abc/main1.ts?ApiKey=sekret\n"
        "#EXT-X-ENDLIST\n"
    )
    out = player._rewrite_playlist(text, "http://jf:8096/Videos/abc/main.m3u8", "tok")

    lines = out.splitlines()
    assert lines[0] == "#EXTM3U"
    # Plain segment lines become proxy URLs.
    assert lines[4].startswith("/api/player/hls/tok/a/")
    assert lines[7].startswith("/api/player/hls/tok/a/")
    # Tag URIs are rewritten too.
    key_line = next(line for line in lines if line.startswith("#EXT-X-KEY"))
    assert 'URI="/api/player/hls/tok/a/' in key_line
    assert "docker-jellyfin" not in out
    assert "api_key" not in out
    assert "ApiKey" not in out

    relative = player._decode_asset(lines[4].rsplit("/", 1)[-1])
    assert relative == "http://jf:8096/Videos/abc/main0.ts"
    absolute = player._decode_asset(lines[7].rsplit("/", 1)[-1])
    assert absolute == "http://jf:8096/Videos/abc/main1.ts"


def test_safe_upstream_rejects_other_hosts(monkeypatch):
    monkeypatch.setattr(player_hls, "_jellyfin_parts", lambda: player.urllib.parse.urlsplit("http://jf:8096/"))
    assert player._safe_upstream("http://jf:8096/Videos/abc/seg.ts") == (
        "http://jf:8096/Videos/abc/seg.ts"
    )
    with pytest.raises(player.JellyfinError):
        player._safe_upstream("http://evil.example/Videos/abc/seg.ts")
    with pytest.raises(player.JellyfinError):
        player._safe_upstream("file:///etc/passwd")


def test_absolute_jellyfin_keeps_a_configured_path_prefix(monkeypatch):
    monkeypatch.setattr(
        player_hls, "_jellyfin_parts",
        lambda: player.urllib.parse.urlsplit("http://host:8096/jellyfin"),
    )
    assert player._absolute_jellyfin("/Videos/abc/master.m3u8") == (
        "http://host:8096/jellyfin/Videos/abc/master.m3u8"
    )
    # A URL that already carries the prefix is not doubled.
    assert player._absolute_jellyfin("/jellyfin/Videos/abc/master.m3u8") == (
        "http://host:8096/jellyfin/Videos/abc/master.m3u8"
    )
    # Any foreign host is replaced by the configured one.
    assert player._absolute_jellyfin("http://docker-jf:8096/Videos/abc/master.m3u8") == (
        "http://host:8096/jellyfin/Videos/abc/master.m3u8"
    )


# ---- Jellyfin HLS sessions ---------------------------------------------------


class _FakeJellyfin:
    def __init__(self, playback):
        self.playback = playback
        self.api_root = "http://jf:8096"
        self.profile_request = None
        self.audio_indices = []
        self.reports = []
        self.stopped = []
        self.item = {}

    def auth_headers(self):
        return {"X-Emby-Token": "sekret"}

    async def get_item(self, user_id, item_id, fields=""):
        return self.item

    async def get_playback_info(
        self, item_id, user_id, device_profile, start_ticks=0,
        audio_stream_index=None,
    ):
        self.profile_request = (item_id, user_id, device_profile, start_ticks)
        self.audio_indices.append(audio_stream_index)
        return self.playback

    async def report_playback(
        self, item_id, media_source_id, play_session_id,
        position_ticks=0, event="progress", paused=False,
    ):
        self.reports.append((event, position_ticks, play_session_id))

    async def stop_transcode(self, play_session_id):
        self.stopped.append(play_session_id)


def _hls_prereqs(monkeypatch, playback):
    import app.media as media

    fake = _FakeJellyfin(playback)
    monkeypatch.setattr(player_hls, "get_client", lambda: fake)
    monkeypatch.setattr(player_hls, "_library_row", lambda p: {"id": "abc123"})
    monkeypatch.setattr(config._settings, "jellyfin_url", "http://jf:8096/")
    monkeypatch.setattr(config._settings, "jellyfin_api_key", "sekret")
    monkeypatch.setattr(media, "_any_user", _any_user("user1"))
    return fake


def _any_user(user_id):
    async def any_user(client):
        return user_id

    return any_user


async def test_start_hls_session_uses_the_transcoding_url(monkeypatch):
    fake = _hls_prereqs(
        monkeypatch,
        {
            "MediaSources": [
                {
                    "Id": "source1",
                    "PlaySessionId": "play1",
                    "TranscodingUrl": (
                        "http://docker-jf:8096/Videos/abc123/master.m3u8"
                        "?PlaySessionId=play1&api_key=sekret"
                    ),
                }
            ]
        },
    )
    try:
        data = await player._start_hls_session("/Media/Movie.mkv", start_seconds=12.5)
        token = data["token"]
        assert data["playlist"] == f"/api/player/hls/{token}/master.m3u8"
        assert data["play_session_id"] == "play1"

        session = player._hls_sessions[token]
        assert session["url"].startswith("http://jf:8096/Videos/abc123/master.m3u8?")
        # The position is restored client-side, so StartTimeTicks must not be
        # added to the URL (Jellyfin would copy it into every segment request,
        # which it rejects with 400).
        assert "StartTimeTicks" not in session["url"]
        assert session["item_id"] == "abc123"
        assert session["media_source_id"] == "source1"

        # The device profile asks for HLS H.264/AAC, not the original file.
        item_id, user_id, profile, ticks = fake.profile_request
        assert (item_id, user_id) == ("abc123", "user1")
        assert ticks == 0
        assert profile["TranscodingProfiles"][0]["Protocol"] == "hls"
        assert profile["DirectPlayProfiles"] == []
        # Jellyfin must transcode AAC profiles Firefox's MSE cannot decode
        # (notably AAC Main) instead of stream-copying them into HLS.
        aac = next(p for p in profile["CodecProfiles"] if p["Codec"] == "aac")
        assert aac["Type"] == "VideoAudio"
        lc = next(c for c in aac["Conditions"] if c["Property"] == "AudioProfile")
        assert lc["Condition"] == "Equals"
        assert lc["Value"] == "LC"
        assert lc["IsRequired"] is True
        # Sidecar subtitles stay external; burning them in forces a transcode.
        assert {"Format": "vtt", "Method": "External"} in profile["SubtitleProfiles"]

        # A "now playing" start report was sent.
        assert fake.reports[0][0] == "start"
    finally:
        player._hls_sessions.pop(token, None)


async def test_start_hls_session_falls_back_to_the_master_playlist(monkeypatch):
    _hls_prereqs(monkeypatch, {"MediaSources": [{"Id": "source1"}]})
    try:
        data = await player._start_hls_session("/Media/Movie.mkv")
        token = data["token"]
        url = player._hls_sessions[token]["url"]
        assert "/Videos/abc123/master.m3u8?" in url
        assert "VideoCodec=h264" in url
        assert "AudioCodec=aac" in url
        assert "PlaySessionId=" in url
    finally:
        player._hls_sessions.pop(token, None)


async def test_start_hls_session_selects_the_chosen_audio_track(monkeypatch):
    fake = _hls_prereqs(
        monkeypatch,
        {
            "MediaSources": [
                {
                    "Id": "source1",
                    "PlaySessionId": "play1",
                    "TranscodingUrl": (
                        "http://docker-jf:8096/Videos/abc123/master.m3u8"
                        "?PlaySessionId=play1&api_key=sekret"
                    ),
                }
            ]
        },
    )
    try:
        data = await player._start_hls_session("/Media/Movie.mkv", audio_index=2)
        session = player._hls_sessions[data["token"]]
        assert fake.audio_indices == [2]
        assert session["audio_index"] == 2
        assert "AudioStreamIndex=2" in session["url"]
    finally:
        player._hls_sessions.pop(data["token"], None)


async def test_start_hls_session_fallback_url_carries_the_audio_index(monkeypatch):
    _hls_prereqs(monkeypatch, {"MediaSources": [{"Id": "source1"}]})
    try:
        data = await player._start_hls_session("/Media/Movie.mkv", audio_index=3)
        url = player._hls_sessions[data["token"]]["url"]
        assert "AudioStreamIndex=3" in url
    finally:
        player._hls_sessions.pop(data["token"], None)


async def test_start_hls_session_stops_a_previous_session_for_the_file(monkeypatch):
    fake = _hls_prereqs(monkeypatch, {"MediaSources": [{"Id": "source1"}]})
    player._hls_sessions["oldtoken"] = {
        "path": "/Media/Movie.mkv",
        "play_session_id": "oldplay",
    }
    try:
        data = await player._start_hls_session("/Media/Movie.mkv")
        assert "oldtoken" not in player._hls_sessions
        assert "oldplay" in fake.stopped
        player._hls_sessions.pop(data["token"], None)
    finally:
        player._hls_sessions.pop("oldtoken", None)


async def test_jellyfin_audio_indices_maps_by_ordinal(monkeypatch):
    fake = _hls_prereqs(monkeypatch, {})
    fake.item = {
        "MediaSources": [
            {
                "MediaStreams": [
                    {"Index": 0, "Type": "Subtitle"},
                    {"Index": 1, "Type": "Video"},
                    {"Index": 2, "Type": "Audio"},
                    {"Index": 3, "Type": "Audio"},
                ]
            }
        ]
    }
    indices = await player._jellyfin_audio_indices("/Media/Movie.mkv")
    assert indices == [2, 3]


async def test_start_hls_session_needs_a_library_item(monkeypatch):
    _hls_prereqs(monkeypatch, {"MediaSources": []})
    monkeypatch.setattr(player_hls, "_library_row", lambda p: None)
    with pytest.raises(player.JellyfinError):
        await player._start_hls_session("/Media/Movie.mkv")


async def test_stop_hls_session_reports_and_stops_the_transcode(monkeypatch):
    fake = _hls_prereqs(monkeypatch, {})
    token = "tok123"
    player._hls_sessions[token] = {
        "created": time.time(),
        "path": "/Media/Movie.mkv",
        "item_id": "abc123",
        "media_source_id": "source1",
        "play_session_id": "play1",
        "url": "http://jf:8096/Videos/abc123/master.m3u8",
    }
    app.dependency_overrides[require_login] = lambda: "tester"
    try:
        async with _client() as client:
            resp = await client.post(f"/api/player/hls/{token}/stop?position=42.5")
        assert resp.json()["ok"] is True
        assert token not in player._hls_sessions
        assert ("stopped", 425_000_000, "play1") in fake.reports
        assert fake.stopped == ["play1"]
    finally:
        app.dependency_overrides.pop(require_login, None)
        player._hls_sessions.pop(token, None)


async def test_hls_asset_route_rejects_another_host(logged_in, monkeypatch):
    _hls_prereqs(monkeypatch, {})
    token = "tok123"
    player._hls_sessions[token] = {
        "created": time.time(),
        "path": "/Media/Movie.mkv",
        "item_id": "abc123",
        "media_source_id": "source1",
        "play_session_id": "play1",
        "url": "http://jf:8096/Videos/abc123/master.m3u8",
    }
    bad = player._encode_asset("http://evil.example/seg.ts")
    try:
        async with _client() as client:
            resp = await client.get(f"/api/player/hls/{token}/a/{bad}")
        assert resp.status_code == 400
    finally:
        player._hls_sessions.pop(token, None)


def _add_hls_session(token: str) -> None:
    player._hls_sessions[token] = {
        "created": time.time(),
        "path": "/Media/Movie.mkv",
        "item_id": "abc123",
        "media_source_id": "source1",
        "play_session_id": "play1",
        "url": "http://jf:8096/Videos/abc123/master.m3u8",
    }


async def test_hls_master_route_rewrites_the_playlist(logged_in, monkeypatch):
    _hls_prereqs(monkeypatch, {})
    token = "tok123"
    _add_hls_session(token)

    async def fake_fetch(url):
        assert url == "http://jf:8096/Videos/abc123/master.m3u8"
        return (
            "#EXTM3U\n#EXTINF:6.0,\nmain0.ts\n#EXT-X-ENDLIST\n",
            "http://jf:8096/Videos/abc123/main.m3u8?PlaySessionId=play1",
        )

    monkeypatch.setattr(player_hls, "_fetch_hls_text", fake_fetch)
    try:
        async with _client() as client:
            resp = await client.get(f"/api/player/hls/{token}/master.m3u8")
        assert resp.status_code == 200
        body = resp.text
        assert "main0.ts" not in body
        assert f"/api/player/hls/{token}/a/" in body
        assert body.rstrip().endswith("#EXT-X-ENDLIST")
    finally:
        player._hls_sessions.pop(token, None)


async def test_hls_asset_route_streams_a_segment(logged_in, monkeypatch):
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization", "")
        seen["accept"] = request.headers.get("accept", "")
        return httpx.Response(
            200,
            stream=httpx.ByteStream(b"TSDATA"),
            headers={"content-type": "video/mp2t"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    class _Client:
        api_root = "http://jf:8096"

        def auth_headers(self):
            return {"Authorization": 'MediaBrowser Token="sekret"'}

    monkeypatch.setattr(player_hls, "get_client", lambda: _Client())
    monkeypatch.setattr(player_hls, "get_stream_client", lambda: http)
    token = "tok123"
    _add_hls_session(token)
    asset = player._encode_asset("http://jf:8096/Videos/abc123/main0.ts")
    try:
        async with _client() as client:
            resp = await client.get(f"/api/player/hls/{token}/a/{asset}")
        assert resp.status_code == 200
        assert resp.content == b"TSDATA"
        assert resp.headers["content-type"] == "video/mp2t"
        assert seen["url"] == "http://jf:8096/Videos/abc123/main0.ts"
        assert "sekret" in seen["auth"]
        assert "application/json" not in seen["accept"]  # no JSON Accept on media
    finally:
        player._hls_sessions.pop(token, None)
        await http.aclose()


def test_pick_default_prefers_the_configured_languages(monkeypatch):
    monkeypatch.setattr(
        player, "_preferred_languages", lambda: ["en", "english", "sv", "swedish"]
    )
    tracks = [
        {"kind": "internal", "lang": "Swedish", "forced": False, "playable": True},
        {"kind": "external", "lang": "Swedish", "forced": False, "playable": True},
        {"kind": "external", "lang": "English", "forced": False, "playable": True},
    ]
    assert player._pick_default(tracks) == 2


def test_pick_default_skips_unplayable_tracks_and_falls_back(monkeypatch):
    monkeypatch.setattr(player, "_preferred_languages", lambda: [])
    tracks = [
        {"kind": "internal", "lang": "English", "forced": False, "playable": False},
        {"kind": "internal", "lang": "English", "forced": False, "playable": True},
        {"kind": "external", "lang": "Korean", "forced": False, "playable": True},
    ]
    assert player._pick_default(tracks) == 2
    assert player._pick_default(tracks[:2]) == 1
    assert player._pick_default(tracks[:1]) == -1
    assert player._pick_default([]) == -1


# ---- browser copies ----------------------------------------------------------


def test_prepared_file_is_none_until_one_exists(media_root, monkeypatch):
    video = _video(media_root)
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    assert player._prepared_file(str(video)) is None

    cached = player._cache_file(str(video), str(video))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"mp4")
    assert player._prepared_file(str(video)) == str(cached)


def test_prune_play_cache_drops_old_and_oversized_files(media_root, monkeypatch):
    cache = media_root / "cache"
    cache.mkdir()
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: cache)
    monkeypatch.setattr(player_cache, "_cache_limits", lambda: (7 * 24 * 3600, 10))

    old = cache / "old.mp4"
    old.write_bytes(b"x" * 8)
    os.utime(old, (1000, 1000))
    old_audio = cache / "old.m4a"
    old_audio.write_bytes(b"a" * 4)
    os.utime(old_audio, (1000, 1000))
    now = time.time()
    large = cache / "large.mp4"
    large.write_bytes(b"y" * 8)
    os.utime(large, (now - 600, now - 600))
    recent = cache / "recent.mp4"
    recent.write_bytes(b"z" * 4)
    os.utime(recent, (now, now))

    player.prune_play_cache()

    assert not old.is_file()          # older than a week
    assert not old_audio.is_file()    # converted audio ages out the same way
    assert not large.is_file()        # kept the dir under the byte cap
    assert recent.is_file()


def test_prune_play_cache_keeps_the_newest_copy_even_over_the_cap(media_root, monkeypatch):
    cache = media_root / "cache"
    cache.mkdir()
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: cache)
    monkeypatch.setattr(player_cache, "_cache_limits", lambda: (7 * 24 * 3600, 10))

    now = time.time()
    older = cache / "older.mp4"
    older.write_bytes(b"y" * 8)
    os.utime(older, (now - 600, now - 600))
    # A feature film's copy is nearly as large as the film, so the newest one can
    # exceed the whole cap on its own; it must survive or every play remuxes it.
    newest = cache / "newest.mp4"
    newest.write_bytes(b"z" * 64)
    os.utime(newest, (now, now))

    player.prune_play_cache()

    assert not older.is_file()
    assert newest.is_file()


def test_prune_play_cache_uses_the_configured_retention(media_root, monkeypatch):
    cache = media_root / "cache"
    cache.mkdir()
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: cache)
    monkeypatch.setattr(config._settings, "play_cache_keep_days", 7)
    monkeypatch.setattr(config._settings, "play_cache_max_gb", 5)

    now = time.time()
    old = cache / "old.m4a"
    old.write_bytes(b"a" * 4)
    os.utime(old, (now - 8 * 24 * 3600, now - 8 * 24 * 3600))
    fresh = cache / "fresh.m4a"
    fresh.write_bytes(b"b" * 4)
    os.utime(fresh, (now - 60, now - 60))

    player.prune_play_cache()

    assert not old.is_file()      # older than the configured 7 days
    assert fresh.is_file()

    # A longer retention keeps the old file.
    old.write_bytes(b"a" * 4)
    os.utime(old, (now - 8 * 24 * 3600, now - 8 * 24 * 3600))
    monkeypatch.setattr(config._settings, "play_cache_keep_days", 30)
    player.prune_play_cache()
    assert old.is_file()


# ---- the audio probe ---------------------------------------------------------


def test_audio_from_probe_reads_the_first_audio_stream():
    payload = json.dumps({"streams": [
        {"codec_name": "DTS", "channels": 6, "channel_layout": "5.1(side)"},
    ]})
    assert player._audio_from_probe(payload) == {
        "codec": "dts", "channels": 6, "layout": "5.1(side)",
    }


def test_audio_from_probe_copes_with_no_audio_and_broken_output():
    assert player._audio_from_probe("") == {}
    assert player._audio_from_probe("not json") == {}
    assert player._audio_from_probe(json.dumps({"streams": []})) == {}
    # A stream with no channel count is still a stream ffprobe found.
    assert player._audio_from_probe(json.dumps({"streams": [{"codec_name": "aac"}]})) == {
        "codec": "aac", "channels": 0, "layout": "",
    }


def test_probe_audio_asks_ffprobe_for_the_first_audio_stream(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"streams": [{"codec_name": "truehd"}]}), ""
        )

    monkeypatch.setattr(player.subprocess, "run", fake_run)
    assert player._probe_audio("ffprobe", "movie.mkv")["codec"] == "truehd"
    assert "-select_streams" in seen["cmd"]
    assert "a:0" in seen["cmd"]
    assert seen["cmd"][-1] == "movie.mkv"


def test_probe_audio_gives_none_when_ffprobe_fails(monkeypatch):
    def failing(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(player.subprocess, "run", failing)
    assert player._probe_audio("ffprobe", "movie.mkv") is None

    def missing(cmd, **kwargs):
        raise OSError("no such binary")

    monkeypatch.setattr(player.subprocess, "run", missing)
    assert player._probe_audio("ffprobe", "movie.mkv") is None


def test_audio_info_probes_a_file_once(media_root, monkeypatch):
    video = _video(media_root)
    calls = []

    def fake_probe(ffprobe, local):
        calls.append(local)
        return {"codec": "dts", "channels": 6, "layout": "5.1(side)"}

    monkeypatch.setattr(player_media, "_AUDIO_CACHE", {})
    monkeypatch.setattr(player_media, "resolve_ffprobe", lambda: "ffprobe")
    monkeypatch.setattr(player_media, "_probe_audio", fake_probe)

    assert player._audio_info(str(video))["codec"] == "dts"
    assert player._audio_info(str(video))["codec"] == "dts"
    assert len(calls) == 1


def test_audio_info_does_not_remember_a_failed_probe(media_root, monkeypatch):
    video = _video(media_root)
    monkeypatch.setattr(player_media, "_AUDIO_CACHE", {})
    monkeypatch.setattr(player_media, "resolve_ffprobe", lambda: "ffprobe")
    monkeypatch.setattr(player_media, "_probe_audio", lambda ffprobe, local: None)
    assert player._audio_info(str(video)) is None
    assert player._AUDIO_CACHE == {}


def test_audio_info_without_ffprobe_is_unknown(media_root, monkeypatch):
    video = _video(media_root)
    monkeypatch.setattr(player_media, "_AUDIO_CACHE", {})
    monkeypatch.setattr(player_media, "resolve_ffprobe", lambda: None)
    assert player._audio_info(str(video)) is None


def test_audio_copy_reason_flags_only_what_no_browser_can_decode():
    assert player.audio_copy_reason({"codec": "dts"}) == "DTS audio"
    assert player.audio_copy_reason({"codec": "truehd"}) == "TrueHD audio"
    assert player.audio_copy_reason({"codec": "mlp"}) == "MLP audio"
    # Everything else gets a chance to play: the page watches for silence. Some
    # browsers decode AC-3 and E-AC-3 through the operating system and some do
    # not, which is not something ffprobe can answer.
    for codec in ("aac", "ac3", "eac3", "opus", "flac", "pcm_s16le", "wmav2", ""):
        assert player.audio_copy_reason({"codec": codec}) == ""
    assert player.audio_copy_reason({}) == ""
    assert player.audio_copy_reason(None) == ""


def test_audio_tracks_numbers_streams_and_marks_undecodable_ones(monkeypatch):
    monkeypatch.setattr(player_media, "_AUDIO_TRACKS_CACHE", {})
    monkeypatch.setattr(player_media, "resolve_ffprobe", lambda: "ffprobe")
    monkeypatch.setattr(
        player_media, "_probe_streams",
        lambda ffprobe, local: (
            [],
            [
                {"index": 1, "codec": "dts", "lang": "English", "channels": 6, "layout": "5.1"},
                {"index": 3, "codec": "aac", "lang": "Swedish", "channels": 2, "layout": "stereo"},
            ],
            3600.0,
            None,
        ),
    )

    tracks = player_media._audio_tracks("movie.mkv")
    assert [t["ordinal"] for t in tracks] == [0, 1]
    assert [t["index"] for t in tracks] == [1, 3]
    assert tracks[0]["copy_reason"] == "DTS audio"
    assert tracks[1]["copy_reason"] == ""


def test_audio_tracks_returns_none_when_the_probe_fails(monkeypatch):
    monkeypatch.setattr(player_media, "_AUDIO_TRACKS_CACHE", {})
    monkeypatch.setattr(player_media, "resolve_ffprobe", lambda: "ffprobe")
    monkeypatch.setattr(
        player_media, "_probe_streams",
        lambda ffprobe, local: ([], [], 0.0, "boom"),
    )
    assert player_media._audio_tracks("movie.mkv") is None


def test_audio_info_reuses_the_full_audio_probe(media_root, monkeypatch):
    video = _video(media_root)
    key = player_media._audio_key(str(video))
    monkeypatch.setattr(player_media, "_AUDIO_CACHE", {})
    monkeypatch.setattr(
        player_media, "_AUDIO_TRACKS_CACHE",
        {key: [{"codec": "dts", "channels": 6, "layout": "5.1"}]},
    )

    def no_probe(ffprobe, local):
        raise AssertionError("ffprobe should not run again")

    monkeypatch.setattr(player_media, "_probe_audio", no_probe)
    assert player_media._audio_info(str(video)) == {
        "codec": "dts", "channels": 6, "layout": "5.1",
    }


# ---- the audio conversion ----------------------------------------------------


async def test_audio_route_serves_the_converted_track(logged_in, media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    cached = player._companion_file(str(video), str(video))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"m4a-audio")

    async with _client() as client:
        resp = await client.get(
            "/api/player/audio", params={"path": str(video), "prepared": "1"}
        )
        missing = await client.get(
            "/api/player/audio",
            params={"path": str(media_root / "other.mkv"), "prepared": "1"},
        )
    assert resp.status_code == 200
    assert resp.content == b"m4a-audio"
    assert resp.headers["content-type"].startswith("audio/mp4")
    assert missing.status_code == 404


def test_each_audio_stream_gets_its_own_companion_file(media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")

    first = player._companion_file(str(video), str(video), 0)
    second = player._companion_file(str(video), str(video), 1)
    third = player._companion_file(str(video), str(video), 3)

    assert first.name.endswith(".m4a")
    assert second.name.endswith(".a1.m4a")
    assert third.name.endswith(".a3.m4a")
    assert len({first, second, third}) == 3


def test_prepared_audio_finds_the_selected_stream(media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")

    second = player._companion_file(str(video), str(video), 1)
    second.parent.mkdir(parents=True, exist_ok=True)
    second.write_bytes(b"m4a")

    assert player._prepared_audio(str(video), 0) is None
    assert player._prepared_audio(str(video), 1) == str(second)


async def test_audio_route_serves_the_selected_stream(logged_in, media_root, monkeypatch):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    second = player._companion_file(str(video), str(video), 1)
    second.parent.mkdir(parents=True, exist_ok=True)
    second.write_bytes(b"swedish-audio")

    async with _client() as client:
        chosen = await client.get(
            "/api/player/audio",
            params={"path": str(video), "prepared": "1", "stream": 1},
        )
        first = await client.get(
            "/api/player/audio",
            params={"path": str(video), "prepared": "1", "stream": 0},
        )
    assert chosen.status_code == 200
    assert chosen.content == b"swedish-audio"
    assert first.status_code == 404


async def test_prepare_rejects_an_unknown_kind(logged_in, media_root):
    video = _video(media_root)
    async with _client() as client:
        resp = await client.get(
            "/api/player/prepare", params={"path": str(video), "kind": "nope"}
        )
    assert resp.status_code == 400


async def test_prepare_audio_kind_starts_an_audio_conversion(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    monkeypatch.setattr(player, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(player, "_prepare_task", None)
    monkeypatch.setattr(
        player, "_prepare",
        {"status": "idle", "path": "", "percent": 0, "error": None, "kind": ""},
    )
    seen = {}

    async def fake_run(ffmpeg, path, local, kind, stream=0):
        seen["kind"] = kind
        seen["stream"] = stream

    monkeypatch.setattr(player, "_run_prepare", fake_run)

    async with _client() as client:
        resp = await client.get(
            "/api/player/prepare", params={"path": str(video), "kind": "audio"}
        )
    data = resp.json()
    assert data["ok"] is True
    assert data["status"] == "running"
    assert data["kind"] == "audio"
    await asyncio.sleep(0.05)
    assert seen == {"kind": "audio", "stream": 0}


async def test_prepare_audio_passes_the_selected_stream(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    monkeypatch.setattr(player, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(player, "_prepare_task", None)
    monkeypatch.setattr(
        player, "_prepare",
        {"status": "idle", "path": "", "percent": 0, "error": None, "kind": "", "stream": 0},
    )
    seen = {}

    async def fake_run(ffmpeg, path, local, kind, stream=0):
        seen["kind"] = kind
        seen["stream"] = stream

    monkeypatch.setattr(player, "_run_prepare", fake_run)

    async with _client() as client:
        resp = await client.get(
            "/api/player/prepare",
            params={"path": str(video), "kind": "audio", "stream": 2},
        )
    data = resp.json()
    assert data["ok"] is True
    assert data["stream"] == 2
    await asyncio.sleep(0.05)
    assert seen == {"kind": "audio", "stream": 2}


async def test_prepare_status_keeps_the_audio_kind_when_a_copy_also_exists(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    copy = player._cache_file(str(video), str(video))
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(b"mp4")
    monkeypatch.setattr(player, "_prepare_task", None)
    monkeypatch.setattr(
        player, "_prepare",
        {
            "status": "done", "path": str(video), "percent": 100,
            "error": None, "kind": "audio", "stream": 1,
        },
    )

    async with _client() as client:
        resp = await client.get(
            "/api/player/prepare/status",
            params={"path": str(video), "stream": 1},
        )
    data = resp.json()
    assert data["status"] == "done"
    assert data["kind"] == "audio"
    assert data["stream"] == 1


async def test_prepare_audio_kind_reports_an_existing_conversion(
    logged_in, media_root, monkeypatch
):
    video = _video(media_root, name="movie.mkv")
    monkeypatch.setattr(player_cache, "_play_cache_dir", lambda: media_root / "cache")
    cached = player._companion_file(str(video), str(video))
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b"m4a")

    async with _client() as client:
        resp = await client.get(
            "/api/player/prepare", params={"path": str(video), "kind": "audio"}
        )
    data = resp.json()
    assert data["ok"] is True
    assert data["status"] == "done"
    assert data["kind"] == "audio"
