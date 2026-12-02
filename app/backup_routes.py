"""Backup settings and backup-file routes."""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from . import backup
from .config import config
from .logs import log
from .settings_routes import _saved
from .web import require_login

router = APIRouter()


@router.post("/settings/backup")
async def settings_backup_save(
    request: Request,
    user: str = Depends(require_login),
    backup_dir: str = Form(""),
    backup_keep: str = Form("7"),
    backup_include_logs: str = Form(""),
):
    raw = backup_dir.strip()
    if raw:
        folder = Path(raw).expanduser()
        if not folder.is_absolute():
            return JSONResponse(
                {"ok": False, "error": "Backup folder must be an absolute path, e.g. /backups."},
                status_code=400,
            )
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".jftools-write-test"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": f"Cannot write to {folder}: {exc}"},
                status_code=400,
            )
        raw = str(folder)
    try:
        keep = int(backup_keep)
    except (TypeError, ValueError):
        return JSONResponse(
            {"ok": False, "error": "Keep last must be a whole number between 0 and 100."},
            status_code=400,
        )
    if keep < 0 or keep > 100:
        return JSONResponse(
            {"ok": False, "error": "Keep last must be between 0 and 100."},
            status_code=400,
        )
    include_logs = backup_include_logs.strip().lower() in ("1", "true", "yes", "on")
    config.save_backup_settings(raw, keep, include_logs)
    log("Backup", "INFO", f"Backup settings saved (keep={keep}, logs={include_logs})")
    return _saved(request, "Backup settings saved.")


@router.get("/settings/backup/download")
async def settings_backup_download(user: str = Depends(require_login)):
    try:
        data = await asyncio.to_thread(backup.build_zip)
    except backup.BackupError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    name = time.strftime("jftools-backup-%Y%m%d-%H%M%S.zip")
    log("Backup", "INFO", f"Backup downloaded ({len(data)} bytes)")
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/api/backup/list")
async def api_backup_list(user: str = Depends(require_login)):
    return JSONResponse(
        {
            "ok": True,
            "backups": backup.list_backups(),
            "keep": config.settings.backup_keep,
            "dir": str(backup.backup_dir()),
        }
    )


@router.post("/api/backup/now")
async def api_backup_now(user: str = Depends(require_login)):
    try:
        info = await asyncio.to_thread(backup.create_backup)
    except backup.BackupError as exc:
        notifications.publish(
            "error",
            "Backup failed",
            str(exc),
            source="Backup",
            tab="Backup",
            user=user,
            url="/logs",
            link_label="View logs",
        )
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    notifications.publish(
        "success",
        "Backup complete",
        f"Created {info['name']}.",
        source="Backup",
        tab="Backup",
        user=user,
        url="/settings",
        link_label="Open Settings",
    )
    return JSONResponse(
        {
            "ok": True,
            "message": f"Backup created: {info['name']}",
            "backup": info,
            "backups": backup.list_backups(),
            "keep": config.settings.backup_keep,
        }
    )


@router.get("/api/backup/file")
async def api_backup_file(name: str, user: str = Depends(require_login)):
    try:
        path = backup.path_for(name)
    except backup.BackupError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not path.is_file():
        return JSONResponse({"ok": False, "error": "Backup not found."}, status_code=404)
    return FileResponse(path, media_type="application/zip", filename=name)


@router.post("/api/backup/delete")
async def api_backup_delete(
    user: str = Depends(require_login),
    name: str = Form(""),
):
    try:
        path = backup.path_for(name)
    except backup.BackupError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if not path.is_file():
        return JSONResponse({"ok": False, "error": "Backup not found."}, status_code=404)
    try:
        path.unlink()
    except OSError as exc:
        return JSONResponse(
            {"ok": False, "error": f"Could not delete the backup: {exc}"},
            status_code=400,
        )
    log("Backup", "INFO", f"Backup deleted: {name}")
    return JSONResponse(
        {
            "ok": True,
            "message": f"Deleted {name}.",
            "backups": backup.list_backups(),
            "keep": config.settings.backup_keep,
        }
    )


@router.post("/api/backup/restore")
async def api_backup_restore(
    user: str = Depends(require_login),
    file: UploadFile = File(...),
):
    raw = await file.read(backup.MAX_RESTORE_BYTES + 1)
    if len(raw) > backup.MAX_RESTORE_BYTES:
        return JSONResponse(
            {"ok": False, "error": "The archive is too large to restore."},
            status_code=413,
        )
    try:
        info = await asyncio.to_thread(backup.restore_archive, raw)
    except backup.BackupError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse(
        {
            "ok": True,
            "message": (
                f"Restored {info['restored']} file(s). "
                "Restart JFTools to apply the backup."
            ),
            "restart_required": True,
        }
    )
