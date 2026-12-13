"""Settings, backup and profile routes."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import backup, notifications
from .config import config
from .jellyfin.client import JellyfinClient, JellyfinError, get_client
from .logs import log
from .paths import display_path, folder_of, resolve_local_path, resolve_path
from .remotesync import run_import
from .web import require_login, templates

router = APIRouter()

@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, user: str = Depends(require_login)):
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "request": request,
            "url": config.settings.jellyfin_url,
            "api_key_is_set": bool(config.settings.jellyfin_api_key),
            "username": config.resolved_username,
            "radarr_url": config.settings.radarr_url,
            "sonarr_url": config.settings.sonarr_url,
            "radarr_api_key_is_set": bool(config.settings.radarr_api_key),
            "sonarr_api_key_is_set": bool(config.settings.sonarr_api_key),
            "timezone": config.settings.timezone,
            "path_maps": config.settings.path_maps,
            "file_mgmt": config.settings.file_mgmt,
            "os_api_key_is_set": bool(config.settings.opensubtitles_api_key),
            "os_accounts": [
                {"username": a["username"], "has_password": bool(a.get("password"))}
                for a in config.settings.opensubtitles_accounts
            ],
            "preferred_languages": config.settings.opensubtitles_languages,
            "backup_dir": config.settings.backup_dir,
            "backup_keep": config.settings.backup_keep,
            "backup_include_logs": config.settings.backup_include_logs,
            "play_cache_keep_days": config.settings.play_cache_keep_days,
            "play_cache_max_gb": config.settings.play_cache_max_gb,
            "api_keys": _api_keys_for_page(),
            "remote_sync_url": config.settings.remote_sync_url,
            "remote_sync_api_key_set": bool(config.settings.remote_sync_api_key),
            "remote_sync_enabled": config.settings.remote_sync_enabled,
            "remote_sync_on_startup": config.settings.remote_sync_on_startup,
        },
    )


def _api_keys_for_page() -> list[dict]:
    """The API keys as the Settings page renders them (created as text)."""
    from datetime import datetime

    out = []
    for entry in config.settings.api_keys:
        created = entry.get("created") or 0
        try:
            stamp = datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            stamp = ""
        out.append({
            "name": entry["name"],
            "key": entry["key"],
            "short": f"{entry['key'][:10]}…{entry['key'][-6:]}",
            "created": stamp,
        })
    return out


def _saved(request: Request, message: str) -> Response:
    """Reply to a settings save.

    The Settings page's scripts POST with fetch and render the JSON reply. A
    plain form submit — which happens when the browser is running a stale or
    missing app.js — is redirected back to the page instead of being dropped
    into a raw JSON view, so the values still save.
    """
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/settings", status_code=303)
    return JSONResponse({"ok": True, "message": message})


@router.post("/settings")
async def settings_save(
    request: Request,
    user: str = Depends(require_login),
    jellyfin_url: str = Form(""),
    jellyfin_api_key: str = Form(""),
):
    api_key = jellyfin_api_key.strip() or config.settings.jellyfin_api_key
    config.save_settings(jellyfin_url, api_key)
    log("Jellyfin", "INFO", "Jellyfin settings saved")
    return _saved(request, "Jellyfin settings saved.")


@router.post("/settings/auth")
async def settings_auth_save(
    request: Request,
    user: str = Depends(require_login),
    username: str = Form(...),
    new_password: str = Form(""),
):
    username = username.strip()
    if not username:
        return JSONResponse({"ok": False, "error": "Username cannot be empty."}, status_code=400)
    config.save_auth(username, new_password)
    request.session["user"] = username
    log("Jellyfin", "INFO", "Local login settings saved")
    return _saved(request, "Login settings saved.")


@router.post("/settings/integrations")
async def settings_integrations_save(
    request: Request,
    user: str = Depends(require_login),
    radarr_url: str = Form(""),
    sonarr_url: str = Form(""),
    radarr_api_key: str = Form(""),
    sonarr_api_key: str = Form(""),
):
    config.save_integrations(radarr_url, sonarr_url, radarr_api_key, sonarr_api_key)
    log("Jellyfin", "INFO", "Integration links saved")
    return _saved(request, "Integrations saved.")


@router.post("/settings/timezone")
async def settings_timezone_save(
    request: Request,
    user: str = Depends(require_login),
    timezone: str = Form(...),
):
    from zoneinfo import ZoneInfo

    tz = timezone.strip()
    try:
        ZoneInfo(tz)
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid time zone."}, status_code=400)
    config.save_timezone(tz)
    set_timezone(tz)
    log("Jellyfin", "INFO", f"Time zone set to {tz}")
    return _saved(request, "Time zone saved.")


@router.post("/settings/paths")
async def settings_paths_save(request: Request, user: str = Depends(require_login)):
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON."}, status_code=400)
    if not isinstance(data, dict) or "maps" not in data:
        return JSONResponse({"ok": False, "error": "Missing 'maps'."}, status_code=400)
    config.save_path_maps(data["maps"])
    log("Jellyfin", "INFO", "Media path mappings saved")
    return JSONResponse({"ok": True, "message": "Media paths saved."})


@router.post("/settings/files")
async def settings_files_save(
    request: Request,
    user: str = Depends(require_login),
    enabled: str = Form(""),
):
    config.save_file_mgmt(enabled.strip().lower() in ("1", "true", "yes", "on"))
    state = "enabled" if config.settings.file_mgmt else "disabled"
    log("Jellyfin", "INFO", f"File management {state}")
    return _saved(request, f"File management {state}.")


@router.post("/settings/subtitles")
async def settings_subtitles_save(
    request: Request,
    user: str = Depends(require_login),
    preferred_languages: str = Form(""),
):
    from .subtitles import normalize_language_codes

    languages = normalize_language_codes(preferred_languages) or "en"
    config.save_subtitle_languages(languages)
    log("Jellyfin", "INFO", f"Preferred subtitle languages set to {languages}")
    return _saved(request, "Subtitle preferences saved.")


@router.post("/settings/opensubtitles")
async def settings_opensubtitles_save(
    request: Request,
    user: str = Depends(require_login),
    opensubtitles_api_key: str = Form(""),
):
    # A blank API key keeps the stored value (it is never echoed back to the
    # page), so the key can be saved without retyping it. Accounts have their
    # own add/remove routes below; languages live under Subtitle preferences.
    api_key = opensubtitles_api_key.strip() or config.settings.opensubtitles_api_key
    config.save_opensubtitles(api_key)
    from .opensubtitles import invalidate

    invalidate()
    log("Jellyfin", "INFO", "OpenSubtitles settings saved")
    return _saved(request, "OpenSubtitles settings saved.")


@router.post("/settings/opensubtitles/accounts")
async def settings_opensubtitles_account_add(
    request: Request,
    user: str = Depends(require_login),
    username: str = Form(""),
    password: str = Form(""),
):
    username = username.strip()
    if not username:
        return JSONResponse(
            {"ok": False, "error": "Enter the account's username."}, status_code=400
        )
    if not password:
        return JSONResponse(
            {"ok": False, "error": "Enter the account's password."}, status_code=400
        )
    added = config.add_opensubtitles_account(username, password)
    from .opensubtitles import invalidate

    invalidate()
    log(
        "Jellyfin",
        "INFO",
        f"OpenSubtitles account {'added' if added else 'updated'} ({username})",
    )
    return JSONResponse(
        {
            "ok": True,
            "added": added,
            "message": (
                f"Account {username} added."
                if added
                else f"Account {username} updated."
            ),
        }
    )


@router.post("/settings/opensubtitles/accounts/remove")
async def settings_opensubtitles_account_remove(
    request: Request,
    user: str = Depends(require_login),
    username: str = Form(""),
):
    if config.remove_opensubtitles_account(username):
        from .opensubtitles import invalidate

        invalidate()
        log("Jellyfin", "INFO", f"OpenSubtitles account removed ({username.strip()})")
        return _saved(request, "OpenSubtitles account removed.")
    return JSONResponse(
        {"ok": False, "error": "That account is not in the list."}, status_code=400
    )


def _probe_path(target: str) -> dict:
    """Existence and access flags for one path, for the Settings Test button."""
    probe = {
        "resolved": target,
        "exists": False,
        "is_dir": False,
        "readable": False,
        "writable": False,
    }
    try:
        os.stat(target)
    except OSError:
        return probe
    probe["exists"] = True
    probe["is_dir"] = os.path.isdir(target)
    probe["readable"] = os.access(target, os.R_OK)
    probe["writable"] = os.access(target, os.W_OK)
    return probe


@router.post("/api/paths/test")
async def paths_test(request: Request, user: str = Depends(require_login)):
    try:
        data = await request.json()
    except Exception:
        data = {}
    path = str((data or {}).get("path") or "").strip()
    to = str((data or {}).get("to") or "").strip()
    local = str((data or {}).get("local") or "").strip()
    if not path and not to and not local:
        return JSONResponse({"ok": False, "error": "No path supplied."}, status_code=400)

    # If the row already has a path, test that directly (it's what the user is
    # trying to reach). Otherwise resolve the Jellyfin path through the saved
    # mappings. The optional local path is probed too, so a Subber-only path can
    # be checked from the same button.
    target = to if to else resolve_path(path, config.settings.path_maps)
    result = {"ok": True, "path": path or to or local, **_probe_path(target)}
    local_target = local if local else resolve_local_path(
        path, config.settings.path_maps
    )
    if local_target:
        result["local"] = _probe_path(local_target)
    return JSONResponse(result)


@router.get("/api/paths/folder")
async def paths_folder(
    path: str = "",
    is_dir: bool = False,
    user: str = Depends(require_login),
):
    """Resolve a row's Jellyfin path to the folder a client can copy.

    The browser cannot launch Explorer on a remote device, and the rows carry
    the path Jellyfin reported, not the mapped one. This returns the folder
    after the same Media-path translation the file browser uses. It touches no
    files, so a missing share can never make the dialog wait.
    """
    raw = path.strip()
    if not raw:
        return JSONResponse(
            {"ok": False, "error": "No path supplied."}, status_code=400
        )
    maps = config.settings.path_maps
    target = resolve_path(raw, maps)
    local = resolve_local_path(raw, maps)
    return JSONResponse(
        {
            "ok": True,
            "folder": display_path(folder_of(target, is_dir)),
            "local_folder": display_path(folder_of(local, is_dir)),
            "mapped": target != raw or bool(local),
        }
    )




@router.post("/settings/play-cache")
async def settings_play_cache_save(
    request: Request,
    user: str = Depends(require_login),
    keep_days: str = Form("7"),
    max_gb: str = Form("5"),
):
    try:
        days = int(keep_days)
        gb = int(max_gb)
    except (TypeError, ValueError):
        return JSONResponse(
            {"ok": False, "error": "Retention must be whole numbers."}, status_code=400
        )
    if not 1 <= days <= 365 or not 1 <= gb <= 1024:
        return JSONResponse(
            {"ok": False, "error": "Days must be 1–365 and the size cap 1–1024 GB."},
            status_code=400,
        )
    config.save_play_cache(days, gb)
    log(
        "Settings",
        "INFO",
        f"Player cache retention saved "
        f"(keep {config.settings.play_cache_keep_days} days, "
        f"max {config.settings.play_cache_max_gb} GB)",
    )
    return _saved(request, "Player cache settings saved.")


@router.post("/settings/api-keys")
async def settings_api_keys_create(
    request: Request,
    user: str = Depends(require_login),
    name: str = Form(""),
):
    name = name.strip()
    if not name:
        return JSONResponse(
            {"ok": False, "error": "Give the key a name so you know what it is for."},
            status_code=400,
        )
    if len(name) > 64:
        return JSONResponse(
            {"ok": False, "error": "Key names are at most 64 characters."},
            status_code=400,
        )
    key = config.create_api_key(name)
    log("Settings", "INFO", f"API key created ({name})")
    return JSONResponse({"ok": True, "key": key, "message": "API key created."})


@router.post("/settings/api-keys/revoke")
async def settings_api_keys_revoke(
    request: Request,
    user: str = Depends(require_login),
    key: str = Form(""),
):
    if config.revoke_api_key((key or "").strip()):
        log("Settings", "INFO", "API key revoked")
        return _saved(request, "API key revoked.")
    return JSONResponse(
        {"ok": False, "error": "That API key does not exist."}, status_code=400
    )


@router.post("/settings/remote-sync")
async def settings_remote_sync_save(
    request: Request,
    user: str = Depends(require_login),
    url: str = Form(""),
    api_key: str = Form(""),
    enabled: str = Form(""),
    on_startup: str = Form(""),
):
    key = api_key.strip() or config.settings.remote_sync_api_key
    config.save_remote_sync(
        url,
        key,
        enabled.strip().lower() in ("1", "true", "yes", "on"),
        on_startup.strip().lower() in ("1", "true", "yes", "on"),
    )
    log("Settings", "INFO", "Remote sync settings saved")
    return _saved(request, "Remote sync settings saved.")


@router.post("/api/remotesync/run")
async def remotesync_run(request: Request, user: str = Depends(require_login)):
    """Pull the configured remote export into this server's stores, now."""
    result = await run_import(
        config.settings.remote_sync_url, config.settings.remote_sync_api_key
    )
    if result.get("ok"):
        message = (
            f"Imported {result['rows']} media item(s) and "
            f"{result['scanned']} scan entrie(s)."
        )
        notifications.publish(
            "success",
            "Remote sync complete",
            message,
            source="Remote sync",
            tab="Remote sync",
            user=user,
            url="/settings",
            link_label="Open Settings",
        )
        return JSONResponse({"ok": True, "message": message, **result})
    error = result.get("error") or "Import failed."
    notifications.publish(
        "error",
        "Remote sync failed",
        error,
        source="Remote sync",
        tab="Remote sync",
        user=user,
        url="/logs",
        link_label="View logs",
    )
    return JSONResponse({"ok": False, "error": error}, status_code=502)














