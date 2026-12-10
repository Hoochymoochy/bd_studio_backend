#!/usr/bin/env python3
"""Interactive YouTube login into a dedicated Chrome/Chromium profile for yt-dlp.

Run on the Ubuntu GPU / clip host (SSH + display, or VNC) as the same OS user
that runs FastAPI. Does NOT open remote-debugging ports.

Usage:
  export YT_BROWSER_PROFILE=/var/lib/dj-clipping/chrome-youtube
  export YT_BROWSER=chrome   # or chromium
  python youtube_browser_login.py

Env:
  YT_BROWSER_PROFILE  — Chrome user-data-dir (required, or defaults under backend/)
  YT_BROWSER          — chrome | chromium (default: chrome)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _default_profile() -> Path:
    return Path(__file__).resolve().parent / "chrome-youtube"


def profile_dir() -> Path:
    raw = (os.environ.get("YT_BROWSER_PROFILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return _default_profile()


def _load_dotenv_if_needed() -> None:
    """Pull YT_* from backend/.env when the shell only sourced without export."""
    needed = ("YT_BROWSER", "YT_BROWSER_PROFILE", "YT_COOKIES_FILE")
    if all((os.environ.get(k) or "").strip() for k in ("YT_BROWSER", "YT_BROWSER_PROFILE")):
        return
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key not in needed:
            continue
        if (os.environ.get(key) or "").strip():
            continue
        val = val.strip().strip('"').strip("'")
        if val:
            os.environ[key] = val


def browser_key() -> str:
    raw = (os.environ.get("YT_BROWSER") or "").strip().lower()
    if raw:
        return raw
    # Prefer whatever is installed (ARM hosts often only have Chromium).
    if find_browser_binary("chromium"):
        return "chromium"
    if find_browser_binary("chrome"):
        return "chrome"
    return "chromium"


def find_browser_binary(key: str) -> str | None:
    """Locate a system Chrome/Chromium binary (not Playwright's bundled Chromium)."""
    candidates: list[str] = []
    if key in ("chrome", "google-chrome", "google-chrome-stable"):
        candidates = [
            "google-chrome-stable",
            "google-chrome",
            "chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/google-chrome",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
    elif key in ("chromium", "chromium-browser"):
        candidates = [
            "chromium",
            "chromium-browser",
            "/snap/bin/chromium",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            r"C:\Program Files\Chromium\Application\chrome.exe",
        ]
    else:
        candidates = [
            key,
            "google-chrome-stable",
            "google-chrome",
            "chromium",
            "chromium-browser",
            "/snap/bin/chromium",
        ]

    for name in candidates:
        if os.path.sep in name or (len(name) > 1 and name[1] == ":"):
            if os.path.isfile(name) or os.path.islink(name):
                return name
            continue
        found = shutil.which(name)
        if found:
            return found
    return None


def ensure_profile(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def wait_for_operator() -> None:
    print()
    print("Sign into YouTube / Google in the browser window.")
    print("When you see your YouTube home (logged in), return here and press Enter.")
    try:
        input("> ")
    except EOFError:
        # Non-interactive: give a fixed settle window.
        print("No TTY — waiting 90s for manual login…")
        time.sleep(90)


def run_probe() -> int:
    try:
        from youtube_download_auth import probe_download_auth

        # Ensure the login profile is visible to the auth helper for this process.
        os.environ.setdefault("YT_BROWSER_PROFILE", str(profile_dir()))
        os.environ.setdefault("YT_BROWSER", browser_key())
        result = probe_download_auth()
        if result.get("ok"):
            title = result.get("title") or result.get("video_id") or "ok"
            print(f"[OK] yt-dlp probe succeeded ({title}).")
            return 0
        print("[FAIL] yt-dlp probe did not unlock formats.")
        err = result.get("error") or "unknown error"
        print(err)
        return 1
    except Exception as exc:
        print(f"[WARN] Could not run probe: {exc}")
        return 0


def main() -> int:
    _load_dotenv_if_needed()
    key = browser_key()
    profile = profile_dir()
    binary = find_browser_binary(key)
    if not binary and key == "chrome":
        # ARM / Chrome-less hosts: fall back to Chromium automatically.
        key = "chromium"
        binary = find_browser_binary(key)
    if not binary:
        print(
            f"Could not find a {key} browser binary on PATH.\n"
            "Install Google Chrome or Chromium on the host, then retry.\n"
            "Example (Ubuntu): sudo snap install chromium\n"
            "  then: export YT_BROWSER=chromium"
        )
        return 2
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print(
            "WARNING: DISPLAY is unset — Chromium has nowhere to draw a window.\n"
            "Use SSH with X11 forwarding, or a VNC/desktop session, then retry.\n"
            "  ssh -Y ubuntu@<host>\n"
        )

    ensure_profile(profile)
    os.environ["YT_BROWSER_PROFILE"] = str(profile)
    os.environ["YT_BROWSER"] = key

    print("=" * 56)
    print("YouTube browser profile login (yt-dlp download auth)")
    print("=" * 56)
    print(f"Browser:  {binary}")
    print(f"Profile:  {profile}")
    print(f"YT key:   {key}")
    print()
    print("Notes:")
    print("  - Uses --password-store=basic so cookies decrypt without a desktop keyring.")
    print("  - Does NOT enable --remote-debugging-port (nothing is exposed publicly).")
    print("  - Run as the same OS user that runs the FastAPI / yt-dlp process.")
    print()

    cmd = [
        binary,
        f"--user-data-dir={profile}",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=ChromeWhatsNewUI",
        "https://www.youtube.com/",
    ]

    print("Launching browser…")
    try:
        proc = subprocess.Popen(cmd)
    except OSError as exc:
        print(f"Failed to launch browser: {exc}")
        return 2

    try:
        wait_for_operator()
    finally:
        if proc.poll() is None:
            print("Closing browser…")
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except OSError:
                pass

    print(f"\nProfile saved at: {profile}")
    print("Add to backend .env if not already set:")
    print(f"  YT_BROWSER_PROFILE={profile}")
    print(f"  YT_BROWSER={key}")
    print()
    return run_probe()


if __name__ == "__main__":
    sys.exit(main())
