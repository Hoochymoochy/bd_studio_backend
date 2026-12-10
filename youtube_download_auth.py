"""YouTube download auth for Discover / yt-dlp (bot / sign-in wall).

Auth resolution order:
  1. PO tokens via bgutil-ytdlp-pot-provider (preferred when enabled)
  2. Persistent Chrome/Chromium profile via --cookies-from-browser
  3. Netscape cookies.txt (YT_COOKIES_FILE / youtube_cookies.txt)
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

# Short public video used only to probe whether auth unlocks formats.
_PROBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
_DEFAULT_POT_BASE_URL = "http://127.0.0.1:4416"
_DEFAULT_POT_CLIENTS = "mweb,default"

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

AuthMode = Literal["po_token", "browser", "cookies_file", "none"]
StrategyName = Literal["po_token", "cookies", "none"]

_RECONNECT_FIX = (
    "Reconnect YouTube download auth in Studio (PO token provider and/or browser "
    "login / cookies.txt fallback), then retry."
)

_LOGIN_CLI = "python youtube_browser_login.py"


def cookies_path() -> Path:
    raw = (os.environ.get("YT_COOKIES_FILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent / "youtube_cookies.txt"


def browser_name() -> str:
    raw = (os.environ.get("YT_BROWSER") or "chrome").strip().lower()
    return raw or "chrome"


def browser_profile_path() -> Path | None:
    raw = (os.environ.get("YT_BROWSER_PROFILE") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _profile_looks_populated(profile: Path) -> bool:
    """True when the user-data dir has cookie storage or a Default profile."""
    if not profile.is_dir():
        return False
    markers = (
        profile / "Default" / "Cookies",
        profile / "Default" / "Network" / "Cookies",
        profile / "Cookies",
        profile / "Local State",
    )
    return any(m.exists() for m in markers) or any(profile.iterdir())


def _cookies_file_line_count(path: Path | None = None) -> int:
    target = path or cookies_path()
    if not target.is_file() or target.stat().st_size <= 0:
        return 0
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(
        1
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def _cookies_file_has_session() -> bool:
    meta = _file_meta(cookies_path())
    return bool(meta.get("exists") and meta.get("has_session") and not meta.get("is_visitor_dump"))


def resolve_auth_mode() -> AuthMode:
    """Which cookie source is available (Studio uploads → cookies.txt preferred)."""
    # Prefer Netscape cookies.txt when it has a real login session so Studio
    # "Save cookies" is not ignored behind a stale YT_BROWSER_PROFILE.
    # Visitor-only dumps do not count.
    if _cookies_file_has_session():
        return "cookies_file"
    profile = browser_profile_path()
    if profile is not None and _profile_looks_populated(profile):
        return "browser"
    return "none"


def ytdlp_cookie_cli_args() -> list[str]:
    """CLI flags for the primary cookie source (cookies.txt preferred)."""
    mode = resolve_auth_mode()
    if mode == "cookies_file":
        return ["--cookies", str(cookies_path())]
    if mode == "browser":
        profile = browser_profile_path()
        assert profile is not None
        return ["--cookies-from-browser", f"{browser_name()}:{profile}"]
    return []


def ytdlp_cookie_opts() -> dict[str, Any]:
    """yt-dlp Python API opts for the primary cookie source."""
    mode = resolve_auth_mode()
    if mode == "cookies_file":
        return {"cookiefile": str(cookies_path())}
    if mode == "browser":
        profile = browser_profile_path()
        assert profile is not None
        # Tuple: (browser, profile, keyring, container) — profile path as 2nd elem.
        return {"cookiesfrombrowser": (browser_name(), str(profile), None, None)}
    return {}


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def po_token_enabled() -> bool:
    """PO tokens preferred when enabled (default on). Set YT_PO_TOKEN=0 to disable."""
    return _env_flag("YT_PO_TOKEN", default=True)


def po_token_base_url() -> str:
    raw = (os.environ.get("YT_POT_BASE_URL") or "").strip()
    return raw or _DEFAULT_POT_BASE_URL


def po_token_player_clients() -> list[str]:
    raw = (os.environ.get("YT_POT_PLAYER_CLIENTS") or "").strip() or _DEFAULT_POT_CLIENTS
    clients = [part.strip() for part in raw.split(",") if part.strip()]
    return clients or ["mweb", "default"]


def pot_plugin_installed() -> bool:
    try:
        importlib.metadata.version("bgutil-ytdlp-pot-provider")
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def pot_server_reachable(timeout: float = 1.5) -> bool:
    """Best-effort ping of the bgutil HTTP POT provider."""
    base = po_token_base_url().rstrip("/")
    if not base:
        return False
    try:
        req = urllib.request.Request(base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200) or 200) < 500
    except urllib.error.HTTPError as exc:
        # Live server that only speaks token routes still proves reachability.
        return int(exc.code) < 500
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    except Exception:
        return False


def pot_meta() -> dict[str, Any]:
    enabled = po_token_enabled()
    plugin = pot_plugin_installed()
    base = po_token_base_url()
    reachable = bool(enabled and plugin and pot_server_reachable())
    return {
        "enabled": enabled,
        "plugin_installed": plugin,
        "base_url": base,
        "reachable": reachable,
        "player_clients": po_token_player_clients(),
        "ready": bool(enabled and plugin),
    }


def ytdlp_po_cli_args() -> list[str]:
    """CLI flags that prefer mweb + bgutil HTTP PO token provider."""
    clients = ",".join(po_token_player_clients())
    args = [
        "--extractor-args",
        f"youtube:player_client={clients}",
    ]
    base = po_token_base_url()
    if base:
        args.extend(
            [
                "--extractor-args",
                f"youtubepot-bgutilhttp:base_url={base}",
            ]
        )
    return args


def ytdlp_po_opts() -> dict[str, Any]:
    """yt-dlp Python API opts for PO-token-first extraction."""
    extractor_args: dict[str, Any] = {
        "youtube": {"player_client": po_token_player_clients()},
    }
    base = po_token_base_url()
    if base:
        extractor_args["youtubepot-bgutilhttp"] = {"base_url": [base]}
    return {"extractor_args": extractor_args}


def merge_extractor_args(
    base: dict[str, Any] | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    """Shallow-merge yt-dlp extractor_args dicts (per-extractor key union)."""
    out: dict[str, Any] = {}
    for src in (base or {}, extra or {}):
        for key, value in src.items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                merged = dict(out[key])
                merged.update(value)
                out[key] = merged
            else:
                out[key] = value
    return out


def _cookie_cli_and_opts() -> tuple[list[str], dict[str, Any]]:
    """Primary cookie source args (cookies.txt preferred over browser profile)."""
    if _cookies_file_has_session():
        path = str(cookies_path())
        return ["--cookies", path], {"cookiefile": path}
    profile = browser_profile_path()
    if profile is not None and _profile_looks_populated(profile):
        return (
            ["--cookies-from-browser", f"{browser_name()}:{profile}"],
            {"cookiesfrombrowser": (browser_name(), str(profile), None, None)},
        )
    return [], {}


def iter_ytdlp_auth_strategies() -> list[tuple[StrategyName, list[str], dict[str, Any]]]:
    """Ordered download/probe strategies: PO(+cookies) first, then cookies-only."""
    strategies: list[tuple[StrategyName, list[str], dict[str, Any]]] = []
    cookie_args, cookie_opts = _cookie_cli_and_opts()
    pot = pot_meta()

    # PO alone often still hits the sign-in wall on datacenter IPs — attach
    # cookies when available so the preferred path is PO + session.
    if pot.get("enabled") and pot.get("plugin_installed"):
        strategies.append(
            (
                "po_token",
                [*ytdlp_po_cli_args(), *cookie_args],
                {**ytdlp_po_opts(), **cookie_opts},
            )
        )

    # Cookies / browser fallback without PO extractor args.
    if cookie_args or cookie_opts:
        strategies.append(("cookies", cookie_args, cookie_opts))

    if not strategies:
        strategies.append(("none", [], {}))
    return strategies


def resolve_preferred_auth_mode() -> AuthMode:
    pot = pot_meta()
    if pot.get("enabled") and pot.get("plugin_installed"):
        return "po_token"
    return resolve_auth_mode()


def reconnect_instructions() -> dict[str, Any]:
    profile = browser_profile_path()
    pot = pot_meta()
    return {
        "summary": (
            "Prefer the bgutil PO token provider on the clip host. If that fails, "
            "sign into YouTube with the dedicated browser profile or cookies.txt. "
            "Do not expose Chrome remote-debugging ports publicly."
        ),
        "steps": [
            "On the clip host, run the bgutil POT HTTP server "
            "(docker: brainicism/bgutil-ytdlp-pot-provider on 127.0.0.1:4416).",
            "Install the plugin in the backend venv: pip install -U bgutil-ytdlp-pot-provider",
            "Set YT_PO_TOKEN=1 and YT_POT_BASE_URL if the server is not on 127.0.0.1:4416.",
            "Fallback: SSH/VNC into the host and run: " + _LOGIN_CLI,
            "Complete Google / YouTube sign-in, then Test connection in Studio.",
        ],
        "cli": _LOGIN_CLI,
        "profile_path": str(profile) if profile else None,
        "browser": browser_name(),
        "po_token": {
            "enabled": pot.get("enabled"),
            "base_url": pot.get("base_url"),
            "plugin_installed": pot.get("plugin_installed"),
        },
        "note": (
            "Downloads try PO tokens first, then Studio cookies.txt, then the "
            "host browser profile. Saving cookies in Studio writes cookies.txt "
            "on the clip host and that file is tried even if a browser profile exists."
        ),
    }


def browser_meta() -> dict[str, Any]:
    profile = browser_profile_path()
    configured = profile is not None
    exists = bool(profile and profile.is_dir())
    populated = bool(profile and _profile_looks_populated(profile))
    return {
        "configured": configured,
        "profile_exists": exists,
        "profile_populated": populated,
        "profile_path": str(profile) if profile else None,
        "browser": browser_name(),
    }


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

    if any(
        hint in lower
        for hint in ("po token", "potoken", "gvs po", "content playback nonce")
    ):
        reason = (
            "YouTube rejected the video download (PO token / download auth issue). "
            + _RECONNECT_FIX
        )
    elif is_youtube_auth_error(raw):
        reason = (
            "YouTube blocked the video download (sign-in / bot check). "
            + _RECONNECT_FIX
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
            "has_session": False,
            "is_visitor_dump": False,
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
    session = classify_cookie_session(_cookie_names_from_text(text))
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    return {
        "exists": True,
        "path": str(path),
        "bytes": path.stat().st_size,
        "cookie_lines": cookie_lines,
        "updated_at": mtime,
        **session,
    }


_NETSCAPE_HEADER = (
    "# Netscape HTTP Cookie File\n"
    "# https://curl.haxx.se/rfc/cookie_spec.html\n"
    "# This is a generated file! Do not edit.\n"
)

# Strong proof of a signed-in YouTube / Google session.
# __Secure-* leftovers alone are not enough (common in visitor dumps).
_SESSION_COOKIE_NAMES = frozenset(
    {
        "LOGIN_INFO",
        "SID",
        "SAPISID",
        "HSID",
        "SSID",
        "APISID",
    }
)

# Common on logged-out / “visitor” exports that still look like YouTube cookies.
_VISITOR_COOKIE_NAMES = frozenset(
    {
        "VISITOR_INFO1_LIVE",
        "VISITOR_PRIVACY_METADATA",
        "YSC",
        "PREF",
        "SOCS",
        "GPS",
        "DEVICE_INFO",
        "YT_DEVICE_MEASUREMENT_ID",
        "__Secure-YNID",
        "__Secure-BUCKET",
        "__Secure-ROLLOUT_TOKEN",
        "__Secure-YT_DERP",
        "__Secure-YT_TVFAS",
    }
)

_VISITOR_DUMP_MESSAGE = (
    "You're using a visitor dump — this cookies.txt is not a logged-in YouTube "
    "session (missing LOGIN_INFO / SID / SAPISID). "
    "Export again while signed into youtube.com (Get cookies.txt LOCALLY), "
    "then Save & test."
)


def _cookie_names_from_text(text: str) -> set[str]:
    names: set[str] = set()
    for ln in (text or "").splitlines():
        raw = ln.strip()
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split("\t") if "\t" in raw else re.split(r"[ ]{2,}|\s+", raw)
        if len(parts) >= 6:
            names.add(parts[5].strip())
    return names


def classify_cookie_session(names: set[str]) -> dict[str, Any]:
    """Detect logged-in session vs visitor-only Netscape exports."""
    has_session = bool(names & _SESSION_COOKIE_NAMES)
    visitor_hits = sorted(names & _VISITOR_COOKIE_NAMES)
    is_visitor_dump = (not has_session) and (
        bool(visitor_hits) or bool(names)
    )
    return {
        "has_session": has_session,
        "is_visitor_dump": is_visitor_dump,
        "session_cookies_found": sorted(names & _SESSION_COOKIE_NAMES),
        "visitor_cookies_found": visitor_hits,
    }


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
    names: set[str] = set()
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
        names.add(name.strip())
        domain = parts[0].strip().lower()
        if "youtube.com" in domain or "google.com" in domain:
            youtubeish += 1

    if youtubeish < 1:
        raise ValueError(
            "Cookies do not look like YouTube/Google. Re-export while logged into youtube.com."
        )

    session = classify_cookie_session(names)
    if session["is_visitor_dump"]:
        raise ValueError(_VISITOR_DUMP_MESSAGE)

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
    cookie_mode = resolve_auth_mode()
    preferred = resolve_preferred_auth_mode()
    bmeta = browser_meta()
    pmeta = pot_meta()
    visitor_dump = bool(meta.get("is_visitor_dump"))
    cookies_ok = bool(
        meta.get("exists")
        and int(meta.get("cookie_lines") or 0) >= 3
        and meta.get("has_session")
        and not visitor_dump
    )
    browser_ok = cookie_mode == "browser"
    pot_ok = bool(pmeta.get("ready"))
    configured_ok = pot_ok or browser_ok or cookies_ok

    out: dict[str, Any] = {
        "success": True,
        "auth_mode": preferred,
        "cookie_auth_mode": cookie_mode,
        "browser": bmeta,
        "cookies": meta,
        "po_token": pmeta,
        "reconnect": reconnect_instructions(),
        "ok": configured_ok,
        "needs_signin": False,
        "message": None,
        "probe": None,
    }

    if visitor_dump:
        out["needs_signin"] = True
        out["ok"] = False
        out["message"] = _VISITOR_DUMP_MESSAGE
    elif not configured_ok:
        out["needs_signin"] = True
        if pmeta.get("enabled") and not pmeta.get("plugin_installed"):
            out["message"] = (
                "PO token plugin missing. On the clip host run: "
                "pip install -U bgutil-ytdlp-pot-provider"
            )
        elif bmeta.get("configured") and not bmeta.get("profile_populated"):
            out["message"] = (
                "YouTube browser profile is configured but empty. "
                f"On the clip host run: {_LOGIN_CLI}"
            )
        else:
            out["message"] = (
                "YouTube download auth is missing. "
                "Start the bgutil PO token provider, or reconnect via browser login / cookies.txt."
            )
    elif pot_ok and not pmeta.get("reachable"):
        out["message"] = (
            "PO token plugin is installed but the bgutil server looks unreachable at "
            f"{pmeta.get('base_url')}. Downloads will fall back to cookies if available."
        )

    if probe and not visitor_dump:
        probe_result = probe_download_auth()
        out["probe"] = probe_result
        if not probe_result.get("ok"):
            out["ok"] = False
            out["needs_signin"] = bool(
                probe_result.get("needs_signin") or out["needs_signin"]
            )
            out["message"] = probe_result.get("error") or out["message"]
        else:
            out["ok"] = True
            out["needs_signin"] = False
            used = probe_result.get("auth_mode") or preferred
            out["auth_mode"] = used
            if used == "po_token":
                out["message"] = "YouTube download auth looks good (PO tokens)."
            elif used == "browser":
                out["message"] = "YouTube download auth looks good (browser profile)."
            elif used == "cookies_file":
                out["message"] = "YouTube download auth looks good (cookies.txt)."
            else:
                out["message"] = "YouTube download auth looks good."
    return out


def _ytdlp_cmd() -> list[str]:
    """Match render/main.py: project venv yt-dlp, then python -m yt_dlp."""
    try:
        from render.main import _ytdlp_bin

        return list(_ytdlp_bin())
    except Exception:
        venv_bin = Path(sys.executable).resolve().parent / "yt-dlp"
        if venv_bin.is_file() and os.access(venv_bin, os.X_OK):
            return [str(venv_bin)]
        return [sys.executable, "-m", "yt_dlp"]


def _js_runtime_cli_args() -> list[str]:
    """Prefer deno, fall back to node; always enable remote EJS challenge scripts."""
    import shutil

    runtime = "deno" if shutil.which("deno") else ("node" if shutil.which("node") else None)
    if not runtime:
        return []
    return ["--js-runtimes", runtime, "--remote-components", "ejs:github"]


def _probe_once(
    *,
    target: str,
    auth_args: list[str],
    strategy: StrategyName,
) -> dict[str, Any]:
    bin_cmd = _ytdlp_cmd()
    cmd = [
        *bin_cmd,
        *auth_args,
        "--skip-download",
        "--no-playlist",
        "--no-warnings",
        *_js_runtime_cli_args(),
        "--print",
        "%(id)s\t%(title)s",
        "-f",
        "b/bv*+ba/b",
        target,
    ]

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
            "error": (
                "YouTube probe timed out. Session may be expired — "
                "reconnect download auth in Studio and try again."
            ),
            "auth_mode": strategy if strategy != "cookies" else resolve_auth_mode(),
            "strategy": strategy,
        }
    except Exception as exc:
        return {
            "ok": False,
            "needs_signin": False,
            "error": str(exc)[:500],
            "auth_mode": strategy if strategy != "cookies" else resolve_auth_mode(),
            "strategy": strategy,
        }

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = f"{stdout}\n{stderr}".strip()
    auth_mode: AuthMode | StrategyName
    if strategy == "po_token":
        auth_mode = "po_token"
    elif strategy == "cookies":
        auth_mode = resolve_auth_mode()
    else:
        auth_mode = "none"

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
            "auth_mode": auth_mode,
            "strategy": strategy,
        }

    needs = is_youtube_auth_error(combined)
    err = combined or f"yt-dlp exited {proc.returncode}"
    err_lines = [ln for ln in err.splitlines() if ln.strip()]
    short = "\n".join(err_lines[-6:])[:800]
    return {
        "ok": False,
        "needs_signin": needs,
        "error": short,
        "auth_mode": auth_mode,
        "strategy": strategy,
    }


def probe_download_auth(*, url: str | None = None) -> dict[str, Any]:
    """
    Fast yt-dlp probe: can we resolve a real video format (not storyboard-only)?

    Tries PO tokens first, then cookies fallback.
    """
    target = (url or _PROBE_URL).strip() or _PROBE_URL
    last: dict[str, Any] | None = None
    attempts: list[dict[str, Any]] = []

    for strategy, auth_args, _opts in iter_ytdlp_auth_strategies():
        result = _probe_once(target=target, auth_args=auth_args, strategy=strategy)
        attempts.append(
            {
                "strategy": strategy,
                "ok": bool(result.get("ok")),
                "error": result.get("error"),
            }
        )
        if result.get("ok"):
            result["attempts"] = attempts
            return result
        last = result

    if last is None:
        last = {
            "ok": False,
            "needs_signin": True,
            "error": "No YouTube download auth strategies configured.",
            "auth_mode": "none",
            "strategy": "none",
        }

    if last.get("needs_signin"):
        last["error"] = (
            "YouTube is asking to sign in / confirm you're not a bot. "
            "Start the PO token provider or reconnect cookies in Studio "
            "(browser login on the clip host or cookies.txt fallback).\n\n"
            + str(last.get("error") or "")
        )
    last["attempts"] = attempts
    return last


def looks_like_netscape_filename(name: str) -> bool:
    lower = (name or "").lower()
    return lower.endswith(".txt") or "cookie" in lower
