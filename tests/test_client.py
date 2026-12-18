import httpx
import pytest

from app.jellyfin.client import JellyfinClient, JellyfinError, normalize_base_url


def test_normalize_base_url():
    assert normalize_base_url("http://x:8096/web/") == "http://x:8096"
    assert normalize_base_url("http://x:8096/web") == "http://x:8096"
    assert normalize_base_url("http://x:8096/") == "http://x:8096"
    assert normalize_base_url("http://x:8096") == "http://x:8096"
    assert normalize_base_url("") == ""
    assert normalize_base_url(None) == ""


async def test_get_system_info_sends_token():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["path"] = request.url.path
        return httpx.Response(200, json={"ServerName": "Test", "Version": "10.9.0"})

    client = JellyfinClient("http://x:8096", "sekrit", transport=httpx.MockTransport(handler))
    info = await client.get_system_info()

    assert info["ServerName"] == "Test"
    assert 'Token="sekrit"' in seen["auth"]
    assert seen["auth"].startswith("MediaBrowser ")
    assert seen["path"] == "/System/Info"


async def test_unauthorized_raises():
    def handler(request):
        return httpx.Response(401, json={})

    client = JellyfinClient("http://x:8096", "bad", transport=httpx.MockTransport(handler))
    with pytest.raises(JellyfinError, match="Unauthorized"):
        await client.get_system_info()


async def test_missing_url_raises():
    client = JellyfinClient("", "key")
    with pytest.raises(JellyfinError, match="URL"):
        await client.get_system_info()


async def test_missing_key_raises():
    client = JellyfinClient("http://x:8096", "")
    with pytest.raises(JellyfinError, match="API key"):
        await client.get_system_info()


async def test_authenticate_user_sends_pw_and_returns_user():
    import json

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["path"] = request.url.path
        return httpx.Response(
            200, json={"User": {"Name": "admin", "Policy": {"IsAdministrator": True}}}
        )

    client = JellyfinClient("http://x:8096", "unused", transport=httpx.MockTransport(handler))
    user = await client.authenticate_user("admin", "pw")

    assert user["Name"] == "admin"
    assert user["Policy"]["IsAdministrator"] is True
    assert seen["path"] == "/Users/AuthenticateByName"
    assert seen["body"] == {"Username": "admin", "Pw": "pw"}


async def test_scan_all_posts_library_refresh():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["method"] = request.method
        return httpx.Response(204)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.scan_all()

    assert seen["method"] == "POST"
    assert seen["path"] == "/Library/Refresh"


async def test_scan_paths_sends_updates():
    import json

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.scan_paths(["/Filmer", "/Shows"])

    assert seen["body"] == {
        "Updates": [
            {"Path": "/Filmer", "UpdateType": "Modified"},
            {"Path": "/Shows", "UpdateType": "Modified"},
        ]
    }


async def test_scan_paths_marks_deleted_paths():
    import json

    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.scan_paths(["/Filmer/Movie (2021).mkv"], deleted=["/Filmer/Movie (2020).mkv"])

    assert seen["body"] == {
        "Updates": [
            {"Path": "/Filmer/Movie (2021).mkv", "UpdateType": "Modified"},
            {"Path": "/Filmer/Movie (2020).mkv", "UpdateType": "Deleted"},
        ]
    }


async def test_refresh_item_posts_item_refresh():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["params"] = dict(request.url.params)
        return httpx.Response(204)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.refresh_item("i1")

    assert seen["method"] == "POST"
    assert seen["path"] == "/Items/i1/Refresh"
    assert seen["params"]["metadataRefreshMode"] == "FullRefresh"
    assert seen["params"]["imageRefreshMode"] == "None"
    assert seen["params"]["replaceAllMetadata"] == "false"


async def test_get_scheduled_tasks():
    def handler(request):
        return httpx.Response(200, json=[{"Name": "Scan Media Library", "State": "Idle"}])

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    tasks = await client.get_scheduled_tasks()

    assert tasks[0]["Name"] == "Scan Media Library"


