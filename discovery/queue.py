"""
discovery/queue.py — Pull DJ-set URLs from Braindance and enqueue into discovery_runs.

Only recent uploads are enqueued (DISCOVERY_SET_MAX_AGE_DAYS). Stale pending runs
and untouched review candidates are auto-expired each cron tick.

Only inserts URLs that are not already present in discovery_runs (any status).
Does not apply the daily run cap — that only gates create_run when work starts.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_DJ_SET_FEED_URL = "https://braindance.hoochymoochy.xyz/dj-sets"

# Only enqueue YouTube sets published within this many days (fresh uploads).
DEFAULT_SET_MAX_AGE_DAYS = 7


def get_dj_set_feed_url() -> str:
    return os.environ.get("DJ_SET_FEED_URL", DEFAULT_DJ_SET_FEED_URL).strip() or DEFAULT_DJ_SET_FEED_URL


def get_set_max_age_days() -> float:
    raw = os.environ.get("DISCOVERY_SET_MAX_AGE_DAYS")
    if raw is None or str(raw).strip() == "":
        return float(DEFAULT_SET_MAX_AGE_DAYS)
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float(DEFAULT_SET_MAX_AGE_DAYS)


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def set_upload_time(item: dict[str, Any]) -> datetime | None:
    """Prefer YouTube published_at; fall back to Braindance fetched_at."""
    return _parse_iso_dt(item.get("published_at")) or _parse_iso_dt(item.get("fetched_at"))


def filter_recent_sets(
    sets: list[dict[str, Any]],
    *,
    max_age_days: float | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    Keep sets uploaded within max_age_days. Drops items with no usable date.

    Returns (kept_newest_first, dropped_count).
    """
    days = get_set_max_age_days() if max_age_days is None else max(0.0, float(max_age_days))
    if days <= 0:
        # 0 = disable age filter (legacy full-feed behavior)
        return list(sets), 0

    anchor = now or datetime.now(timezone.utc)
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    else:
        anchor = anchor.astimezone(timezone.utc)
    cutoff = anchor - timedelta(days=days)

    kept: list[tuple[datetime, dict[str, Any]]] = []
    dropped = 0
    for item in sets:
        uploaded = set_upload_time(item)
        if uploaded is None or uploaded < cutoff:
            dropped += 1
            continue
        kept.append((uploaded, item))

    kept.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in kept], dropped


