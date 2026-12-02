"""Jellyfin item and favorite fetching for Movie Match.

A fetch walks every Jellyfin library (one paged request per 500 items), shapes
each item into the small row the dashboard stores, and collects favorites per
user. Nothing here writes the cache; :mod:`app.jellyfin_id` owns that.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from .jellyfin.client import JellyfinClient, JellyfinError
from .jellyfin_match import clean_release_tags, name_match_score, year_match_category

def _item_title(it: dict) -> str:
    if it.get("Type") == "Episode":
        return it.get("SeriesName") or it.get("Name") or ""
    return it.get("Name") or ""


def _item_display(it: dict) -> str:
    name = it.get("Name") or ""
    series = it.get("SeriesName") or ""
    year = it.get("ProductionYear")
    if it.get("Type") == "Episode" and series:
        return f"{series} — {name}"
    if year:
        return f"{name} ({year})"
    return name


def _as_int(value) -> int:
    """Jellyfin normally sends ints; a stray string must not abort the fetch."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _lower(value) -> str:
    return str(value or "").lower()


def _compact_format(it: dict) -> dict | None:
    """Shrink Jellyfin's ``MediaSources`` into the small blob the Formats tab uses.

    The full ``MediaSources`` payload is far too large to keep for 26k rows and
    carries a lot the tab never reads (stream URLs, chapters, attachment lists).
    Only the container, the first video stream's codec/profile/size/depth/HDR
    type, and the audio codecs are kept::

        {"c": "mp4",
         "v": {"c": "av1", "p": "Main", "w": 1920, "h": 1080, "d": 8, "r": "SDR"},
         "a": [{"c": "opus", "ch": 2, "l": "eng"}]}

    ``None`` means Jellyfin reported no media source (the Formats tab shows it as
    unknown) and the key is simply absent on rows fetched by older versions.
    """
    sources = it.get("MediaSources") or []
    if not sources:
        return None
    source = sources[0]
    video = None
    audio: list[dict] = []
    for stream in source.get("MediaStreams") or []:
        kind = stream.get("Type")
        if kind == "Video" and video is None:
            video = {
                "c": _lower(stream.get("Codec")),
                "p": str(stream.get("Profile") or ""),
                "w": _as_int(stream.get("Width")),
                "h": _as_int(stream.get("Height")),
                "d": _as_int(stream.get("BitDepth")),
                "r": str(stream.get("VideoRangeType") or stream.get("VideoRange") or "").upper(),
            }
        elif kind == "Audio":
            audio.append(
                {
                    "c": _lower(stream.get("Codec")),
                    "ch": _as_int(stream.get("Channels")),
                    "l": _lower(stream.get("Language")),
                }
            )
    return {
        "c": _lower(source.get("Container")),
        "v": video,
        "a": audio,
    }


def library_for_path(path: str, locations: list[tuple[str, str]]) -> str:
    """Name the Jellyfin library an item's ``Path`` sits in.

    ``locations`` is ``[(library name, location path), ...]`` as Jellyfin
    reports them. Longest prefix wins, so a library nested inside another (say
    ``/Filmer/Kids`` under ``/Filmer``) still answers with itself. Used by the
    "Library" column on both Movie Match and the Libraries page.
    """
    p = (path or "").lower()
    best = ""
    best_len = -1
    for name, loc in locations:
        l = (loc or "").lower().rstrip("/\\")
        if l and p.startswith(l) and len(l) > best_len:
            best = name
            best_len = len(l)
    return best


