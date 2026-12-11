"""Durable in-app task notifications.

Long-running actions (track edits, subtitle sync/delete, scans, scheduled jobs)
publish a small event here when they finish. The browser polls
``/api/notifications`` and shows new events as top-right toasts; the bell keeps
the recent history even after a page reload. Clicking an event in either place
opens its details: the task's own log lines, with warnings and errors, kept with
the event so the result stays readable after a reload.

Events are deliberately explicit task results rather than parsed log lines: a
log line has no stable severity/category and parsing every warning would make
the notification centre noisy. The store is bounded and persisted to
``data/notifications.json`` so a result is not lost when the page that started
the task goes away.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from . import logs
from .config import config
from .web import require_login

router = APIRouter()

MAX_EVENTS = 200
MAX_AGE_SECONDS = 14 * 24 * 60 * 60
MAX_MESSAGE_CHARS = 4000
MAX_DETAIL_LINES = 200
# Log lines can be long (ffprobe prints the whole path and its reason on the
# last line); a low cap here would cut the log entry mid-path in the details
# view even though the log file has the full text.
MAX_DETAIL_CHARS = MAX_MESSAGE_CHARS
# Quick actions do not announce a start time; their own log lines arrive within
# seconds of publishing, so a short window keeps unrelated activity out.
DETAIL_WINDOW_SECONDS = 180
KINDS = {"success", "error", "warning", "info"}
# A notification's effective severity is the worst of its own kind and any
# attached log line, so a "success" that carries an ERROR line displays as an
# error in the toast, list, detail view and badge.
SEVERITY_RANK = {"info": 0, "success": 1, "warning": 2, "error": 3}
_ERROR_LEVELS = {"ERROR", "CRITICAL", "FATAL", "CRIT"}
_WARNING_LEVELS = {"WARN", "WARNING"}

_STORE_FILE = config.data_dir / "notifications.json"
_lock = threading.RLock()
_events: list[dict[str, Any]] = []
_next_id = 1
_loaded = False


def _clean_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _clean_details(value: Any) -> list[dict]:
    """Normalize captured log lines and keep the payload bounded."""
    details: list[dict] = []
    for item in value or ():
        if not isinstance(item, dict):
            continue
        message = _clean_text(item.get("message"), MAX_DETAIL_CHARS)
        if not message:
            continue
        try:
            ts = float(item.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        level = _clean_text(item.get("level"), 10).upper() or "INFO"
        details.append({"ts": ts, "level": level, "message": message})
        if len(details) >= MAX_DETAIL_LINES:
            break
    return details


def _level_severity(level: Any) -> str | None:
    """Map a log level to the severity it implies, or None for INFO/DEBUG."""
    name = str(level or "").strip().upper()
    if name in _ERROR_LEVELS:
        return "error"
    if name in _WARNING_LEVELS:
        return "warning"
    return None


def _severity(event: dict) -> str:
    """The worst severity in an event: its kind plus every detail line."""
    kind = event.get("kind") if event.get("kind") in KINDS else "info"
    severity = kind
    rank = SEVERITY_RANK[kind]
    for item in event.get("details") or []:
        line = _level_severity(item.get("level"))
        if line is not None and SEVERITY_RANK[line] > rank:
            severity = line
            rank = SEVERITY_RANK[line]
    return severity


def _detail_filters(value: Any) -> list[str]:
    """Normalize ``detail_match`` into case-insensitive needles."""
    if isinstance(value, str):
        values: list[Any] = [value]
    else:
        try:
            values = list(value or ())
        except TypeError:
            values = [value]
    return [str(item).strip().casefold() for item in values if str(item).strip()]


def _filter_details(
    details: list[dict] | None, needles: list[str]
) -> list[dict] | None:
    """Keep only log lines that mention one of ``needles``.

    Quick actions share a log tab, so a burst of concurrent work otherwise puts
    another file's lines in this task's details. The media name is in every
    line the task itself logs, which makes it a reliable scope.
    """
    if not needles:
        return details
    return [
        item
        for item in (details or [])
        if any(
            needle in str(item.get("message") or "").casefold()
            for needle in needles
        )
    ]


def _visible(event: dict, user: str | None) -> bool:
    owner = event.get("user")
    return owner is None or owner == user


def _prune_locked() -> None:
    cutoff = time.time() - MAX_AGE_SECONDS
    _events[:] = [e for e in _events if float(e.get("ts") or 0) >= cutoff]
    if len(_events) > MAX_EVENTS:
        del _events[: len(_events) - MAX_EVENTS]


def _load_locked() -> None:
    global _loaded, _events, _next_id
    if _loaded:
        return
    try:
        data = json.loads(_STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    raw = data.get("events") if isinstance(data, dict) else None
    events: list[dict[str, Any]] = []
    max_id = 0
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        try:
            event_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        kind = item.get("kind") if item.get("kind") in KINDS else "info"
        ts = float(item.get("ts") or 0)
        if not ts:
            continue
        event = {
            "id": event_id,
            "ts": ts,
            "kind": kind,
            "title": _clean_text(item.get("title"), 200),
            "message": _clean_text(item.get("message"), MAX_MESSAGE_CHARS),
            "source": _clean_text(item.get("source"), 80),
            "user": item.get("user") if isinstance(item.get("user"), str) else None,
            "url": _clean_text(item.get("url"), 500),
            "link_label": _clean_text(item.get("link_label"), 80),
            "tab": _clean_text(item.get("tab"), 80),
            "duration": _float_or_none(item.get("duration")),
            "details": _clean_details(item.get("details")),
        }
        events.append(event)
        max_id = max(max_id, event_id)
    _events = events
    try:
        stored_next = int(data.get("next_id") or 0)
    except (TypeError, ValueError):
        stored_next = 0
    _next_id = max(max_id + 1, stored_next, 1)
    _prune_locked()
    _loaded = True


def _save_locked() -> None:
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = _STORE_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"next_id": _next_id, "events": _events}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(_STORE_FILE)
    except OSError:
        # Notifications must never make the task that produced them fail.
        pass


def _float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def publish(
    kind: str,
    title: str,
    message: str = "",
    *,
    source: str = "",
    user: str | None = None,
    url: str = "",
    link_label: str = "",
    tab: str = "",
    started: float | None = None,
    details: list[dict] | None = None,
    duration: float | None = None,
    detail_match: str | list[str] | tuple[str, ...] | None = None,
) -> int | None:
    """Record one notification and return its id (or ``None`` on failure).

    ``tab`` names the log tab the task wrote to. Unless explicit ``details`` are
    given, the task's recent log lines (since ``started``, or the last few
    minutes for a quick action) are attached so clicking the notification shows
    what actually happened, warnings and all.

    ``detail_match`` narrows those lines to ones mentioning the file(s) the task
    worked on (case-insensitive). Tasks on one tab run concurrently, so without
    it a quick action can attach another file's log lines to its result.
    """
    global _next_id
    try:
        if details is None and tab:
            since = started if started else time.time() - DETAIL_WINDOW_SECONDS
            details = logs.recent(tab, since=since, limit=MAX_DETAIL_LINES)
        details = _filter_details(details, _detail_filters(detail_match))
        with _lock:
            _load_locked()
            event = {
                "id": _next_id,
                "ts": time.time(),
                "kind": kind if kind in KINDS else "info",
                "title": _clean_text(title, 200),
                "message": _clean_text(message, MAX_MESSAGE_CHARS),
                "source": _clean_text(source, 80),
                "user": user if isinstance(user, str) and user.strip() else None,
                "url": _clean_text(url, 500),
                "link_label": _clean_text(link_label, 80),
                "tab": _clean_text(tab, 80),
                "duration": _float_or_none(duration),
                "details": _clean_details(details),
            }
            _next_id += 1
            _events.append(event)
            _prune_locked()
            _save_locked()
            return int(event["id"])
    except Exception:  # noqa: BLE001 — never break the operation being reported
        return None


def _summary(event: dict) -> dict:
    """Event without its log lines, plus how many are there and how bad they are."""
    out = {key: value for key, value in event.items() if key != "details"}
    details = event.get("details") or []
    out["severity"] = _severity(event)
    out["detail_count"] = len(details)
    out["warning_count"] = sum(
        1 for item in details
        if _level_severity(item.get("level")) in ("warning", "error")
    )
    out["error_count"] = sum(
        1 for item in details if _level_severity(item.get("level")) == "error"
    )
    return out


def query(
    after: int | None = None,
    limit: int = 50,
    user: str | None = None,
) -> tuple[list[dict], int, bool]:
    """Return ``(events, latest_id, more)`` for one browser.

    ``after`` returns events newer than that id in ascending order. Without it,
    the newest ``limit`` events are returned (also ascending). ``latest_id`` is
    the global sequence head so a client can skip events it cannot see without
    re-reading them forever. Log details are omitted here (the poller only needs
    them once the user opens an event).
    """
    with _lock:
        _load_locked()
        try:
            limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            limit = 50
        try:
            after_id = int(after) if after is not None else None
        except (TypeError, ValueError):
            after_id = None

        visible = [e for e in _events if _visible(e, user)]
        if after_id is not None:
            visible = [e for e in visible if int(e["id"]) > after_id]
            more = len(visible) > limit
            items = visible[:limit]
        else:
            more = len(visible) > limit
            items = visible[-limit:]
        latest = max((int(e["id"]) for e in _events), default=0)
        return [_summary(e) for e in items], latest, more


def get(event_id: int | str, user: str | None = None) -> dict | None:
    """One full event (including its log lines), or None if not visible."""
    try:
        wanted = int(event_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        _load_locked()
        for event in _events:
            if int(event["id"]) == wanted and _visible(event, user):
                out = dict(event)
                out["severity"] = _severity(event)
                return out
    return None


def latest_id() -> int:
    with _lock:
        _load_locked()
        return max((int(e["id"]) for e in _events), default=0)


def _reset_for_tests() -> None:
    """Clear the in-memory store; the next call reloads ``_STORE_FILE``."""
    global _loaded, _events, _next_id
    with _lock:
        _loaded = False
        _events = []
        _next_id = 1


@router.get("/api/notifications")
async def api_notifications(
    after: int | None = None,
    limit: int = 50,
    user: str = Depends(require_login),
):
    items, latest, more = query(after=after, limit=limit, user=user)
    return JSONResponse(
        {"ok": True, "items": items, "latest": latest, "more": more},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/notifications/{event_id}")
async def api_notification(
    event_id: str,
    user: str = Depends(require_login),
):
    event = get(event_id, user)
    if event is None:
        return JSONResponse(
            {"ok": False, "error": "Notification not found."},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"ok": True, "item": event},
        headers={"Cache-Control": "no-store"},
    )