def fetch_dj_sets(feed_url: str | None = None, *, timeout: float = 30.0) -> list[dict[str, Any]]:
    """GET the DJ-set feed and return a list of set objects."""
    url = feed_url or get_dj_set_feed_url()
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise RuntimeError(f"DJ-set feed returned HTTP {e.code}: {body[:500]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"DJ-set feed request failed: {e.reason}") from e

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"DJ-set feed returned invalid JSON: {e}") from e

    if isinstance(data, dict):
        # Allow common wrappers: {"sets": [...]} / {"data": [...]} / {"items": [...]}
        for key in ("sets", "data", "items", "results"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            raise RuntimeError("DJ-set feed JSON must be a list (or a wrapped list).")

    if not isinstance(data, list):
        raise RuntimeError("DJ-set feed JSON must be a list of set objects.")

    return [item for item in data if isinstance(item, dict)]


def extract_urls(sets: list[dict[str, Any]]) -> list[str]:
    """Collect unique non-empty youtube URLs from set objects (order preserved)."""
    seen: set[str] = set()
    urls: list[str] = []
    for item in sets:
        url = (item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def _existing_urls(supabase, urls: list[str]) -> set[str]:
    """Return the subset of urls that already exist in discovery_runs."""
    if not urls:
        return set()

    existing: set[str] = set()
    # PostgREST .in_ payloads stay manageable in chunks
    chunk_size = 100
    for i in range(0, len(urls), chunk_size):
        chunk = urls[i : i + chunk_size]
        result = (
            supabase.table("discovery_runs")
            .select("youtube_url")
            .in_("youtube_url", chunk)
            .execute()
        )
        for row in result.data or []:
            u = (row.get("youtube_url") or "").strip()
            if u:
                existing.add(u)
    return existing


def enqueue_urls(supabase, urls: list[str]) -> dict[str, Any]:
    """
    Insert pending discovery_runs rows for URLs not already in the table.

    Returns counts: fetched, inserted, skipped, inserted_urls.
    """
    existing = _existing_urls(supabase, urls)
    to_insert = [u for u in urls if u not in existing]
    inserted_rows: list[dict[str, Any]] = []

    for url in to_insert:
        result = (
            supabase.table("discovery_runs")
            .insert({"youtube_url": url, "status": "pending"})
            .execute()
        )
        if result.data:
            inserted_rows.append(result.data[0])

    return {
        "fetched": len(urls),
        "inserted": len(inserted_rows),
        "skipped": len(urls) - len(to_insert),
        "inserted_urls": [r["youtube_url"] for r in inserted_rows],
    }


def cancel_stale_pending_runs(
    supabase,
    *,
    recent_urls: set[str] | None = None,
    max_age_days: float | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Fail pending discovery_runs older than DISCOVERY_SET_MAX_AGE_DAYS.

    Age-only (not feed membership) so YouTube-search enqueues are not wiped
    by a Braindance refresh. ``recent_urls`` is accepted for call-site compat
    but ignored.
    """
    _ = recent_urls  # legacy kwarg; intentionally unused
    days = get_set_max_age_days() if max_age_days is None else max(0.0, float(max_age_days))
    if days <= 0:
        return {"checked": 0, "cancelled": 0}

    anchor = now or datetime.now(timezone.utc)
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    else:
        anchor = anchor.astimezone(timezone.utc)
    cutoff = anchor - timedelta(days=days)

    result = (
        supabase.table("discovery_runs")
        .select("id, youtube_url, created_at, status")
        .eq("status", "pending")
        .execute()
    )
    rows = list(result.data or [])
    cancelled = 0
    stamp = anchor.isoformat()

    for row in rows:
        created = _parse_iso_dt(row.get("created_at"))
        if created is not None and created >= cutoff:
            continue
        (
            supabase.table("discovery_runs")
            .update({"status": "failed", "updated_at": stamp})
            .eq("id", row["id"])
            .eq("status", "pending")
            .execute()
        )
        cancelled += 1

    return {"checked": len(rows), "cancelled": cancelled}


def update_queue(supabase, feed_url: str | None = None) -> dict[str, Any]:
    """Fetch DJ-set feed, keep recent uploads only, enqueue new URLs, cancel stale pending."""
    sets = fetch_dj_sets(feed_url)
    recent, dropped = filter_recent_sets(sets)
    urls = extract_urls(recent)
    stats = enqueue_urls(supabase, urls)
    cancel_stats = cancel_stale_pending_runs(supabase)
    stats["feed_url"] = feed_url or get_dj_set_feed_url()
    stats["feed_total"] = len(sets)
    stats["recent"] = len(recent)
    stats["dropped_old"] = dropped
    stats["max_age_days"] = get_set_max_age_days()
    stats["cancelled_pending"] = cancel_stats["cancelled"]
    return stats


def _process_pending_bulk(max_runs: int) -> list[dict[str, Any]]:
    """Claim and process pending discovery_runs, ignoring the daily active cap."""
    from db import get_supabase
    from discovery.limiter import claim_next_pending_run
    from discovery.pipeline import process_run

    supabase = get_supabase()
    processed: list[dict[str, Any]] = []
    runs = max(0, min(int(max_runs), 15))
    for _ in range(runs):
        run = claim_next_pending_run(supabase, ignore_daily_cap=True)
        if run is None:
            break
        try:
            processed.append(process_run(run))
        except Exception as exc:
            processed.append(
                {
                    "ok": False,
                    "error": str(exc),
                    "run_id": run.get("id"),
                    "candidates": [],
                }
            )
    return processed


def search_enqueue_and_process(
    supabase,
    *,
    query: str,
    max_results: int = 15,
    max_age_days: float = 7,
    process: bool = True,
    max_runs: int = 8,
    process_async: bool = True,
) -> dict[str, Any]:
    """
    YouTube search → age filter → enqueue new discovery_runs → optional process.

    Operator bulk path: bypasses the daily claim cap so a search can generate
    moments across many sets for Discover review. Processing runs in a
    background thread by default so the HTTP request returns after enqueue.
    """
    from discovery.youtube_search import search_youtube_sets

    search = search_youtube_sets(
        query,
        max_results=max_results,
        max_age_days=max_age_days,
    )
    urls = [
        (item.get("url") or "").strip()
        for item in search.get("sets") or []
        if (item.get("url") or "").strip()
    ]
    queue_stats = enqueue_urls(supabase, urls)
    queue_stats["query"] = search.get("query")
    queue_stats["matched"] = search.get("matched")
    queue_stats["dropped_old"] = search.get("dropped_old")
    queue_stats["dropped_bad"] = search.get("dropped_bad")
    queue_stats["max_age_days"] = search.get("max_age_days")
    queue_stats["titles"] = [
        {
            "url": s.get("url"),
            "title": s.get("title"),
            "published_at": s.get("published_at"),
        }
        for s in (search.get("sets") or [])[:40]
    ]

    result: dict[str, Any] = {
        "success": True,
        "search": search,
        "queue": queue_stats,
        "processed": [],
        "processing_started": False,
        "processing_async": False,
        "max_runs": max(0, min(int(max_runs), 15)),
    }
    if not process or result["max_runs"] <= 0:
        return result

    if process_async:
        import threading

        runs = result["max_runs"]

        def _worker() -> None:
            print(f"[discovery] bulk search processing up to {runs} run(s)…")
            try:
                outcomes = _process_pending_bulk(runs)
                ok = sum(1 for o in outcomes if o.get("ok"))
                print(f"[discovery] bulk search done: {ok}/{len(outcomes)} ok")
            except Exception as exc:
                print(f"[discovery] bulk search process error: {exc}")

        threading.Thread(
            target=_worker,
            daemon=True,
            name="DiscoverSearchProcess",
        ).start()
        result["processing_started"] = True
        result["processing_async"] = True
        return result

    result["processed"] = _process_pending_bulk(result["max_runs"])
    result["processing_started"] = True
    return result


def run_cron_cycle(
    supabase,
    *,
    feed_url: str | None = None,
    process: bool = True,
    max_runs: int = 1,
) -> dict[str, Any]:
    """
    One cron tick: expire stale reviews, refresh recent Braindance sets, process work.

    process=True runs the discovery pipeline (Ollama + GPU preview / approvals)
    up to max_runs claimed discovery_runs (plus any approved full-renders each cycle).
    """
    from discovery.candidates import expire_stale_awaiting_review

    expired = expire_stale_awaiting_review(supabase)
    queue_stats = update_queue(supabase, feed_url=feed_url)
    result: dict[str, Any] = {
        "success": True,
        "expired_reviews": expired,
        "queue": queue_stats,
        "processed": [],
    }
    if not process:
        return result

    from discovery.pipeline import process_once

    runs = max(0, int(max_runs))
    for _ in range(runs):
        outcome = process_once()
        result["processed"].append(outcome)
        # Stop early when nothing left to claim (still drains approvals once)
        if outcome.get("skipped"):
            break
        if not outcome.get("ok") and not outcome.get("candidates"):
            # Hard failure on a run — keep going only if more slots remain
            continue
    return result


def main() -> None:
    """CLI for cron: enqueue new URLs, then run the discovery worker once."""
    import argparse
    import sys
    from pathlib import Path

    # Allow `python queue.py` from discovery/ or repo root
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from dotenv import load_dotenv

    load_dotenv(root / ".env")

    parser = argparse.ArgumentParser(
        description="Cron entry: Braindance → discovery_runs → preview/render worker"
    )
    parser.add_argument(
        "--enqueue-only",
        action="store_true",
        help="Only refresh discovery_runs (skip GPU/Ollama processing)",
    )
    parser.add_argument(
        "--max-runs",
        type=int,
        default=int(os.environ.get("DISCOVERY_CRON_MAX_RUNS", "1") or "1"),
        help="Max discovery_runs to process after enqueue (default: 1)",
    )
    args = parser.parse_args()

    from db import get_supabase, is_configured

    if not is_configured():
        print("Supabase is not configured (set SUPABASE_URL and a key in .env).", file=sys.stderr)
        sys.exit(1)

    feed = get_dj_set_feed_url()
    print(f"Fetching {feed} ...")
    try:
        result = run_cron_cycle(
            get_supabase(),
            process=not args.enqueue_only,
            max_runs=args.max_runs,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    from discovery.candidates import get_review_max_age_days

    expired = result.get("expired_reviews") or {}
    if expired.get("expired"):
        print(f"expired_reviews={expired['expired']} (age>{get_review_max_age_days()}d)")

    stats = result["queue"]
    print(
        f"feed_total={stats.get('feed_total', stats['fetched'])}  "
        f"recent={stats.get('recent', stats['fetched'])}  "
        f"dropped_old={stats.get('dropped_old', 0)}  "
        f"max_age_days={stats.get('max_age_days', get_set_max_age_days())}"
    )
    print(
        f"inserted={stats['inserted']}  skipped={stats['skipped']}  "
        f"cancelled_pending={stats.get('cancelled_pending', 0)}"
    )
    for url in stats.get("inserted_urls") or []:
        print(f"  + {url}")

    if args.enqueue_only:
        return

    for i, outcome in enumerate(result.get("processed") or [], start=1):
        if outcome.get("skipped"):
            print(f"process[{i}]: skipped (no pending runs / daily cap)")
        elif outcome.get("ok"):
            n = len(outcome.get("candidates") or [])
            print(f"process[{i}]: ok candidates={n}")
        else:
            print(f"process[{i}]: failed — {outcome.get('error')}")
            sys.exit(1)


if __name__ == "__main__":
    main()
