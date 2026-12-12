"""Tests for post_schedule (record of natively scheduled YouTube posts)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import post_schedule as ps
import youtube_publish


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("POST_SCHEDULE_DIR", str(tmp_path))


def _in(minutes: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def _add(when: datetime, title: str = "T", vid: str = "abc123"):
    return ps.add_entry(
        "owner1",
        platform="youtube",
        clip_id="c1",
        scheduled_at=when,
        video_id=vid,
        url=f"https://youtube.com/shorts/{vid}",
        title=title,
    )


def test_validate_future():
    assert ps.validate_future(_in(10).isoformat())
    with pytest.raises(ValueError):
        ps.validate_future(_in(0).isoformat())
    with pytest.raises(ValueError):
        ps.validate_future(_in(-5).isoformat())
    with pytest.raises(ValueError):
        ps.validate_future("")
    with pytest.raises(ValueError):
        ps.validate_future("not a date")


def test_list_sorted_with_derived_status():
    later = _add(_in(120), "later", "v2")
    past = _add(_in(-5), "past", "v0")
    soon = _add(_in(5), "soon", "v1")
    rows = ps.list_entries("owner1")
    assert [r["id"] for r in rows] == [past["id"], soon["id"], later["id"]]
    assert [r["status"] for r in rows] == ["published", "scheduled", "scheduled"]
    assert rows[1]["studio_url"].endswith("/v1/edit")


def test_remove_entry():
    e = _add(_in(5))
    ps.remove_entry("owner1", e["id"])
    assert ps.list_entries("owner1") == []
    with pytest.raises(KeyError):
        ps.remove_entry("owner1", e["id"])


def test_old_published_entries_are_pruned():
    _add(_in(-60 * 24 * (ps.KEEP_PUBLISHED_DAYS + 1)), "ancient", "old")
    _add(_in(5), "fresh", "new")
    assert [r["title"] for r in ps.list_entries("owner1")] == ["fresh"]


def test_invalid_owner_id_rejected():
    with pytest.raises(ValueError):
        ps.list_entries("../evil")


def _stub_youtube(monkeypatch):
    """Capture the insert() body without touching Google."""
    captured: dict = {}

    class _Req:
        def next_chunk(self):
            return None, {"id": "vid123"}

    class _Videos:
        def insert(self, part, body, media_body):
            captured["body"] = body
            return _Req()

    class _Client:
        def videos(self):
            return _Videos()

    import googleapiclient.discovery as discovery
    import googleapiclient.http as http
    from google.oauth2 import credentials as gcreds

    monkeypatch.setattr(youtube_publish, "ensure_fresh_token", lambda oid: {"access_token": "x"})
    monkeypatch.setattr(discovery, "build", lambda *a, **k: _Client())
    monkeypatch.setattr(http, "MediaFileUpload", lambda *a, **k: object())
    monkeypatch.setattr(
        gcreds.Credentials, "from_authorized_user_info", classmethod(lambda cls, *a, **k: object())
    )
    return captured


def test_publish_at_uploads_private_with_publish_at(tmp_path, monkeypatch):
    pytest.importorskip("googleapiclient")
    video = Path(tmp_path) / "clip.mp4"
    video.write_bytes(b"x")
    captured = _stub_youtube(monkeypatch)
    when = _in(30)
    result = youtube_publish.publish_video_file(
        "owner1", video, title="Hello", privacy="public", publish_at=when
    )
    status = captured["body"]["status"]
    assert status["privacyStatus"] == "private"
    assert status["publishAt"].endswith(".000Z")
    assert result["publish_at"] == status["publishAt"]
    assert result["video_id"] == "vid123"


def test_publish_at_in_past_rejected(tmp_path):
    video = Path(tmp_path) / "clip.mp4"
    video.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        youtube_publish.publish_video_file("owner1", video, title="x", publish_at=_in(-1))