@router.get("/settings/export")
async def settings_export(request: Request, user: str = Depends(require_login)):
    payload = config.export_settings()
    body = json.dumps(payload, indent=2)
    log("Jellyfin", "INFO", "Settings exported")
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="jftools-settings.json"'},
    )


@router.get("/api/profiles")
async def api_profiles(user: str = Depends(require_login)):
    return JSONResponse({"ok": True, "profiles": config.settings.filter_profiles})


@router.post("/api/profiles")
async def api_profiles_save(
    request: Request,
    user: str = Depends(require_login),
    page: str = Form(""),
    profiles: str = Form(""),
):
    """Replace the saved filter profiles for one page (Search / Movie Match)."""
    page = page.strip()
    if not page:
        return JSONResponse({"ok": False, "error": "No page given."}, status_code=400)
    try:
        data = json.loads(profiles)
    except ValueError:
        return JSONResponse(
            {"ok": False, "error": "Profiles are not valid JSON."}, status_code=400
        )
    if not isinstance(data, dict):
        return JSONResponse(
            {"ok": False, "error": "Profiles must be a JSON object."}, status_code=400
        )
    config.save_filter_profiles(page, data)
    return JSONResponse({"ok": True, "profiles": config.settings.filter_profiles})


@router.post("/settings/import")
async def settings_import(
    request: Request,
    user: str = Depends(require_login),
    file: UploadFile = File(...),
):
    raw = await file.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"ok": False, "error": "File is not valid JSON."}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse(
            {"ok": False, "error": "Settings file must be a JSON object."}, status_code=400
        )

    new_tz = str(data.get("timezone") or "").strip()
    if new_tz:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(new_tz)
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid time zone in file."}, status_code=400)

    config.import_settings(data)
    if new_tz:
        set_timezone(config.settings.timezone)
    request.session["user"] = config.resolved_username
    log("Jellyfin", "INFO", "Settings imported")
    return JSONResponse({"ok": True, "message": "Settings imported."})


