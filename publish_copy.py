#!/usr/bin/env python3
"""
Generate platform-specific publish copy (YouTube title/description, TikTok
caption, hashtags) for a finished clip.

The on-video *hook* is its own thing. Publishing copy should not just reuse it:
  - YouTube gets a separate searchable title + description + hashtags
  - TikTok gets a separate caption + hashtags
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from ollama_caption import (
    DEFAULT_OLLAMA_HOST,
    DEFAULT_OLLAMA_MODEL,
    _normalize_ollama_host,
)

YOUTUBE_TITLE_MAX = 100
YOUTUBE_HASHTAG_LIMIT = 5  # YouTube ignores all hashtags past 15; 3-5 is the sweet spot
TIKTOK_HASHTAG_LIMIT = 6
# Generate only what actually posts on every platform, so the preview never
# shows "not posted" tags for untouched copy.
GENERATED_HASHTAGS = min(YOUTUBE_HASHTAG_LIMIT, TIKTOK_HASHTAG_LIMIT)
HASHTAG_MAX_LEN = 30

BASE_HASHTAGS = ["djset", "dj", "clubbing", "electronicmusic"]

GENRE_HASHTAGS: list[tuple[str, str]] = [
    ("afro house", "afrohouse"),
    ("tech house", "techhouse"),
    ("deep house", "deephouse"),
    ("progressive house", "progressivehouse"),
    ("melodic techno", "melodictechno"),
    ("drum and bass", "drumandbass"),
    ("drum & bass", "drumandbass"),
    ("dnb", "dnb"),
    ("techno", "techno"),
    ("house", "housemusic"),
    ("trance", "trance"),
    ("dubstep", "dubstep"),
    ("edm", "edm"),
    ("ibiza", "ibiza"),
    ("boiler room", "boilerroom"),
    ("festival", "festival"),
]

_SYSTEM_PROMPT = """You write publishing copy for short vertical DJ-set clips.

You get the on-video HOOK (burned into the video), the SET TITLE, and fan
comments. The hook is already on screen, so DO NOT repeat it verbatim — write
fresh copy that complements it.

Return ONLY a JSON object with these keys:
- "youtube_title": string, max 70 chars. Searchable and curiosity-driven. Name the
  artist/venue/vibe when known. No hashtags, no emojis, no ALL CAPS shouting.
- "youtube_description": string, 1-2 short lines that add context (artist, set,
  moment). No hashtags, no links.
- "tiktok_caption": string, max 110 chars. Punchy, casual, different wording from
  the hook and the YouTube title. No hashtags.
- "hashtags": array of exactly 5 lowercase strings without the # symbol, most
  specific first (artist/venue/genre), then at most two broad discovery tags
  (e.g. djset, clubbing). No spaces, no duplicates.

No markdown, no commentary, only the JSON object."""


# ---------------------------------------------------------------------------
# Hashtag helpers (also used by the publish endpoints)
# ---------------------------------------------------------------------------


def _clean_tag(raw: str) -> str:
    tag = re.sub(r"[^0-9A-Za-z_]", "", (raw or "").lstrip("#")).lower()
    return tag if 2 <= len(tag) <= HASHTAG_MAX_LEN else ""


def normalize_hashtags(raw: Any) -> list[str]:
    """Accept a list or a free-form string ('#a #b, c') -> deduped tags w/o '#'."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[str] = re.split(r"[\s,]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        tag = _clean_tag(item)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def hashtags_line(tags: list[str], limit: int | None = None) -> str:
    picked = tags[:limit] if limit else tags
    return " ".join(f"#{t}" for t in picked)


def append_hashtags(
    text: str,
    tags: list[str],
    *,
    limit: int | None = None,
    block: bool = False,
) -> str:
    """Append '#tag' tokens not already present in ``text`` (block = own paragraph)."""
    base = (text or "").strip()
    present = {t.lower() for t in re.findall(r"#([0-9A-Za-z_]+)", base)}
    extra = [t for t in tags if t.lower() not in present]
    if limit is not None:
        room = max(0, limit - len(present))
        extra = extra[:room]
    if not extra:
        return base
    line = hashtags_line(extra)
    return f"{base}\n\n{line}".strip() if block else f"{base} {line}".strip()


# ---------------------------------------------------------------------------
# Deterministic fallback
# ---------------------------------------------------------------------------


def _clean_set_title(title: str) -> str:
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", title or "")
    text = re.sub(r"\b(official|full set|live set|video)\b", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" -–—|,.")


def _artists_from_title(title: str) -> list[str]:
    text = _clean_set_title(title)
    head = re.split(r"\s+(?:@|at|live|[-–—|])\s+|\s+live\b", text, maxsplit=1, flags=re.I)[0]
    parts = re.split(r"\s+(?:b2b|vs\.?|x|&)\s+|,", head, flags=re.I)
    return [p.strip() for p in parts if p and 2 <= len(p.strip()) <= 40][:3]


def _smart_title_case(text: str) -> str:
    if text and text == text.upper() and len(text) > 3:
        return text.title()
    return text