async def test_get_image_returns_bytes_and_content_type():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["accept"] = request.headers.get("Accept")
        return httpx.Response(200, content=b"\xff\xd8\xff", headers={"content-type": "image/jpeg"})

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    content, ctype = await client.get_image("abc123", "tag1", max_width=100)

    assert content == b"\xff\xd8\xff"
    assert ctype == "image/jpeg"
    assert seen["path"] == "/Items/abc123/Images/Primary"
    assert seen["params"].get("tag") == "tag1"
    assert seen["params"].get("maxWidth") == "100"
    assert seen["accept"] == "image/*"


async def test_get_image_error_raises():
    def handler(request):
        return httpx.Response(404)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    with pytest.raises(JellyfinError, match="HTTP 404"):
        await client.get_image("abc")


async def test_get_image_kinds_use_matching_path():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        return httpx.Response(200, content=b"x", headers={"content-type": "image/jpeg"})

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.get_image("abc", kind="Backdrop", max_width=400)
    assert seen["path"] == "/Items/abc/Images/Backdrop"

    await client.get_image("abc", kind="Thumb", max_width=400)
    assert seen["path"] == "/Items/abc/Images/Thumb"


async def test_get_item_sends_fields():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"Id": "i1", "Name": "Dune"})

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    item = await client.get_item("u1", "i1", "Name,Overview")

    assert item["Name"] == "Dune"
    assert seen["path"] == "/Users/u1/Items/i1"
    assert seen["params"]["Fields"] == "Name,Overview"


async def test_get_retries_transient_503_then_succeeds(monkeypatch):
    import app.jellyfin.client as client_module

    monkeypatch.setattr(client_module, "_RETRY_DELAY", 0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"ServerName": "Test"})

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    info = await client.get_system_info()

    assert info["ServerName"] == "Test"
    assert calls["n"] == 2  # one 503, then success


async def test_get_raises_after_transient_retries_exhausted(monkeypatch):
    import app.jellyfin.client as client_module

    monkeypatch.setattr(client_module, "_RETRY_DELAY", 0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(503)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    with pytest.raises(JellyfinError, match="503"):
        await client.get_system_info()

    assert calls["n"] == client_module._RETRY_ATTEMPTS


def test_transport_error_connect_includes_url():
    client = JellyfinClient("http://x:8096", "key")
    err = client._transport_error(httpx.ConnectError("All connection attempts failed"))
    msg = str(err)
    assert "http://x:8096" in msg
    assert "Could not connect" in msg
    assert "server is running" in msg


def test_transport_error_timeout_includes_url():
    client = JellyfinClient("http://x:8096", "key")
    err = client._transport_error(httpx.ConnectTimeout("timed out"))
    msg = str(err)
    assert "http://x:8096" in msg
    assert "timed out" in msg


async def test_get_translates_connect_error():
    class BoomTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectError("All connection attempts failed")

    client = JellyfinClient("http://x:8096", "key", transport=BoomTransport())
    with pytest.raises(JellyfinError, match="Could not connect to Jellyfin at http://x:8096"):
        await client.get_system_info()



async def test_get_user_reads_policy():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        return httpx.Response(200, json={"Id": "u1", "Name": "alice",
                                         "Policy": {"EnableAllFolders": True}})

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    record = await client.get_user("u1")

    assert seen["path"] == "/Users/u1"
    assert record["Policy"]["EnableAllFolders"] is True


async def test_update_user_policy_posts_the_whole_policy():
    import json

    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    policy = {
        "EnableAllFolders": False,
        "EnabledFolders": ["lib1"],
        "EnableContentDownloading": True,
    }
    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    await client.update_user_policy("u1", policy)

    assert seen["method"] == "POST"
    assert seen["path"] == "/Users/u1/Policy"
    # Jellyfin replaces the policy, so unrelated fields must ride along.
    assert seen["body"] == policy


async def test_update_user_policy_forbidden_raises():
    def handler(request):
        return httpx.Response(403)

    client = JellyfinClient("http://x:8096", "key", transport=httpx.MockTransport(handler))
    with pytest.raises(JellyfinError, match="HTTP 403"):
        await client.update_user_policy("u1", {"EnableAllFolders": True})
