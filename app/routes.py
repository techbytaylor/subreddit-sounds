import json
import secrets
from datetime import datetime
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app import login_throttle
from app.auth import is_authenticated, verify_password
from app.csrf import csrf_context, verify_csrf
from app.curated import curated_context
from app.db import get_db
from app.models import Run
from app.services import (
    backup_service,
    bandcamp_service,
    config_io,
    genre_scan_service,
    playlist_snapshot,
    post_import,
    reddit_service,
    run_retention,
    settings_service,
    spotify_service,
    targets_service,
    update_service,
)
from app.services.link_resolver import normalize_spotify_playlist_id
from app.timeutil import utcnow
from app.timezones import is_valid_timezone
from app.version import version_context

router = APIRouter()
templates = Jinja2Templates(
    directory="app/templates",
    context_processors=[csrf_context, curated_context, version_context, update_service.update_context],
)


def require_auth(request: Request) -> None:
    if not is_authenticated(request):
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/login"})


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "timestamp": utcnow().isoformat()}


@router.get("/login")
def login_page(request: Request, restored: bool = False):
    return templates.TemplateResponse(request, "login.html", {"error": None, "restored": restored})


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    _csrf: None = Depends(verify_csrf),
):
    locked_for = login_throttle.seconds_remaining(request)
    if locked_for > 0:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": f"Too many failed attempts. Try again in {int(locked_for) + 1}s."},
            status_code=429,
        )
    stored_hash = settings_service.get("admin_password_hash")
    stored_username = settings_service.get("admin_username")
    if stored_hash and username == stored_username and verify_password(password, stored_hash):
        login_throttle.reset(request)
        request.session["is_authenticated"] = True
        return RedirectResponse(url="/admin/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    login_throttle.record_failure(request)
    return templates.TemplateResponse(request, "login.html", {"error": "Invalid credentials"}, status_code=401)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/admin/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/dashboard")
def dashboard(request: Request, db: Session = Depends(get_db)):
    require_auth(request)
    mgr = getattr(request.app.state, "scheduler_manager", None)
    next_runs = mgr.next_runs() if mgr else {}
    connected = spotify_service.is_connected()
    targets = targets_service.list_targets(db)

    snapshots: dict[str, dict] = {}
    if connected:
        try:
            snapshots = playlist_snapshot.get_many([t.playlist_id for t in targets if t.playlist_id])
        except Exception:
            snapshots = {}  # e.g. the token refresh failed; show the page without track lists

    views = []
    for target in targets:
        latest_run = db.query(Run).filter(Run.target_id == target.id).order_by(desc(Run.id)).first()
        snapshot = snapshots.get(target.playlist_id) or {}
        views.append(
            {
                "target": target,
                "latest_run": latest_run,
                "next_run": next_runs.get(target.id),
                "playlist_name": snapshot.get("name"),
                "playlist_tracks": snapshot.get("tracks", []),
            }
        )

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "spotify_connected": connected,
            "reddit_connected": reddit_service.has_credentials(),
            "sync_timezone": settings_service.get("sync_timezone"),
            "views": views,
        },
    )


@router.get("/admin/runs")
def runs(request: Request, db: Session = Depends(get_db), run_id: int | None = None):
    require_auth(request)
    run_items = db.query(Run).order_by(desc(Run.id)).limit(100).all()
    return templates.TemplateResponse(
        request,
        "runs.html",
        {"runs": run_items, "highlight_run_id": run_id, "retention_days": run_retention.retention_days()},
    )


