"""YouTube download cookies for Discover / yt-dlp (bot / sign-in wall)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Short public video used only to probe whether cookies unlock formats.
_PROBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

_AUTH_HINTS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "not a bot",
    "use --cookies",
    "cookies-from-browser",
    "only images are available",
    "requested format is not available",
    "the page needs to be reloaded",
    "http error 401",
    "http error 403",
    "po token",
    "potoken",
    "gvs po",
    "content playback nonce",
    "no video formats",
)


def cookies_path() -> Path:
    raw = (os.environ.get("YT_COOKIES_FILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent / "youtube_cookies.txt"


def is_youtube_auth_error(message: str | None) -> bool:
    text = (message or "").lower()
    if not text:
        return False
    return any(hint in text for hint in _AUTH_HINTS)


def friendly_youtube_download_error(
    message: str | None,
    *,
    stage: str = "download",
) -> str:
    """Rewrite cryptic yt-dlp / PO-token errors into actionable UI copy.

    ``stage``:
      - ``preview`` — Discover building a review preview for a hot moment
      - ``export`` — full render after approve / studio export
      - ``download`` — generic
    """
    raw = (message or "").strip()
    if not raw:
        return raw

    # Already rewritten (idempotent for public_candidate + DB writes).
    if raw.startswith("Discover couldn't download") or raw.startswith(
        "Couldn't download the YouTube segment"
    ):
        return raw[:2000]

    lower = raw.lower()
    looks_download = is_youtube_auth_error(raw) or any(
        hint in lower
        for hint in (
            "[download]",
            "yt-dlp",
            "download failed",
            "segment download",
            "ffmpeg",
            "http error",
            "unable to download",
            "error 403",
            "error 401",
        )
    )
    if not looks_download:
        return raw[:2000]

    cookies_fix = "Refresh YouTube download cookies on Discover, then retry."
    if any(
        hint in lower
        for hint in ("po token", "potoken", "gvs po", "content playback nonce")
    ):
        reason = (
            "YouTube rejected the video download (expired/missing download auth). "
            + cookies_fix
        )
    elif is_youtube_auth_error(raw):
        reason = (
            "YouTube blocked the video download (sign-in / bot check). "
            + cookies_fix
        )
    else:
        # Keep a short slice of the raw tool error for debugging.
        clipped = re.sub(r"\s+", " ", raw)
        if len(clipped) > 280:
            clipped = clipped[:277].rstrip() + "…"
        reason = clipped

    if stage == "preview":
        prefix = (
            "Discover couldn't download a preview clip for this moment "
            "(this happens automatically while scanning the set — you didn't "
            "start a Library download)."
        )
    elif stage == "export":
        prefix = "Couldn't download the YouTube segment to finish this export."
    else:
        prefix = "YouTube download failed."

    return f"{prefix} {reason}".strip()[:2000]


def _file_meta(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {
            "exists": False,
            "path": str(path),
            "bytes": 0,
            "cookie_lines": 0,
            "updated_at": None,
        }
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    cookie_lines = sum(
        1
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    return {
        "exists": True,
        "path": str(path),
        "bytes": path.stat().st_size,
        "cookie_lines": cookie_lines,
        "updated_at": mtime,
    }


_NETSCAPE_HEADER = (
    "# Netscape HTTP Cookie File\n"
    "# https://curl.haxx.se/rfc/cookie_spec.html\n"
    "# This is a generated file! Do not edit.\n"
)


def validate_netscape_cookies(text: str) -> str:
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        raise ValueError("Cookie file is empty.")

    # Browsers/extensions sometimes paste without the header; yt-dlp requires it.
    lines = cleaned.split("\n")
    data_lines = [
        ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")
    ]
    if not data_lines:
        raise ValueError(
            "No cookie rows found. Export a Netscape cookies.txt (Get cookies.txt LOCALLY)."
        )

    youtubeish = 0
    normalized_rows: list[str] = []
    for ln in data_lines:
        # Some editors turn tabs into spaces when pasting — accept 7+ whitespace fields.
        if "\t" in ln:
            parts = ln.split("\t")
        else:
            parts = re.split(r"[ ]{2,}|\s+", ln.strip())
        if len(parts) < 7:
            raise ValueError(
                "Invalid Netscape cookie row (need 7 tab-separated fields). "
                "Paste a cookies.txt export, not raw DevTools JSON."
            )
        # Re-join strictly as Netscape (tabs). Cookie value may contain spaces.
        name = parts[5]
        value = "\t".join(parts[6:]) if "\t" in ln else " ".join(parts[6:])
        row = "\t".join(
            [
                parts[0].strip(),
                parts[1].strip().upper(),
                parts[2].strip() or "/",
                parts[3].strip().upper(),
                parts[4].strip(),
                name.strip(),
                value,
            ]
        )
        normalized_rows.append(row)
        domain = parts[0].strip().lower()
        if "youtube.com" in domain or "google.com" in domain:
            youtubeish += 1

    if youtubeish < 1:
        raise ValueError(
            "Cookies do not look like YouTube/Google. Re-export while logged into youtube.com."
        )

    body = "\n".join(normalized_rows) + "\n"
    return _NETSCAPE_HEADER + "\n" + body


def save_cookies(text: str) -> dict[str, Any]:
    cleaned = validate_netscape_cookies(text)
    path = cookies_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(cleaned, encoding="utf-8")
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return get_status(probe=False)


def get_status(*, probe: bool = False) -> dict[str, Any]:
    path = cookies_path()
    meta = _file_meta(path)
    out: dict[str, Any] = {
        "success": True,
        "cookies": meta,
        "ok": bool(meta.get("exists") and int(meta.get("cookie_lines") or 0) >= 3),
        "needs_signin": False,
        "message": None,
        "probe": None,
    }
    if not out["ok"]:
        out["needs_signin"] = True
        out["message"] = (
            "YouTube download cookies are missing or empty. "
            "Paste a fresh cookies.txt so Discover can download sets."
        )
    if probe:
        probe_result = probe_download_auth()
        out["probe"] = probe_result
        if not probe_result.get("ok"):
            out["ok"] = False
            out["needs_signin"] = bool(
                probe_result.get("needs_signin") or out["needs_signin"]
            )
            out["message"] = probe_result.get("error") or out["message"]
        elif out["ok"]:
            out["needs_signin"] = False
            out["message"] = "YouTube download auth looks good."
    return out


def _ytdlp_cmd() -> list[str]:
    """Match render/main.py: standalone binary first, then python -m yt_dlp."""
    try:
        from render.main import _ytdlp_bin

        return list(_ytdlp_bin())
    except Exception:
        home_bin = Path.home() / "bin" / "yt-dlp"
        if home_bin.is_file() and os.access(home_bin, os.X_OK):
            return [str(home_bin)]
        return [sys.executable, "-m", "yt_dlp"]


def probe_download_auth(*, url: str | None = None) -> dict[str, Any]:
    """
    Fast yt-dlp probe: can we resolve a real video format (not storyboard-only)?
    """
    target = (url or _PROBE_URL).strip() or _PROBE_URL
    path = cookies_path()
    bin_cmd = _ytdlp_cmd()
    cmd = [
        *bin_cmd,
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        "--js-runtimes",
        "deno",
        "--print",
        "%(id)s\t%(title)s",
        "-f",
        "b/bv*+ba/b",
        target,
    ]
    if path.is_file() and path.stat().st_size > 0:
        cmd[len(bin_cmd) : len(bin_cmd)] = ["--cookies", str(path)]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=90,
            cwd=str(Path(__file__).resolve().parent),
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "needs_signin": True,
            "error": "YouTube probe timed out. Cookies may be invalid — re-export and try again.",
        }
    except Exception as exc:
        return {"ok": False, "needs_signin": False, "error": str(exc)[:500]}

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = f"{stdout}\n{stderr}".strip()
    if proc.returncode == 0 and stdout:
        first = stdout.splitlines()[0].strip()
        vid = first.split("\t", 1)[0].strip()
        title = first.split("\t", 1)[1].strip() if "\t" in first else ""
        return {
            "ok": True,
            "needs_signin": False,
            "video_id": vid,
            "title": title[:120],
            "error": None,
        }

    needs = is_youtube_auth_error(combined)
    err = combined or f"yt-dlp exited {proc.returncode}"
    # Keep the most useful last lines for the UI.
    err_lines = [ln for ln in err.splitlines() if ln.strip()]
    short = "\n".join(err_lines[-6:])[:800]
    if needs:
        short = (
            "YouTube is asking to sign in / confirm you're not a bot. "
            "Upload a fresh cookies.txt from a logged-in browser.\n\n"
            + short
        )
    return {"ok": False, "needs_signin": needs, "error": short}


def looks_like_netscape_filename(name: str) -> bool:
    lower = (name or "").lower()
    return lower.endswith(".txt") or "cookie" in lower