# ---- API --------------------------------------------------------------------


@router.post("/api/settings/test")
async def settings_test(
    request: Request,
    user: str = Depends(require_login),
    jellyfin_url: str = Form(""),
    jellyfin_api_key: str = Form(""),
):
    url = jellyfin_url.strip()
    api_key = jellyfin_api_key.strip() or config.settings.jellyfin_api_key
    client = JellyfinClient(url, api_key)
    try:
        info = await client.get_system_info()
    except JellyfinError as exc:
        log("Jellyfin", "ERROR", f"Test connection: {exc}")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    log("Jellyfin", "INFO", "Test connection OK")
    return JSONResponse(
        {
            "ok": True,
            "type": "kv",
            "title": "Connection OK",
            "items": [
                ["Server name", info.get("ServerName", "?")],
                ["Version", info.get("Version", "?")],
                ["Operating system", info.get("OperatingSystem", "?")],
            ],
        }
    )


@router.post("/api/settings/opensubtitles/test")
async def settings_opensubtitles_test(
    request: Request,
    user: str = Depends(require_login),
    opensubtitles_api_key: str = Form(""),
):
    from .opensubtitles import OpenSubtitlesError, OpenSubtitlesPool

    api_key = opensubtitles_api_key.strip() or config.settings.opensubtitles_api_key
    pool = OpenSubtitlesPool(api_key, list(config.settings.opensubtitles_accounts))
    try:
        accounts = await pool.test()
    except OpenSubtitlesError as exc:
        log("Jellyfin", "ERROR", f"OpenSubtitles test: {exc}")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    items = []
    for index, entry in enumerate(accounts):
        name = entry.get("username") or ""
        label = "Account" if not name else f"Account {index + 1} ({name})"
        if entry.get("anonymous"):
            items.append(["API key", "accepted"])
            items.append(
                ["Account", "anonymous — add an account for a higher daily quota"]
            )
            continue
        if entry.get("error"):
            items.append([label, f"failed — {entry['error']}"])
            continue
        info = entry.get("user") or {}
        used = info.get("downloads_count")
        allowed = info.get("allowed_downloads")
        level = info.get("level") or ("VIP" if info.get("vip") else "?")
        if isinstance(used, int) and isinstance(allowed, int):
            items.append([label, f"{level} · {used} / {allowed} downloads used today"])
        elif isinstance(allowed, int):
            items.append([label, f"{level} · {allowed} downloads a day"])
        else:
            items.append([label, level])
    log("Jellyfin", "INFO", "OpenSubtitles test OK")
    return JSONResponse(
        {"ok": True, "type": "kv", "title": "OpenSubtitles OK", "items": items}
    )
