"""Manual import: the bookmarklet's JSON, the import route, and a sync fed by it."""

import json
import os
import shutil
import subprocess
import tempfile
from urllib.parse import unquote

os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import routes  # noqa: E402
from app.csrf import verify_csrf  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Run, Target  # noqa: E402
from app.services import post_import  # noqa: E402
from app.services import sync_service as S  # noqa: E402

Base.metadata.create_all(bind=engine)

SPOTIFY = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"


@pytest.fixture(autouse=True)
def _clean():
    db = SessionLocal()
    db.query(Run).delete()
    db.query(Target).delete()
    db.commit()
    db.close()


def _target_id():
    db = SessionLocal()
    try:
        t = Target(name="T", enabled=True, playlist_id="PL", subreddits="a", cap=25)
        db.add(t)
        db.commit()
        return t.id
    finally:
        db.close()


# --- parser ---


def test_parses_bookmarklet_output():
    raw = json.dumps([{"url": SPOTIFY, "title": " Artist - Song "}, {"url": "https://youtu.be/x", "title": ""}])
    assert post_import.parse_imported_posts(raw) == [
        {"data": {"url": SPOTIFY, "title": "Artist - Song"}},
        {"data": {"url": "https://youtu.be/x", "title": "(no title)"}},
    ]


def test_skips_entries_without_a_link():
    raw = json.dumps([{"title": "no url"}, "junk", {"url": "  "}, {"url": SPOTIFY}])
    assert post_import.parse_imported_posts(raw) == [{"data": {"url": SPOTIFY, "title": "(no title)"}}]


@pytest.mark.parametrize(
    "raw, message",
    [
        ("", "Paste the posts"),
        ("https://example.com", "doesn't look like"),
        ('{"url": "x"}', "expected a list"),
        ("[]", "No post links"),
    ],
)
def test_rejects_bad_pastes(raw, message):
    with pytest.raises(ValueError, match=message):
        post_import.parse_imported_posts(raw)


def test_caps_the_number_of_posts():
    raw = json.dumps([{"url": f"https://x/{i}"} for i in range(post_import.MAX_POSTS + 5)])
    assert len(post_import.parse_imported_posts(raw)) == post_import.MAX_POSTS


def test_bookmarklet_is_a_javascript_url():
    href = post_import.bookmarklet_href()
    assert href.startswith("javascript:(function(){")
    assert "shreddit-post" in unquote(href)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_bookmarklet_is_valid_javascript(tmp_path):
    script = tmp_path / "bookmarklet.js"
    script.write_text(unquote(post_import.bookmarklet_href().removeprefix("javascript:")), encoding="utf-8")
    subprocess.run(["node", "--check", str(script)], check=True)


# --- route ---


class _FakeSync:
    def __init__(self):
        self.calls = []

    def start_in_background(self, target_ids, trigger_type, dry_run=False, posts=None):
        self.calls.append((target_ids, trigger_type, dry_run, posts))
        return 7


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(routes, "is_authenticated", lambda request: True)
    monkeypatch.setattr("app.services.settings_service.is_setup_complete", lambda: True)
    app.dependency_overrides[verify_csrf] = lambda: None
    with TestClient(app) as c:
        fake = _FakeSync()
        app.state.sync_service = fake
        c.fake = fake
        yield c
    app.dependency_overrides.pop(verify_csrf, None)


def test_import_route_starts_an_import_run(client):
    tid = _target_id()
    raw = json.dumps([{"url": SPOTIFY, "title": "A - B"}])
    resp = client.post(
        f"/admin/targets/{tid}/import", data={"posts_json": raw, "dry_run": "true"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/runs?run_id=7"
    assert client.fake.calls == [([tid], "import", True, [{"data": {"url": SPOTIFY, "title": "A - B"}}])]


def test_bad_paste_reshows_the_page_with_the_error(client):
    tid = _target_id()
    resp = client.post(f"/admin/targets/{tid}/import", data={"posts_json": "not json"}, follow_redirects=False)
    assert resp.status_code == 400
    assert "doesn&#39;t look like the bookmarklet" in resp.text
    assert ">not json</textarea>" in resp.text
    assert client.fake.calls == []


def test_import_for_unknown_playlist_is_404(client):
    resp = client.post("/admin/targets/999/import", data={"posts_json": "[]"}, follow_redirects=False)
    assert resp.status_code == 404


def test_playlists_page_offers_the_bookmarklet(client):
    _target_id()
    resp = client.get("/admin/targets")
    assert resp.status_code == 200
    assert 'href="javascript:' in resp.text
    assert "Import posts" in resp.text


# --- sync ---


def test_run_once_uses_imported_posts_instead_of_fetching(monkeypatch):
    def no_fetch(*a, **k):
        raise AssertionError("an import must not fetch subreddits")

    settings = {"min_track_duration_sec": "0"}
    monkeypatch.setattr(S.settings_service, "get", lambda k, d="": settings.get(k, d))
    monkeypatch.setattr(S.reddit_service, "fetch_posts", no_fetch)
    monkeypatch.setattr(S.notify_service, "notify_run_failed", lambda run: None)
    added: list = []
    monkeypatch.setattr(S.spotify_service, "is_connected", lambda: True)
    monkeypatch.setattr(S.spotify_service, "get_playlist_track_ids", lambda pid: [])
    monkeypatch.setattr(S.spotify_service, "get_tracks_info", lambda ids: {})
    monkeypatch.setattr(S.spotify_service, "add_tracks", lambda pid, ids: added.extend(ids))
    monkeypatch.setattr(S.spotify_service, "remove_tracks", lambda pid, ids: None)

    db = SessionLocal()
    try:
        target = db.get(Target, _target_id())
        posts = [{"data": {"url": SPOTIFY, "title": "A - B"}}]
        rid = S.SyncService().run_once(db, target, "import", posts=posts)
        run = db.get(Run, rid)
        assert run.status == "success"
        assert "imported from a Reddit page" in run.log
        assert added == ["4uLU6hMCjMI75M1A2tKUQC"]
    finally:
        db.close()


# --- subreddit links ---


def test_listing_url_for_top_includes_timeframe():
    assert post_import.listing_url("Metal", "top", "week") == "https://www.reddit.com/r/Metal/top/?t=week"


def test_listing_url_other_sorts_and_multis():
    assert post_import.listing_url("a+b", "hot", "week") == "https://www.reddit.com/r/a+b/hot/"
    assert post_import.listing_url("Metal", "bogus", "month") == "https://www.reddit.com/r/Metal/top/?t=month"


def test_playlists_page_links_each_subreddit(client, monkeypatch):
    db = SessionLocal()
    db.add(Target(name="T", enabled=True, playlist_id="PL", subreddits="r/Metal, doommetal", cap=25))
    db.commit()
    db.close()
    resp = client.get("/admin/targets")
    assert 'href="https://www.reddit.com/r/Metal/top/?t=week"' in resp.text
    assert ">r/doommetal</a>" in resp.text