async def _fetch_items(client: JellyfinClient, progress) -> list[dict]:
    libs = await client.get_libraries()
    locations = []
    for lib in libs:
        for loc in (lib.get("Locations") or []):
            locations.append((lib.get("Name") or "", loc))

    params = {
        "Recursive": "true",
        # Series rows are show folders, not media. Episodes come back as items
        # of their own, so the show containers only add non-probeable rows.
        "IncludeItemTypes": "Movie,Episode,MusicVideo,Video",
        "Fields": "Path,ProductionYear,ProviderIds,SeriesName,SeriesId,DateCreated,MediaSources",
        "Limit": "500",
        "StartIndex": "0",
        "SortBy": "SortName",
    }
    rows: list[dict] = []
    fetched = 0
    total = 0
    while True:
        data = await client.get_items(params)
        total = int(data.get("TotalRecordCount", 0) or 0)
        batch = data.get("Items") or []
        fetched += len(batch)
        for it in batch:
            if it.get("Type") == "Series":
                continue
            path = it.get("Path")
            if not path:
                continue
            provider = it.get("ProviderIds") or {}
            title = _item_title(it)
            row = {
                "id": it.get("Id", ""),
                "type": it.get("Type", ""),
                "path": path,
                "file": Path(path).name,
                "name": it.get("Name") or "",
                "series": it.get("SeriesName") or "",
                "series_id": it.get("SeriesId") or "",
                "display": _item_display(it),
                "year": it.get("ProductionYear"),
                "library": library_for_path(path, locations),
                "added": (it.get("DateCreated") or "")[:10],
                "imdb": provider.get("Imdb", ""),
                "tmdb": provider.get("Tmdb", ""),
                "match": name_match_score(clean_release_tags(Path(path).name), title, it.get("ProductionYear")),
                "year_match": year_match_category(path, it.get("ProductionYear")),
            }
            # Only present when Jellyfin had media info: an absent key is how the
            # Formats tab says "unknown", and it keeps old caches readable.
            fmt = _compact_format(it)
            if fmt:
                row["fmt"] = fmt
            rows.append(row)
        progress(fetched, total)
        if not batch or fetched >= total:
            break
        params["StartIndex"] = str(fetched)
    return rows


_FAV_TYPES = "Movie,Episode,Series,Video,MusicVideo"


async def _fetch_favorites(client: JellyfinClient) -> tuple[dict, dict]:
    """Fetch every user's favorites (one request per user, run concurrently).

    Returns ``(favorites_by_user, fav_by_id)``:
      * ``favorites_by_user``: ``{user_id: [item summary, ...]}`` for the Users page.
      * ``fav_by_id``: ``{item_id: {username, ...}}`` for annotating rows.
    """
    users = await client.get_users()
    uid_name = {u.get("Id"): (u.get("Name") or "?") for u in users if u.get("Id")}
    sem = asyncio.Semaphore(8)

    async def one(uid: str) -> tuple[str, list[dict]] | None:
        base = {
            "Recursive": "true",
            "IncludeItemTypes": _FAV_TYPES,
            "Filters": "IsFavorite",
            "Fields": "ProductionYear,SeriesName",
            "SortBy": "SortName",
            "Limit": "500",
        }
        items: list[dict] = []
        start = 0
        try:
            while True:
                async with sem:
                    data = await client.get_user_items(uid, {**base, "StartIndex": str(start)})
                batch = data.get("Items") or []
                for it in batch:
                    iid = it.get("Id")
                    if not iid:
                        continue
                    items.append(
                        {
                            "id": iid,
                            "type": it.get("Type") or "",
                            "name": it.get("Name") or "",
                            "series": it.get("SeriesName") or "",
                            "year": it.get("ProductionYear"),
                            "display": _item_display(it),
                        }
                    )
                total = int(data.get("TotalRecordCount", 0) or 0)
                start += len(batch)
                if not batch or start >= total:
                    break
        except JellyfinError:
            return None
        return uid, items

    results = await asyncio.gather(*(one(uid) for uid in uid_name))

    favorites_by_user: dict[str, list[dict]] = {uid: [] for uid in uid_name}
    fav_by_id: dict[str, set[str]] = {}
    for r in results:
        if not r:
            continue
        uid, items = r
        favorites_by_user[uid] = items
        uname = uid_name.get(uid, "?")
        for it in items:
            fav_by_id.setdefault(it["id"], set()).add(uname)
    return favorites_by_user, fav_by_id


def _favorited_by(row: dict, fav_by_id: dict) -> list[str]:
    """Usernames favoring this row — its own favorites plus its series' (episodes)."""
    names = set(fav_by_id.get(row.get("id"), ()))
    series_id = row.get("series_id")
    if series_id:
        names.update(fav_by_id.get(series_id, ()))
    return sorted(names, key=str.lower)
