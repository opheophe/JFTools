"""JFTools web dashboard application."""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware

from . import backup, notifications
from .about import check_for_updates, router as about_router
from .audio import router as audio_router
from .auth import clear_failures, is_locked, is_local_ip, record_failure, verify_credentials
from .config import config
from .files import router as files_router
from .jellyfin.client import JellyfinClient, JellyfinError, close_shared_client, get_client
from .jellyfin_id import migrate_cached_series, router as jellyfin_id_router
from .formats import router as formats_router
from .libraries import router as libraries_router
from .logs import log, router as logs_router
from .media import router as media_router
from .notifications import router as notifications_router
from .paths import display_path, folder_of, resolve_local_path, resolve_path
from .player import prune_play_cache, router as player_router
from .remotesync import run_import
from .remux import router as remux_router
from .scheduler import router as scheduler_router, set_timezone, shutdown_scheduler, start_scheduler
from .subtitle_cache import prune_subtitle_cache
from .subtitle_files import router as subtitle_files_router
from .subtitles import router as subtitles_router
from .settings_routes import _saved, router as settings_router
from .backup_routes import router as backup_router
from .jellyfin_routes import router as jellyfin_router
from .users import router as users_router
from .web import BASE_DIR, RevalidatedStaticFiles, require_login, templates


@asynccontextmanager
async def lifespan(app):
    removed = migrate_cached_series()
    if removed:
        log("Movie Match", "INFO", f"Removed {removed} legacy series row(s)")
    start_scheduler()
    asyncio.create_task(check_for_updates())
    prune_play_cache()
    prune_subtitle_cache()
    if config.settings.remote_sync_enabled and config.settings.remote_sync_on_startup:
        asyncio.create_task(_startup_remote_sync())
    yield
    shutdown_scheduler()
    await close_shared_client()
    from .opensubtitles import close_shared_client as close_os_client

    await close_os_client()


async def _startup_remote_sync() -> None:
    """Run the configured remote import once the server is fully up.

    Waits a few seconds so uvicorn has bound the port and the app is serving
    before any request goes out; the import itself is backgrounded and its
    result only logged, so a slow or unreachable remote never blocks startup.
    """
    await asyncio.sleep(5)
    result = await run_import(
        config.settings.remote_sync_url, config.settings.remote_sync_api_key
    )
    if result.get("ok"):
        log(
            "Remote sync",
            "INFO",
            f"Startup import: {result['rows']} media item(s), "
            f"{result['scanned']} scan entrie(s)",
        )
    else:
        log("Remote sync", "WARN", f"Startup import failed: {result.get('error')}")


app = FastAPI(title="JFTools", lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=config.secret_key,
    https_only=config.cookie_secure,
    same_site="lax",
)

app.mount("/static", RevalidatedStaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.mount(
    "/resources",
    RevalidatedStaticFiles(directory=str(BASE_DIR.parent / "resources")),
    name="resources",
)


@app.middleware("http")
async def _pages_are_not_cached(request: Request, call_next):
    """Never let a browser keep a rendered page.

    A cached page served next to a stale script (or the reverse) is how the
    Settings form ends up posting natively instead of through fetch, which
    reloads the page and saves nothing.
    """
    response = await call_next(request)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def _wait_for_restart(request: Request, call_next):
    """Refuse settings writes after a restore has replaced config.json.

    The running process still has the old settings in memory; letting a save
    through would write them back over the restored file.
    """
    if (
        backup.RESTORED
        and request.method == "POST"
        and (
            request.url.path.startswith("/settings")
            or request.url.path == "/api/profiles"
            or request.url.path == "/api/formats/profiles"
            or request.url.path == "/api/formats/probe"
        )
    ):
        return JSONResponse(
            {"ok": False, "error": "Restart JFTools to finish applying the restored backup."},
            status_code=409,
            headers={"Cache-Control": "no-store"},
        )
    return await call_next(request)

app.include_router(about_router)
app.include_router(audio_router)
app.include_router(files_router)
app.include_router(formats_router)
app.include_router(jellyfin_id_router)
app.include_router(libraries_router)
app.include_router(logs_router)
app.include_router(media_router)
app.include_router(notifications_router)
app.include_router(player_router)
app.include_router(remux_router)
app.include_router(scheduler_router)
app.include_router(subtitles_router)
app.include_router(subtitle_files_router)
app.include_router(settings_router)
app.include_router(backup_router)
app.include_router(jellyfin_router)
app.include_router(users_router)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"




# ---- pages ------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, user: str = Depends(require_login)):
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "request": request,
            "jellyfin_configured": config.jellyfin_configured,
        },
    )


