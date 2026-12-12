"""
discovery/pipeline.py — Claim discovery_runs → cluster → Ollama → GPU preview.

Also drains approved candidates (full render + queue) on this backend host.

Runs as a background thread from FastAPI, or:
  python -m discovery.pipeline --once
  python -m discovery.pipeline --poll-seconds 60
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

# Allow `python -m discovery.pipeline` from posting_clips/
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _review_base_url() -> str:
    return (
        os.environ.get("REVIEW_BASE_URL", "").strip().rstrip("/")
        or os.environ.get("PUBLIC_WEB_BASE_URL", "").strip().rstrip("/")
        or "http://127.0.0.1:5173"
    )


def _api_public_base() -> str:
    return (
        os.environ.get("PUBLIC_API_BASE_URL", "").strip().rstrip("/")
        or os.environ.get("CLIP_API_BASE_URL", "").strip().rstrip("/")
        or ""
    )


def _safe_stem(text: str, *, fallback: str = "clip") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (text or "").strip())[:40].strip("_")
    return cleaned or fallback


def _caption_for_entry(entry: dict[str, Any], video_title: str) -> tuple[str, str]:
    """Return (caption, hook_archetype). Selects archetype then generates within it."""
    from hook_archetypes import select_archetype
    from ollama_caption import rewrite_caption_with_ollama

    archetype = select_archetype()
    primary = (entry.get("text") or "").strip()
    extras = [
        str(c.get("text") or "").strip()
        for c in (entry.get("comments") or [])
        if isinstance(c, dict) and str(c.get("text") or "").strip()
    ]
    if primary and primary not in extras:
        extras = [primary, *extras]

    custom_prompt = None
    try:
        from templates.loader import active_caption_prompt

        custom_prompt = active_caption_prompt()
    except Exception:
        custom_prompt = None

    result = rewrite_caption_with_ollama(
        primary or video_title,
        video_title=video_title,
        entry_timestamp=str(entry.get("entry_timestamp") or ""),
        extra_comments=extras[1:] if len(extras) > 1 else extras,
        hook_archetype=None if custom_prompt else archetype,
        custom_prompt=custom_prompt,
    )
    caption = (result.get("caption") or primary or video_title or "New DJ clip").strip()
    return caption, archetype


def process_run(run: dict[str, Any]) -> dict[str, Any]:
    from discovery.comment_entries import (
        DISCOVERY_PREVIEW_COUNT,
        find_clustered_comment_entries,
    )
    from discovery.candidates import (
        discovery_preview_path,
        insert_candidate,
        public_candidate,
        update_candidate,
    )
    from discovery.discord import notify_review_ready
    from discovery.limiter import mark_run_failed, mark_run_success
    from discovery.paths import workspace_dir
    from discovery.render import render_preview
    from db import get_supabase

    run_id = run["id"]
    youtube_url = (run.get("youtube_url") or "").strip()
    if not youtube_url:
        mark_run_failed(get_supabase(), run_id)
        return {"ok": False, "error": "missing youtube_url", "candidates": []}

    print(f"[discovery] processing run {run_id}: {youtube_url}")

    clustered = find_clustered_comment_entries(
        youtube_url,
        top_n=DISCOVERY_PREVIEW_COUNT,
    )
    if not clustered.get("success"):
        mark_run_failed(get_supabase(), run_id)
        return {"ok": False, "error": clustered.get("error") or "comment scrape failed", "candidates": []}

    entries = list(clustered.get("entries") or [])
    video_title = (clustered.get("video_title") or "").strip()
    if not entries:
        mark_run_failed(get_supabase(), run_id)
        return {
            "ok": False,
            "error": clustered.get("message") or "No timestamped comments",
            "candidates": [],
        }

    segments_dir = workspace_dir() / "segments"
    segments_dir.mkdir(parents=True, exist_ok=True)

    sb = get_supabase()
    ready: list[dict[str, Any]] = []
    errors: list[str] = []
    skipped_duplicates = 0
    api_base = _api_public_base()

    for entry in entries:
        start = entry.get("entry_timestamp") or "00:00:00"
        end = entry.get("end_timestamp") or start

        # One moment = one candidate: skip windows already in Discover, rendering,
        # or in Library (e.g. made from Studio, or found by an earlier run).
        try:
            from discovery.candidates import find_matching_candidates

            if find_matching_candidates(
                sb,
                youtube_url=youtube_url,
                start_time=start,
                end_time=end,
            ):
                print(f"  [skip] moment {start} already exists for {youtube_url}")
                skipped_duplicates += 1
                continue
        except Exception as exc:
            print(f"  [WARN] duplicate moment check failed: {exc}")

        caption, hook_archetype = _caption_for_entry(entry, video_title)
        stem = f"{_safe_stem(video_title)}_{_safe_stem(start, fallback='t')}"
        segment_path = segments_dir / f"{stem}_{uuid.uuid4().hex[:8]}_segment.mp4"

        row = insert_candidate(
            sb,
            youtube_url=youtube_url,
            discovery_run_id=run_id,
            start_time=start,
            end_time=end,
            title=video_title or None,
            caption=caption,
            hook_archetype=hook_archetype,
            source_comments=entry.get("comments") or [
                {"text": entry.get("text"), "like_count": entry.get("like_count")}
            ],
            status="previewing",
        )
        candidate_id = row["id"]
        preview_path = discovery_preview_path(candidate_id)

        try:
            # Preview has no burned-in venue title — review UI shows the short hook in CSS.
            render_preview(
                youtube_url=youtube_url,
                start=start,
                end=end,
                title=None,
                out_path=preview_path,
                segment_path=segment_path,
            )
            preview_url = (
                f"{api_base}/api/review/{candidate_id}/preview?v=notitle"
                if api_base
                else f"/api/review/{candidate_id}/preview?v=notitle"
            )
            updated = update_candidate(
                sb,
                candidate_id,
                status="awaiting_review",
                preview_path=str(preview_path),
                preview_url=preview_url,
                segment_path=str(segment_path) if segment_path.is_file() else None,
            )
            ready.append(public_candidate(updated, api_base=api_base))
            print(f"  [ok] candidate {candidate_id} awaiting_review")
        except Exception as exc:
            from youtube_download_auth import friendly_youtube_download_error

            msg = friendly_youtube_download_error(str(exc), stage="preview")
            errors.append(msg)
            update_candidate(sb, candidate_id, status="failed", error_message=msg)
            print(f"  [fail] candidate {candidate_id}: {msg[:200]}")

    if ready:
        mark_run_success(sb, run_id)
        review_url = _review_base_url().rstrip("/")
        if not review_url.endswith("/review"):
            # SPA lives at / — Discord can open root; keep /review path if used
            review_url = f"{review_url}/"
        notify_review_ready(count=len(ready), review_url=review_url, youtube_url=youtube_url)
        return {"ok": True, "candidates": ready, "errors": errors}

    if skipped_duplicates and not errors:
        # Every moment was already known — nothing new, but the run itself worked.
        mark_run_success(sb, run_id)
        return {"ok": True, "candidates": [], "errors": [], "skipped_duplicates": skipped_duplicates}

    mark_run_failed(sb, run_id)
    return {"ok": False, "error": "; ".join(errors) or "all previews failed", "candidates": []}


def process_approvals() -> int:
    from discovery.candidates import list_candidates
    from discovery.review import full_render_and_queue
    from db import get_supabase

    sb = get_supabase()
    rows = list_candidates(sb, status="approved", limit=5)
    done = 0
    for row in rows:
        cid = row["id"]
        try:
            full_render_and_queue(sb, cid)
            print(f"  [approve] full render queued for {cid}")
            done += 1
        except Exception as exc:
            print(f"  [WARN] approve render failed for {cid}: {exc}")
    return done


def process_once(
    *,
    refresh_queue: bool = False,
    claim_pending: bool = False,
) -> dict[str, Any]:
    """
    One discovery cycle.

    By default this is maintenance-only (expire stale reviews, unstick renders,
    finish approved Library exports). Feed refresh + claiming new sets only run
    when explicitly requested — typically Discover → Find new moments.
    """
    from discovery.candidates import expire_stale_awaiting_review
    from discovery.limiter import claim_next_pending_run
    from discovery.queue import update_queue
    from db import get_supabase, is_configured

    if not is_configured():
        raise RuntimeError("Supabase is not configured (SUPABASE_URL / key in .env).")

    sb = get_supabase()
    try:
        expire_stale_awaiting_review(sb)
    except Exception as exc:
        print(f"  [WARN] freshness cleanup failed: {exc}")

    try:
        from discovery.candidates import recover_stuck_renders

        stuck = recover_stuck_renders(sb)
        recovered = int(stuck.get("recovered") or 0)
        if recovered:
            print(f"  [cycle] recovered_stuck_renders={recovered}")
    except Exception as exc:
        print(f"  [WARN] stuck render recovery failed: {exc}")

    if refresh_queue:
        try:
            qstats = update_queue(sb)
            inserted = int(qstats.get("inserted") or 0)
            if inserted:
                print(f"  [discovery] enqueued {inserted} new set(s)")
        except Exception as exc:
            print(f"  [WARN] discovery queue refresh failed: {exc}")

    try:
        n = process_approvals()
        if n:
            print(f"  [cycle] approvals={n}")
    except Exception as exc:
        print(f"  [WARN] approval cycle failed: {exc}")

    if not claim_pending:
        return {
            "ok": True,
            "skipped": True,
            "candidates": [],
            "maintenance_only": True,
        }

    run = claim_next_pending_run(sb)
    if not run:
        print("No pending discovery runs (or daily cap reached).")
        return {"ok": True, "skipped": True, "candidates": []}
    return process_run(run)


# --- Background thread (FastAPI lifespan) ---

_discovery_thread: threading.Thread | None = None
_discovery_stop = threading.Event()


def is_discovery_worker_running() -> bool:
    return _discovery_thread is not None and _discovery_thread.is_alive()


def start_discovery_worker(*, poll_seconds: int | None = None) -> threading.Thread:
    global _discovery_thread
    if _discovery_thread is not None and _discovery_thread.is_alive():
        return _discovery_thread

    seconds = poll_seconds if poll_seconds is not None else _env_int("DISCOVERY_POLL_SECONDS", 120)
    _discovery_stop.clear()

    def _loop() -> None:
        print(
            f"[Discovery] Maintenance worker every {seconds}s "
            "(approvals / cleanup only — no auto Find-new-moments)"
        )
        while not _discovery_stop.is_set():
            try:
                # Do not pull Braindance or claim pending sets here — that only
                # runs when the operator clicks Find new moments.
                process_once(refresh_queue=False, claim_pending=False)
            except Exception as exc:
                print(f"[Discovery] cycle error: {exc}")
            _discovery_stop.wait(timeout=max(5, int(seconds)))

    _discovery_thread = threading.Thread(
        target=_loop,
        daemon=True,
        name="DiscoveryPipelineThread",
    )
    _discovery_thread.start()
    return _discovery_thread


def stop_discovery_worker(timeout: float = 5.0) -> None:
    global _discovery_thread
    _discovery_stop.set()
    if _discovery_thread is not None:
        _discovery_thread.join(timeout=timeout)
        _discovery_thread = None


def main() -> None:
    parser = argparse.ArgumentParser(description="Discovery GPU/Ollama pipeline (backend)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=_env_int("DISCOVERY_POLL_SECONDS", 120),
    )
    args = parser.parse_args()

    if args.once:
        # CLI one-shot: same as Find new moments (refresh + claim).
        result = process_once(refresh_queue=True, claim_pending=True)
        if not result.get("ok") and not result.get("skipped"):
            print(f"Failed: {result.get('error')}", file=sys.stderr)
            sys.exit(1)
        return

    start_discovery_worker(poll_seconds=args.poll_seconds)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop_discovery_worker()


if __name__ == "__main__":
    main()