def _derive_hashtags(
    hook: str, set_title: str, comments: list[str]
) -> list[str]:
    tags: list[str] = []
    for artist in _artists_from_title(set_title):
        tag = _clean_tag(re.sub(r"\s+", "", artist))
        if tag:
            tags.append(tag)
    haystack = " ".join([set_title, hook, *comments]).lower()
    for needle, tag in GENRE_HASHTAGS:
        if needle in haystack and tag not in tags:
            tags.append(tag)
    for base in BASE_HASHTAGS:
        if base not in tags:
            tags.append(base)
    return normalize_hashtags(tags)[:GENERATED_HASHTAGS]


def _fallback_copy(hook: str, set_title: str, comments: list[str]) -> dict[str, Any]:
    clean_title = _smart_title_case(_clean_set_title(set_title))
    hook_text = re.sub(r"[#@]\S+", "", hook or "").strip()
    artists = _artists_from_title(set_title)
    lead = " & ".join(_smart_title_case(a) for a in artists[:2]) or clean_title

    if lead and hook_text:
        yt_title = f"{lead} — this drop is unreal"
    elif lead:
        yt_title = f"{lead} live set moment"
    else:
        yt_title = hook_text or "Braindance clip"

    youtube_description = (
        f"Moment from {clean_title}.\nFollow for more DJ set highlights."
        if clean_title
        else "Follow for more DJ set highlights."
    )

    tiktok_caption = f"{lead} hit different" if lead else (hook_text or "this drop hits different")
    return {
        "youtube_title": yt_title[:70].strip(),
        "youtube_description": youtube_description,
        "tiktok_caption": tiktok_caption[:110].strip(),
        "hashtags": _derive_hashtags(hook, set_title, comments),
    }


# ---------------------------------------------------------------------------
# Ollama generation
# ---------------------------------------------------------------------------


def _parse_json_object(text: str) -> dict[str, Any]:
    raw = re.sub(r"<think>[\s\S]*?</think>", "", text or "", flags=re.I).strip()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _str_field(data: dict[str, Any], key: str, max_len: int) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        return ""
    value = re.sub(r"#\S+", "", value)  # hashtags are managed separately
    value = re.sub(r"[ \t]+", " ", value).strip().strip('"').strip()
    return value[:max_len].strip()


def generate_publish_copy(
    *,
    hook: str = "",
    set_title: str = "",
    comments: list[str] | None = None,
    model: str | None = None,
    host: str | None = None,
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    """
    Return {success, youtube_title, youtube_description, tiktok_caption,
    hashtags, fallback, error?}. Always returns usable copy (template fallback).
    """
    hook = (hook or "").strip()
    set_title = (set_title or "").strip()
    comment_list = [str(c).strip() for c in (comments or []) if str(c).strip()][:5]

    if not hook and not set_title and not comment_list:
        return {"success": False, "error": "Nothing to write copy from.", **_fallback_copy("", "", [])}

    fallback = _fallback_copy(hook, set_title, comment_list)

    model_name = (model or DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL
    base = _normalize_ollama_host(host or DEFAULT_OLLAMA_HOST)

    lines = []
    if set_title:
        lines.append(f"SET TITLE: {set_title}")
    if hook:
        lines.append(f"ON-VIDEO HOOK (do not repeat): {hook}")
    if comment_list:
        lines.append("FAN COMMENTS:")
        lines.extend(f"- {c}" for c in comment_list)

    body = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(lines)},
        ],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0.8, "num_predict": 400},
    }
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    def _fail(msg: str) -> dict[str, Any]:
        return {"success": True, "fallback": True, "error": msg, "model": model_name, **fallback}

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.URLError as exc:
        return _fail(f"Ollama is not reachable at {base}. ({exc})")
    except TimeoutError:
        return _fail(f"Ollama timed out after {timeout_sec}s.")
    except Exception as exc:
        return _fail(f"Ollama request failed: {exc}")

    message = payload.get("message") or {}
    data = _parse_json_object(str(message.get("content") or payload.get("response") or ""))
    if not data:
        return _fail("Ollama returned unreadable copy.")

    youtube_title = _str_field(data, "youtube_title", 70) or fallback["youtube_title"]
    youtube_description = _str_field(data, "youtube_description", 600) or fallback["youtube_description"]
    tiktok_caption = _str_field(data, "tiktok_caption", 110) or fallback["tiktok_caption"]

    tags = normalize_hashtags(data.get("hashtags"))
    # Backfill with derived tags so we always land on a healthy set.
    for tag in fallback["hashtags"]:
        if len(tags) >= GENERATED_HASHTAGS:
            break
        if tag not in tags:
            tags.append(tag)

    return {
        "success": True,
        "fallback": False,
        "model": model_name,
        "youtube_title": youtube_title,
        "youtube_description": youtube_description,
        "tiktok_caption": tiktok_caption,
        "hashtags": tags[:GENERATED_HASHTAGS],
    }