def _setup_error(request: Request, message: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "setup.html",
        {"request": request, "error": message},
        status_code=400,
    )


@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    if not config.needs_setup:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "setup.html", {"request": request, "error": None})


@app.post("/setup", response_class=HTMLResponse)
async def setup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if not config.needs_setup:
        return RedirectResponse("/", status_code=303)

    username = username.strip()
    if not username:
        return _setup_error(request, "Username cannot be empty.")
    if len(password) < 8:
        return _setup_error(request, "Password must be at least 8 characters.")
    if password != confirm_password:
        return _setup_error(request, "Passwords do not match.")

    config.save_auth(username, password)
    request.session["user"] = username
    log("Jellyfin", "INFO", f"Initial login created: {username}")
    return RedirectResponse("/", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if config.needs_setup:
        return RedirectResponse("/setup", status_code=303)
    if request.session.get("user"):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    if config.needs_setup:
        return RedirectResponse("/setup", status_code=303)
    ip = _client_ip(request)
    if is_locked(ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"request": request, "error": "Too many failed attempts. Try again later."},
            status_code=429,
        )

    # 1. Local password — only accepted from the local network (localhost/LAN).
    if is_local_ip(ip) and verify_credentials(config, username, password):
        clear_failures(ip)
        request.session["user"] = username
        log("Jellyfin", "INFO", f"Login: {username} (local password)")
        return RedirectResponse("/", status_code=303)

    # 2. Jellyfin admin account — accepted from anywhere (once configured).
    jf_user = {}
    if config.jellyfin_configured:
        try:
            client = get_client()
            jf_user = await client.authenticate_user(username, password)
        except JellyfinError:
            jf_user = {}
    if jf_user.get("Policy", {}).get("IsAdministrator"):
        clear_failures(ip)
        request.session["user"] = username
        log("Jellyfin", "INFO", f"Login: {username} (Jellyfin admin)")
        return RedirectResponse("/", status_code=303)

    record_failure(ip)
    log("Jellyfin", "WARN", f"Failed login: {username}")
    return templates.TemplateResponse(
        request,
        "login.html",
        {"request": request, "error": "Invalid username or password."},
        status_code=401,
    )


@app.post("/logout")
async def logout(request: Request, user: str = Depends(require_login)):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)



async def api_key_or_login(request: Request) -> str:
    """A session login or one of the Settings API keys.

    The media export is read-only, but it contains the whole library, so it
    must not be public: a logged-in user or a bearer of a named API key may
    read it. Returns the username or the key's name.
    """
    key = (request.headers.get("x-api-key") or "").strip()
    if not key:
        key = (request.query_params.get("api_key") or "").strip()
    entry = config.valid_api_key(key)
    if entry:
        return entry["name"]
    return await require_login(request)


@app.get("/api/sync/export")
async def sync_export(request: Request, user: str = Depends(api_key_or_login)):
    """The Movie Match rows and the subtitle/audio scan store, as one JSON
    document another JFTools instance can import with Remote sync."""
    from . import jellyfin_id, subtitles
    from .version import current_version

    id_state = jellyfin_id._state
    sub_state = subtitles._state
    return JSONResponse({
        "ok": True,
        "app": "jftools",
        "version": current_version(),
        "media": {
            "rows": id_state["rows"],
            "marks": sorted(id_state["marks"]),
            "favorites": id_state["favorites"],
            "last_sync": id_state["last_sync"],
        },
        "scans": {
            "files": sub_state["files"],
            "ok": sub_state["ok"],
            "full_scan_at": sub_state.get("full_scan_at"),
            "change_scan_at": sub_state.get("change_scan_at"),
        },
    })




@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