@router.post("/admin/run")
def run_now(
    request: Request,
    dry_run: bool = Form(False),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    require_auth(request)
    target_ids = [t.id for t in targets_service.list_targets(db, enabled_only=True)]
    run_id = request.app.state.sync_service.start_in_background(target_ids, trigger_type="manual", dry_run=dry_run)
    return _runs_redirect(run_id)


def _runs_redirect(run_id: int | None) -> RedirectResponse:
    url = f"/admin/runs?run_id={run_id}" if run_id is not None else "/admin/runs"
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/update/dismiss")
def update_dismiss(request: Request, _csrf: None = Depends(verify_csrf)):
    """Hide the banner for this release; a newer one shows it again."""
    require_auth(request)
    latest = settings_service.get("update_latest_version", "")
    if latest:
        settings_service.put("update_dismissed_version", latest)
    return RedirectResponse(url="/admin/dashboard", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# Spotify OAuth
# ---------------------------------------------------------------------------


@router.get("/spotify/authorize")
def spotify_authorize(request: Request):
    require_auth(request)
    state = secrets.token_urlsafe(16)
    request.session["spotify_state"] = state
    params = {
        "client_id": settings_service.get("spotify_client_id"),
        "response_type": "code",
        "redirect_uri": settings_service.get("spotify_redirect_uri"),
        "scope": spotify_service.SCOPES,
        "state": state,
    }
    return RedirectResponse(url=f"https://accounts.spotify.com/authorize?{urlencode(params)}")


@router.get("/callback")
def spotify_callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
):
    require_auth(request)
    expected = request.session.pop("spotify_state", None)
    if not expected or expected != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state — please try again")
    if error:
        raise HTTPException(status_code=400, detail=f"Spotify denied access: {error}")
    if not code:
        raise HTTPException(status_code=400, detail="Spotify returned no authorization code — please try again")
    spotify_service.exchange_code(code, settings_service.get("spotify_redirect_uri"))
    return RedirectResponse(url="/admin/dashboard", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _settings_context() -> dict:
    """Global (non-target) settings for the Settings page. Per-target config
    lives on the targets pages.

    Secrets are reported as *stored or not*, never by value: the save handler
    already treats a blank field as "keep the existing secret", so echoing the
    real one into an input's value attribute put credentials in the page source
    (and in any screenshot or screen-share of this page) for no benefit.
    """
    return {
        "spotify_client_id": settings_service.get("spotify_client_id", ""),
        "spotify_client_secret_set": bool(settings_service.get("spotify_client_secret", "")),
        "spotify_redirect_uri": settings_service.get("spotify_redirect_uri", ""),
        "spotify_connected": spotify_service.is_connected(),
        "reddit_sort": settings_service.get("reddit_sort", "top"),
        "reddit_timeframe": settings_service.get("reddit_timeframe", "week"),
        "reddit_user_agent": settings_service.get("reddit_user_agent", ""),
        "reddit_client_id": settings_service.get("reddit_client_id", ""),
        "reddit_client_secret_set": bool(settings_service.get("reddit_client_secret", "")),
        "min_track_duration_sec": settings_service.get("min_track_duration_sec", "120"),
        "run_retention_days": str(run_retention.retention_days()),
        "sync_timezone": settings_service.get("sync_timezone", "America/New_York"),
        "sync_enabled": settings_service.get("sync_enabled", "true"),
        "notify_webhook_url": settings_service.get("notify_webhook_url", ""),
        "update_check_enabled": settings_service.get("update_check_enabled", "true"),
    }


@router.get("/admin/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    require_auth(request)
    return templates.TemplateResponse(
        request,
        "settings.html",
        {"settings": _settings_context(), "saved": False, "backup_summary": backup_service.summarize(db)},
    )


@router.post("/admin/settings")
def settings_save(
    request: Request,
    _csrf: None = Depends(verify_csrf),
    spotify_client_id: str = Form(...),
    spotify_client_secret: str = Form(""),
    spotify_redirect_uri: str = Form(...),
    reddit_sort: str = Form("top"),
    reddit_timeframe: str = Form("week"),
    reddit_user_agent: str = Form(""),
    reddit_client_id: str = Form(""),
    reddit_client_secret: str = Form(""),
    min_track_duration_sec: int = Form(120),
    run_retention_days: int = Form(run_retention.DEFAULT_DAYS),
    sync_timezone: str = Form("America/New_York"),
    sync_enabled: str = Form("false"),
    notify_webhook_url: str = Form(""),
    update_check_enabled: str = Form("false"),
):
    require_auth(request)

    if not is_valid_timezone(sync_timezone.strip()):
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "settings": _settings_context(),
                "saved": False,
                "error": f"Unknown timezone {sync_timezone.strip()!r}. Use an IANA name such as America/New_York.",
            },
            status_code=400,
        )

    updates = {
        "spotify_client_id": spotify_client_id.strip(),
        "spotify_redirect_uri": spotify_redirect_uri.strip(),
        "reddit_sort": reddit_sort,
        "reddit_timeframe": reddit_timeframe,
        "reddit_client_id": reddit_client_id.strip(),
        "notify_webhook_url": notify_webhook_url.strip(),
        "min_track_duration_sec": str(max(0, min_track_duration_sec)),
        "run_retention_days": str(max(0, run_retention_days)),
        "sync_timezone": sync_timezone.strip(),
        "sync_enabled": "true" if sync_enabled == "true" else "false",
        "update_check_enabled": "true" if update_check_enabled == "true" else "false",
    }
    # Only overwrite the secret if a new one was provided
    if spotify_client_secret.strip():
        updates["spotify_client_secret"] = spotify_client_secret.strip()

    # Keep the existing User-Agent default if the field was cleared
    if reddit_user_agent.strip():
        updates["reddit_user_agent"] = reddit_user_agent.strip()

    # Reddit OAuth secret: only overwrite when provided. Whenever credentials
    # change, drop the cached app-only token so the next sync re-authenticates.
    if reddit_client_secret.strip():
        updates["reddit_client_secret"] = reddit_client_secret.strip()
    if reddit_client_id.strip() != settings_service.get("reddit_client_id") or reddit_client_secret.strip():
        updates["reddit_access_token"] = ""
        updates["reddit_token_expiry"] = "0"

    settings_service.put_many(updates)

    request.app.state.scheduler_manager.reschedule()

    return templates.TemplateResponse(
        request,
        "settings.html",
        {"settings": _settings_context(), "saved": True},
    )


@router.post("/admin/settings/test-reddit")
def settings_test_reddit(request: Request, db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    require_auth(request)
    # Test against a subreddit the user actually syncs, so "connected" means it.
    subs = [s for t in targets_service.list_targets(db) for s in reddit_service.parse_subreddits(t.subreddits)]
    subreddit = subs[0] if subs else "Music"
    ok, message = reddit_service.test_connection(subreddit, settings_service.get("reddit_user_agent"))
    return templates.TemplateResponse(
        request,
        "settings.html",
        {"settings": _settings_context(), "saved": False, "reddit_test": {"ok": ok, "message": message}},
        status_code=200 if ok else 400,
    )


@router.post("/admin/settings/export")
def settings_export(
    request: Request,
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
    include_secrets: str = Form("false"),
):
    require_auth(request)
    data = config_io.export_config(db, include_secrets=include_secrets == "true")
    body = json.dumps(data, indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="subreddit-sounds-settings.json"'},
    )


@router.post("/admin/settings/import")
def settings_import(
    request: Request,
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
    file: UploadFile = File(...),
):
    require_auth(request)
    try:
        summary = backup_service.restore(file.file.read(), db)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        return templates.TemplateResponse(
            request,
            "settings.html",
            {"settings": _settings_context(), "saved": False, "error": f"Restore failed: {exc}"},
            status_code=400,
        )
    request.app.state.scheduler_manager.reschedule()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {"settings": _settings_context(), "saved": False, "restored": summary, "backup_summary": summary},
    )


@router.post("/admin/settings/backup")
def settings_backup(request: Request, _csrf: None = Depends(verify_csrf)):
    """Download the whole database: settings, secrets, playlists, history, cache."""
    require_auth(request)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return Response(
        content=backup_service.make_backup(),
        media_type="application/vnd.sqlite3",
        headers={"Content-Disposition": f'attachment; filename="subreddit-sounds-backup-{stamp}.db"'},
    )


# ---------------------------------------------------------------------------
# Targets (playlists)
# ---------------------------------------------------------------------------

_NEW_FORM = {
    "name": "",
    "playlist_id": "",
    "subreddits": "",
    "genre_filter": "",
    "cap": 25,
    "bandcamp_enabled": False,
    "bandcamp_tags": "",
    "sync_hour": 7,
    "sync_minute": 0,
    "blocklist_enabled": False,
    "genre_include_substyles": True,
    "genre_include_unclassified": True,
}


def _form_from_target(t) -> dict:
    return {
        "name": t.name,
        "playlist_id": t.playlist_id,
        "subreddits": t.subreddits,
        "genre_filter": t.genre_filter or "",
        "cap": t.cap,
        "bandcamp_enabled": t.bandcamp_enabled,
        "bandcamp_tags": t.bandcamp_tags,
        "sync_hour": t.sync_hour,
        "sync_minute": t.sync_minute,
        "blocklist_enabled": t.blocklist_enabled,
        "genre_include_substyles": t.genre_include_substyles,
        "genre_include_unclassified": t.genre_include_unclassified,
    }


def _blocked_tracks(target) -> list[tuple[str, str]]:
    """Blocked track ids resolved to 'Artist — Title' where possible."""
    ids = [i.strip() for i in target.blocklist_ids.split(",") if i.strip()]
    if not ids:
        return []
    info: dict = {}
    if spotify_service.is_connected():
        try:
            info = spotify_service.get_tracks_info(ids)
        except Exception:
            info = {}
    return [(i, info.get(i, i)) for i in ids]


def _validate_target_form(db, form: dict, existing=None) -> tuple[dict | None, str | None]:
    """Validate submitted target fields; return (fields_to_save, error)."""
    subs = reddit_service.parse_subreddits(form["subreddits"])
    playlist_id = normalize_spotify_playlist_id(form["playlist_id"])
    if not playlist_id:
        return None, "Playlist ID is required."
    if not subs:
        return None, "Enter at least one subreddit."
    # The browser enforces these ranges too, but a hand-crafted POST used to get
    # an out-of-range hour stored, and CronTrigger then refused it at boot.
    if not 0 <= form["sync_hour"] <= 23 or not 0 <= form["sync_minute"] <= 59:
        return None, "Run time must be an hour of 0–23 and a minute of 0–59."
    if not 1 <= form["cap"] <= 500:
        return None, "Max songs must be between 1 and 500."
    # Verify only newly-added subreddits (spare Reddit's rate limit).
    current = {s.lower() for s in reddit_service.parse_subreddits(existing.subreddits)} if existing else set()
    added = [s for s in subs if s.lower() not in current]
    if added:
        try:
            problem = reddit_service.first_definitive_problem(added, settings_service.get("reddit_user_agent"))
        except Exception:
            # Verification is a convenience, not a gate. If Reddit can't be
            # reached at all (bad OAuth credentials, network down), that says
            # nothing about the subreddit, so let the save through instead of
            # failing the whole form. A genuinely bad sub still shows up in the
            # run log.
            problem = None
        if problem:
            return None, problem.message
    # Same deal for tags: only newly-added ones are checked, so a target saved
    # before a tag was retired (or while Bandcamp was down) stays editable.
    saved_tags = {t.lower() for t in bandcamp_service.parse_tags(existing.bandcamp_tags)} if existing else set()
    tags, tag_problem = bandcamp_service.resolve_tags(
        bandcamp_service.parse_tags(form["bandcamp_tags"]), skip=saved_tags
    )
    if tag_problem:
        return None, tag_problem.message
    tags = ", ".join(tags)
    # The checklist is the real input; the text field is only the fallback for a
    # target that has never been scanned (and for JS-off browsers).
    picked = [g.strip() for g in form.get("genres", []) if g.strip()]
    if not picked:
        picked = [g.strip() for g in form["genre_filter"].split(",") if g.strip()]

    fields = {
        "name": form["name"].strip() or "Playlist",
        "playlist_id": playlist_id,
        "subreddits": ", ".join(subs),
        "genre_filter": ", ".join(picked) or None,
        "genre_include_substyles": form["genre_include_substyles"] == "true",
        "genre_include_unclassified": form["genre_include_unclassified"] == "true",
        "cap": form["cap"],
        "bandcamp_enabled": form["bandcamp_enabled"] == "true",
        "bandcamp_tags": tags,
        "bandcamp_enabled_tags": tags,
        "sync_hour": form["sync_hour"],
        "sync_minute": form["sync_minute"],
        "blocklist_enabled": form["blocklist_enabled"] == "true",
    }
    return fields, None


def _reschedule(request: Request) -> None:
    mgr = getattr(request.app.state, "scheduler_manager", None)
    if mgr:
        mgr.reschedule()


def _render_targets(request: Request, db: Session, import_error: dict | None = None, status_code: int = 200):
    targets = targets_service.list_targets(db)
    mgr = getattr(request.app.state, "scheduler_manager", None)
    next_runs = mgr.next_runs() if mgr else {}
    sort = settings_service.get("reddit_sort", "top")
    timeframe = settings_service.get("reddit_timeframe", "week")
    # Each playlist's subreddits as links to the listing a sync reads, so the
    # bookmarklet import is click, click, paste instead of typing a URL.
    subreddit_links = {
        t.id: [
            (name, post_import.listing_url(name, sort, timeframe))
            for name in reddit_service.parse_subreddits(t.subreddits or "")
        ]
        for t in targets
    }
    return templates.TemplateResponse(
        request,
        "targets.html",
        {
            "targets": targets,
            "next_runs": next_runs,
            "subreddit_links": subreddit_links,
            "bookmarklet_href": post_import.bookmarklet_href(),
            # {"target_id", "message", "raw"}: reopens that playlist's Import box
            # with the paste kept, so a bad paste can be fixed rather than redone.
            "import_error": import_error,
        },
        status_code=status_code,
    )


@router.get("/admin/targets")
def targets_list(request: Request, db: Session = Depends(get_db)):
    require_auth(request)
    return _render_targets(request, db)


@router.get("/admin/targets/new")
def target_new(request: Request):
    require_auth(request)
    return templates.TemplateResponse(
        request, "target_form.html", {"form": dict(_NEW_FORM), "action": "/admin/targets", "error": None}
    )


@router.get("/admin/targets/{target_id}/edit")
def target_edit(request: Request, target_id: int, db: Session = Depends(get_db)):
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return templates.TemplateResponse(
        request,
        "target_form.html",
        {
            "form": _form_from_target(target),
            "action": f"/admin/targets/{target_id}",
            "target_id": target_id,
            "blocked_tracks": _blocked_tracks(target),
            "genre_rows": genre_scan_service.picker_rows(target),
            "genre_scan": genre_scan_service.load_scan(target),
            "scan_error": request.query_params.get("scan_error"),
            "error": None,
        },
    )


@router.post("/admin/targets/{target_id}/scan-genres")
def target_scan_genres(
    request: Request,
    target_id: int,
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    """Resolve recent posts and record which Spotify genres they actually contain.

    Read-only with respect to the playlist. Runs inline like a manual sync does,
    so the user gets the list back on the same page they clicked from.
    """
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    try:
        result = genre_scan_service.scan_target(target)
    except Exception as exc:
        return RedirectResponse(
            url=f"/admin/targets/{target_id}/edit?scan_error={quote(str(exc)[:200])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    targets_service.update_target(db, target_id, genre_scan=json.dumps(result))
    return RedirectResponse(url=f"/admin/targets/{target_id}/edit", status_code=status.HTTP_303_SEE_OTHER)


def _form_params(
    name: str = Form(""),
    playlist_id: str = Form(""),
    subreddits: str = Form(""),
    genre_filter: str = Form(""),
    genres: list[str] = Form([]),
    genre_include_substyles: str = Form("false"),
    genre_include_unclassified: str = Form("false"),
    cap: int = Form(25),
    bandcamp_enabled: str = Form("false"),
    bandcamp_tags: str = Form(""),
    sync_hour: int = Form(7),
    sync_minute: int = Form(0),
    blocklist_enabled: str = Form("false"),
) -> dict:
    return {
        "name": name,
        "playlist_id": playlist_id,
        "subreddits": subreddits,
        "genre_filter": genre_filter,
        "genres": genres,
        "genre_include_substyles": genre_include_substyles,
        "genre_include_unclassified": genre_include_unclassified,
        "cap": cap,
        "bandcamp_enabled": bandcamp_enabled,
        "bandcamp_tags": bandcamp_tags,
        "sync_hour": sync_hour,
        "sync_minute": sync_minute,
        "blocklist_enabled": blocklist_enabled,
    }


@router.post("/admin/targets")
def target_create(
    request: Request,
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
    form: dict = Depends(_form_params),
):
    require_auth(request)
    fields, error = _validate_target_form(db, form)
    if error:
        return templates.TemplateResponse(
            request,
            "target_form.html",
            {"form": form, "action": "/admin/targets", "error": error},
            status_code=400,
        )
    targets_service.create_target(db, **fields)
    _reschedule(request)
    return RedirectResponse(url="/admin/targets", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/targets/{target_id}")
def target_update(
    request: Request,
    target_id: int,
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
    form: dict = Depends(_form_params),
):
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    fields, error = _validate_target_form(db, form, existing=target)
    if error:
        # Re-show the genre checklist with what was just ticked. Without it the
        # form fell back to the unscanned layout, which drops the ticks and both
        # genre toggles, so fixing the error and saving again wiped the filter.
        picked = [g.strip() for g in form["genres"] if g.strip()]
        return templates.TemplateResponse(
            request,
            "target_form.html",
            {
                "form": {
                    **form,
                    "genre_include_substyles": form["genre_include_substyles"] == "true",
                    "genre_include_unclassified": form["genre_include_unclassified"] == "true",
                },
                "action": f"/admin/targets/{target_id}",
                "target_id": target_id,
                "blocked_tracks": _blocked_tracks(target),
                "genre_rows": genre_scan_service.picker_rows(target, chosen=picked),
                "genre_scan": genre_scan_service.load_scan(target),
                "error": error,
            },
            status_code=400,
        )
    targets_service.update_target(db, target_id, **fields)
    _reschedule(request)
    return RedirectResponse(url="/admin/targets", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/targets/{target_id}/delete")
def target_delete(request: Request, target_id: int, db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    require_auth(request)
    targets_service.delete_target(db, target_id)
    _reschedule(request)
    return RedirectResponse(url="/admin/targets", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/targets/{target_id}/toggle")
def target_toggle(request: Request, target_id: int, db: Session = Depends(get_db), _csrf: None = Depends(verify_csrf)):
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is not None:
        targets_service.update_target(db, target_id, enabled=not target.enabled)
        _reschedule(request)
    return RedirectResponse(url="/admin/targets", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/admin/targets/{target_id}/run")
def target_run(
    request: Request,
    target_id: int,
    dry_run: bool = Form(False),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    run_id = request.app.state.sync_service.start_in_background([target_id], trigger_type="manual", dry_run=dry_run)
    return _runs_redirect(run_id)


@router.post("/admin/targets/{target_id}/import")
def target_import(
    request: Request,
    target_id: int,
    posts_json: str = Form(""),
    dry_run: bool = Form(False),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    """Sync a playlist from posts pasted out of the bookmarklet, not a Reddit fetch."""
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    try:
        posts = post_import.parse_imported_posts(posts_json)
    except ValueError as exc:
        error = {"target_id": target_id, "message": str(exc), "raw": posts_json}
        return _render_targets(request, db, import_error=error, status_code=400)
    run_id = request.app.state.sync_service.start_in_background(
        [target_id], trigger_type="import", dry_run=dry_run, posts=posts
    )
    return _runs_redirect(run_id)


@router.post("/admin/targets/{target_id}/blocklist/remove")
def target_blocklist_remove(
    request: Request,
    target_id: int,
    track_id: str = Form(...),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf),
):
    require_auth(request)
    target = targets_service.get_target(db, target_id)
    if target is not None:
        remaining = [i.strip() for i in target.blocklist_ids.split(",") if i.strip() and i.strip() != track_id]
        targets_service.update_target(db, target_id, blocklist_ids=",".join(remaining))
    return RedirectResponse(url=f"/admin/targets/{target_id}/edit", status_code=status.HTTP_303_SEE_OTHER)
