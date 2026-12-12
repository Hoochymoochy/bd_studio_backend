"""
Record of posts scheduled through YouTube's native scheduling.

The upload happens immediately (private + ``publishAt``) and YouTube itself
releases the video at the chosen time, so nothing here has to be running when
it goes live. This store only remembers what was scheduled so the Library can
list it. Entries are kept per creator as JSON, like ``creator_credentials``.

Status is derived: ``scheduled`` until the publish time, then ``published``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")

# Don't accept schedules that are already (almost) in the past.
MIN_LEAD_SECONDS = 60
# Published entries drop off the list after this many days.
KEEP_PUBLISHED_DAYS = 14

_lock = threading.RLock()


def get_schedule_dir() -> Path:
    raw = os.environ.get("POST_SCHEDULE_DIR", "post_schedule").strip()
    p = Path(raw).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_when(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp (naive values are treated as UTC)."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("scheduled_at is required")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError("scheduled_at must be an ISO-8601 timestamp") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_future(value: Any) -> datetime:
    when = parse_when(value)
    if when < _now() + timedelta(seconds=MIN_LEAD_SECONDS):
        raise ValueError("Pick a time at least a minute from now.")
    return when


def _path(owner_id: str) -> Path:
    oid = (owner_id or "").strip()
    if not _SAFE.fullmatch(oid):
        raise ValueError("Invalid owner id")
    return get_schedule_dir() / f"{oid}.json"


def _load(owner_id: str) -> list[dict[str, Any]]:
    path = _path(owner_id)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    return [x for x in (items or []) if isinstance(x, dict)]


def _save(owner_id: str, items: list[dict[str, Any]]) -> None:
    path = _path(owner_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"items": items}, indent=2), encoding="utf-8")
    tmp.replace(path)


def _status(item: dict[str, Any], now: datetime) -> str:
    try:
        return "published" if parse_when(item.get("scheduled_at")) <= now else "scheduled"
    except ValueError:
        return "scheduled"


def _view(item: dict[str, Any], now: datetime) -> dict[str, Any]:
    out = dict(item)
    out["status"] = _status(item, now)
    out["studio_url"] = (
        f"https://studio.youtube.com/video/{item['video_id']}/edit"
        if item.get("video_id")
        else None
    )
    return out


def add_entry(
    owner_id: str,
    *,
    platform: str,
    clip_id: str,
    scheduled_at: datetime,
    video_id: str,
    url: str,
    title: str,
    label: str = "",
) -> dict[str, Any]:
    entry = {
        "id": uuid.uuid4().hex,
        "platform": platform,
        "clip_id": clip_id,
        "video_id": video_id,
        "url": url,
        "title": title,
        "label": (label or "").strip()[:120],
        "scheduled_at": scheduled_at.astimezone(timezone.utc).isoformat(),
        "created_at": _now().isoformat(),
    }
    with _lock:
        items = _prune(_load(owner_id))
        items.append(entry)
        _save(owner_id, items)
    return _view(entry, _now())


def list_entries(owner_id: str) -> list[dict[str, Any]]:
    now = _now()
    with _lock:
        items = _load(owner_id)
    items.sort(key=lambda x: str(x.get("scheduled_at") or ""))
    return [_view(x, now) for x in items]


def remove_entry(owner_id: str, entry_id: str) -> dict[str, Any]:
    """Drop an entry from the list. This does not touch the video on YouTube."""
    with _lock:
        items = _load(owner_id)
        for i, item in enumerate(items):
            if item.get("id") == entry_id:
                items.pop(i)
                _save(owner_id, items)
                return _view(item, _now())
    raise KeyError(entry_id)


def _prune(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cutoff = _now() - timedelta(days=KEEP_PUBLISHED_DAYS)
    kept: list[dict[str, Any]] = []
    for item in items:
        try:
            if parse_when(item.get("scheduled_at")) < cutoff:
                continue
        except ValueError:
            continue
        kept.append(item)
    return kept
