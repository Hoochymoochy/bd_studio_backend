"""
YouTube Shorts publish via Data API v3 using per-creator OAuth tokens.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from youtube_oauth import (
    fetch_channel_title,
    refresh_access_token,
    token_expiry_iso,
)

PRIVACY_MAP = {
    "public": "public",
    "unlisted": "unlisted",
    "private": "private",
}


def ensure_fresh_token(owner_id: str) -> dict[str, Any]:
    from creator_credentials import get_youtube_secrets, save_youtube_tokens

    secrets = get_youtube_secrets(owner_id)
    if not secrets:
        raise RuntimeError("YouTube is not connected for this account.")

    expires_at = secrets.get("expires_at")
    needs_refresh = True
    if expires_at:
        try:
            exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            needs_refresh = exp.timestamp() <= datetime.now(timezone.utc).timestamp() + 300
        except ValueError:
            needs_refresh = True

    if not needs_refresh and secrets.get("access_token"):
        return secrets

    refreshed = refresh_access_token(secrets)
    access_token = str(refreshed.get("token") or "")
    if not access_token:
        raise RuntimeError("YouTube token refresh failed.")

    display_name = secrets.get("display_name") or fetch_channel_title(access_token)
    save_youtube_tokens(
        owner_id,
        access_token=access_token,
        refresh_token=str(refreshed.get("refresh_token") or secrets.get("refresh_token") or ""),
        token_uri=str(refreshed.get("token_uri") or secrets.get("token_uri") or ""),
        client_id=str(refreshed.get("client_id") or secrets.get("client_id") or ""),
        client_secret=str(refreshed.get("client_secret") or secrets.get("client_secret") or ""),
        scopes=refreshed.get("scopes") or secrets.get("scopes"),
        expires_at=token_expiry_iso(expiry=refreshed.get("expiry")),
        display_name=display_name,
    )
    fresh = get_youtube_secrets(owner_id)
    if not fresh:
        raise RuntimeError("YouTube credentials missing after refresh.")
    return fresh


def publish_video_file(
    owner_id: str,
    video_path: Path,
    *,
    title: str,
    description: str = "",
    privacy: str = "public",
    tags: list[str] | None = None,
    publish_at: datetime | None = None,
) -> dict[str, Any]:
    """Upload a Short. With ``publish_at`` YouTube holds it private and releases it then."""
    if not video_path.is_file():
        raise RuntimeError(f"Video not found: {video_path}")

    secrets = ensure_fresh_token(owner_id)
    privacy_status = PRIVACY_MAP.get((privacy or "public").strip().lower(), "public")
    # Unverified Google apps often cannot set public — allow override via env.
    force = (os.environ.get("YOUTUBE_FORCE_PRIVACY") or "").strip().lower()
    if force in PRIVACY_MAP:
        privacy_status = PRIVACY_MAP[force]
    publish_at_str: str | None = None
    if publish_at is not None:
        # Native scheduling: upload private with a future publishAt and YouTube
        # flips it public at that time.
        if publish_at.tzinfo is None:
            publish_at = publish_at.replace(tzinfo=timezone.utc)
        publish_at = publish_at.astimezone(timezone.utc)
        if publish_at <= datetime.now(timezone.utc):
            raise RuntimeError("Scheduled time must be in the future.")
        publish_at_str = publish_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        privacy_status = "private"

    from publish_copy import YOUTUBE_HASHTAG_LIMIT, append_hashtags, normalize_hashtags

    hashtag_list = normalize_hashtags(tags)
    clean_title = (title or "").strip() or "Braindance clip"
    if "#shorts" in clean_title.lower():
        yt_title = clean_title[:100]
    else:
        suffix = " #Shorts"
        yt_title = f"{clean_title[: 100 - len(suffix)].rstrip()}{suffix}"

    desc = (description or "").strip()
    # Hashtags live in the description (the first 3 also surface above the title).
    desc = append_hashtags(
        desc, hashtag_list, limit=YOUTUBE_HASHTAG_LIMIT, block=True
    )
    if "#shorts" not in desc.lower():
        desc = f"{desc}\n#Shorts".strip() if desc else "#Shorts"

    tag_list: list[str] = []
    for t in [*hashtag_list, "Shorts"]:
        if t.lower() not in {x.lower() for x in tag_list}:
            tag_list.append(t)

    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    info = {
        "token": secrets.get("access_token"),
        "refresh_token": secrets.get("refresh_token"),
        "token_uri": secrets.get("token_uri") or "https://oauth2.googleapis.com/token",
        "client_id": secrets.get("client_id"),
        "client_secret": secrets.get("client_secret"),
        "scopes": secrets.get("scopes"),
    }
    creds = Credentials.from_authorized_user_info(info)
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    body = {
        "snippet": {
            "title": yt_title,
            "description": desc,
            "tags": tag_list,
            "categoryId": "10",
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    if publish_at_str:
        body["status"]["publishAt"] = publish_at_str
    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _status, response = request.next_chunk()

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError(f"YouTube upload returned no video id: {response}")

    shorts_url = f"https://youtube.com/shorts/{video_id}"
    return {
        "success": True,
        "video_id": video_id,
        "url": shorts_url,
        "privacy_status": privacy_status,
        "publish_at": publish_at_str,
        "display_name": secrets.get("display_name"),
        "title": yt_title,
        "description": desc,
    }
