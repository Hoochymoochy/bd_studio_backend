"""YouTube search for Discover bulk enqueue (yt-dlp, no Data API required)."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

from discovery.youtube_meta import normalize_youtube_url


def _ytdlp_bin() -> list[str]:
    try:
        from render.main import _ytdlp_bin as render_bin

        return list(render_bin())
    except Exception:
        import shutil
        import sys
        from pathlib import Path

        venv_bin = Path(sys.executable).resolve().parent / "yt-dlp"
        if venv_bin.is_file() and os.access(venv_bin, os.X_OK):
            return [str(venv_bin)]
        which = shutil.which("yt-dlp")
        if which:
            return [which]
        return [sys.executable, "-m", "yt_dlp"]


def _parse_upload_date(raw: str | None) -> datetime | None:
    """yt-dlp upload_date is YYYYMMDD."""
    text = (raw or "").strip()
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return datetime(
            int(text[0:4]),
            int(text[4:6]),
            int(text[6:8]),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def search_youtube_sets(
    query: str,
    *,
    max_results: int = 15,
    max_age_days: float = 7,
) -> dict[str, Any]:
    """
    Search YouTube and return set-shaped dicts for discovery queue helpers.

    Uses yt-dlp ``ytsearchdateN:`` (newest first). Drops results older than
    ``max_age_days`` (0 = keep all dated results).
    """
    cleaned = (query or "").strip()
    if not cleaned:
        raise ValueError("query is required")

    limit = max(1, min(int(max_results), 40))
    days = max(0.0, float(max_age_days))
    search_url = f"ytsearchdate{limit}:{cleaned}"

    # No --flat-playlist so upload_date is populated for the age filter.
    cmd = [
        *_ytdlp_bin(),
        "--skip-download",
        "--no-warnings",
        "--ignore-no-formats-error",
        "--print",
        "%(id)s\t%(title)s\t%(upload_date)s\t%(webpage_url)s\t%(duration)s",
        search_url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("YouTube search timed out.") from exc

    if proc.returncode != 0 and not (proc.stdout or "").strip():
        err = (proc.stderr or proc.stdout or "yt-dlp search failed").strip()
        raise RuntimeError(err[-800:])

    cutoff = None
    if days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    sets: list[dict[str, Any]] = []
    dropped_old = 0
    dropped_bad = 0
    seen: set[str] = set()

    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            dropped_bad += 1
            continue
        vid, title, upload_date, webpage = parts[0], parts[1], parts[2], parts[3]
        duration_raw = parts[4] if len(parts) > 4 else ""
        url = normalize_youtube_url(webpage) or (
            f"https://www.youtube.com/watch?v={vid}" if vid else ""
        )
        url = (url or "").strip()
        if not url or url in seen:
            dropped_bad += 1
            continue

        published = _parse_upload_date(upload_date)
        # Flat search often omits upload_date; ytsearchdate is newest-first so
        # keep undated hits and only drop when we know they are too old.
        if cutoff is not None and published is not None and published < cutoff:
            dropped_old += 1
            continue

        duration_sec = None
        try:
            if duration_raw and duration_raw not in ("NA", "None"):
                duration_sec = float(duration_raw)
        except ValueError:
            duration_sec = None

        seen.add(url)
        sets.append(
            {
                "url": url,
                "title": (title or "").strip() or None,
                "published_at": published.isoformat() if published else None,
                "video_id": (vid or "").strip() or None,
                "duration_sec": duration_sec,
            }
        )

    return {
        "query": cleaned,
        "max_results": limit,
        "max_age_days": days,
        "sets": sets,
        "matched": len(sets),
        "dropped_old": dropped_old,
        "dropped_bad": dropped_bad,
    }
