"""Jellyfin library scan and activity routes."""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .config import config
from .jellyfin.client import JellyfinError, get_client
from .logs import log
from .web import require_login

router = APIRouter()


def _jellyfin_unconfigured() -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "error": "Jellyfin is not configured. Add the URL and API key on the Settings page.",
        },
        status_code=400,
    )


_SCAN_WINDOW_SECONDS = 300
_recent_scans: list[dict] = []


def _record_scan(name: str) -> None:
    now = time.time()
    _recent_scans[:] = [s for s in _recent_scans if now - s["started_at"] < _SCAN_WINDOW_SECONDS]
    _recent_scans.append({"name": name, "started_at": now})

@router.post("/api/jellyfin/scan/{library_id}")
async def jellyfin_scan_library(
    library_id: str,
    request: Request,
    user: str = Depends(require_login),
):
    if not config.jellyfin_configured:
        return _jellyfin_unconfigured()
    client = get_client()
    try:
        libs = await client.get_libraries()
        lib = next((l for l in libs if l.get("ItemId") == library_id), None)
        if lib is None:
            return JSONResponse({"ok": False, "error": "Library not found."}, status_code=404)
        locations = lib.get("Locations") or []
        if not locations:
            return JSONResponse({"ok": False, "error": "Library has no folder paths."}, status_code=400)
        await client.scan_paths(locations)
    except JellyfinError as exc:
        log("Jellyfin", "ERROR", f"Scan {lib.get('Name', '?')}: {exc}")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    _record_scan(lib.get("Name", "library"))
    log("Jellyfin", "INFO", f"Scan started: {lib.get('Name', 'library')}")
    return JSONResponse({"ok": True, "message": f"Scan started for {lib.get('Name', 'library')}."})


@router.post("/api/jellyfin/scan-all")
async def jellyfin_scan_all(request: Request, user: str = Depends(require_login)):
    if not config.jellyfin_configured:
        return _jellyfin_unconfigured()
    client = get_client()
    try:
        await client.scan_all()
    except JellyfinError as exc:
        log("Jellyfin", "ERROR", f"Scan all: {exc}")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    _record_scan("all libraries")
    log("Jellyfin", "INFO", "Scan all started")
    return JSONResponse({"ok": True, "message": "Full library scan started."})


@router.get("/api/jellyfin/tasks")
async def jellyfin_tasks(request: Request, user: str = Depends(require_login)):
    if not config.jellyfin_configured:
        return _jellyfin_unconfigured()
    client = get_client()
    try:
        tasks = await client.get_scheduled_tasks()
    except JellyfinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    running = []
    for t in tasks:
        if t.get("State") == "Running":
            running.append(
                {
                    "name": t.get("Name") or t.get("Key") or "?",
                    "key": t.get("Key", ""),
                    "progress": t.get("CurrentProgressPercentage"),
                }
            )
    now = time.time()
    recent_scans = [
        {"name": s["name"], "age": int(now - s["started_at"])}
        for s in _recent_scans
        if now - s["started_at"] < _SCAN_WINDOW_SECONDS
    ]
    return JSONResponse({"ok": True, "running": running, "recent_scans": recent_scans})


@router.get("/api/jellyfin/activity")
async def jellyfin_activity(request: Request, user: str = Depends(require_login)):
    if not config.jellyfin_configured:
        return _jellyfin_unconfigured()
    client = get_client()
    try:
        entries = await client.get_activity_log(limit=50)
    except JellyfinError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    items = []
    for e in entries:
        raw_date = e.get("Date") or ""
        items.append(
            {
                "name": e.get("Name", ""),
                "short_overview": e.get("ShortOverview", ""),
                "date": raw_date[:19].replace("T", " "),
                "severity": e.get("Severity", ""),
            }
        )
    return JSONResponse({"ok": True, "entries": items})
