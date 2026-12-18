"""FastAPI app: feed mode, read mode, folders, tags, health, manage.

Server-rendered Jinja2 with a thin JSON API for the interactive bits (mark
read, star, infinite scroll). No SPA build step: this box has 2 cores and the
point of read mode is server-rendered article text.

Binding: the app refuses to start without credentials on a non-loopback bind.
A sibling self-hosted app on the deployment host is hard-blocked on non-loopback
the same discipline applies here -- the reader holds a session-equivalent view
of every subscribed channel.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from markupsafe import Markup, escape
from fastapi.templating import Jinja2Templates

from tgreader import db
from tgreader.config import load_config

WEB_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


_DIGEST_GENERATION_LOCK = threading.Lock()


def _digest_tick() -> None:
    """One scheduler pass: after DIGEST_HOUR, generate today's digest once.

    Runs in a worker thread (the model call is blocking urllib). The lock
    keeps the Generate-now button and this tick from racing; the loser simply
    skips, because the winner already made today's row. A quiet-day row still
    counts as made, so this never retries all evening.
    """
    from datetime import datetime, timezone

    from tgreader import digest

    config = load_config()
    # Hour and on/off come from the settings page when set there, .env
    # otherwise -- read fresh each tick, so a change needs no restart.
    settings = digest.load_settings(config)
    if not settings.enabled:
        return
    if not _DIGEST_GENERATION_LOCK.acquire(blocking=False):
        return
    try:
        run_date = digest.today_run_date()
        if db.get_digest(run_date) is not None:
            return
        if datetime.now(timezone.utc).hour < settings.hour:
            return
        result = digest.generate(run_date=run_date, config=config)
        print(f"digest: {result['run_date']} generated"
              f" ({result['stories']} stories, {result['posts']} posts, {result['model']})",
              flush=True)
    finally:
        _DIGEST_GENERATION_LOCK.release()


async def _digest_scheduler() -> None:
    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(_digest_tick)
        except Exception as exc:  # noqa: BLE001
            # A failed generation retries on the next tick; the scheduler
            # itself must never die, or digests stop silently.
            print(f"digest scheduler: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Apply migrations on boot so a fresh checkout works with no extra step.
    db.apply_migrations()
    # The digest generates itself inside the web process. No boot-time tick:
    # the loop fires the first pass ten minutes in, so a restart never
    # generates mid-boot and tests never see it.
    task = asyncio.create_task(_digest_scheduler())
    yield
    task.cancel()


app = FastAPI(title="tgreader", docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------------------------------------------------------------- auth
def _expected_auth() -> tuple[str, str]:
    config = load_config()
    user = os.environ.get("READER_WEB_USER", "") or ""
    password = os.environ.get("READER_WEB_PASSWORD", "") or ""
    if not user or not password:
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"
        if env_path.exists():
            from tgreader.config import _parse_env_file

            values = _parse_env_file(env_path)
            user = values.get("READER_WEB_USER", "")
            password = values.get("READER_WEB_PASSWORD", "")
    return user, password


# Phone browsers forget HTTP Basic credentials whenever the tab is evicted or
# the app is reopened, so the reader asked for the password again every few
# minutes on iOS. After one successful Basic login we set a long-lived cookie
# and accept it instead. The token is derived from the credentials themselves:
# no server-side session store, and changing the password logs every device out.
AUTH_COOKIE = "tgreader_auth"
AUTH_COOKIE_MAX_AGE = 365 * 24 * 3600


def _auth_token(user: str, password: str) -> str:
    key = hashlib.sha256(f"{user}:{password}".encode("utf-8")).digest()
    return hmac.new(key, b"tgreader-web-session-v1", hashlib.sha256).hexdigest()


# Icons are served without auth: iOS fetches the home-screen icon in a
# separate request that may carry neither the Basic header nor the cookie, and
# on a 401 it silently falls back to a screenshot of the page.
PUBLIC_PATHS = frozenset({
    "/static/favicon.svg", "/static/favicon-32.png", "/static/apple-touch-icon.png",
    "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico",
})


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    """HTTP Basic on every route, remembered by a cookie afterwards.

    Skipped only when no credentials are configured AND the bind is loopback
    -- enforced at startup in `serve()`, so an exposed instance always has auth.
    """
    user, password = _expected_auth()
    if not user or not password or request.url.path in PUBLIC_PATHS:
        return await call_next(request)

    token = _auth_token(user, password)
    if hmac.compare_digest(request.cookies.get(AUTH_COOKIE, ""), token):
        return await call_next(request)

    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            given_user, _, given_password = decoded.partition(":")
        except Exception:  # noqa: BLE001
            given_user = given_password = ""
        if hmac.compare_digest(given_user.encode(), user.encode()) and hmac.compare_digest(
            given_password.encode(), password.encode()
        ):
            response = await call_next(request)
            # Not `secure`: the reader is served over plain HTTP on the
            # tailnet, which already encrypts the link.
            response.set_cookie(
                AUTH_COOKIE,
                token,
                max_age=AUTH_COOKIE_MAX_AGE,
                httponly=True,
                samesite="lax",
            )
            return response

    return Response(
        status_code=401,
        content="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="tgreader"'},
    )


# ---------------------------------------------------------------- helpers
def _shell_context(**extra: Any) -> dict[str, Any]:
    """Context every page needs to render the navigation column.

    app.js swaps the whole nav on client-side navigation, so a route that left
    out `tags` (as /health did) made the tag cloud vanish the moment you
    clicked into it. Building the nav context in one place keeps every page's
    sidebar identical.
    """
    return {
        "channels": db.list_channels(),
        "folders": db.list_folders(),
        "folder_members": db.folder_members(),
        "tags": db.list_tags(),
        "stats": db.db_stats(),
        **extra,
    }


def row_to_post(row: sqlite3.Row) -> dict[str, Any]:
    """Row -> template dict, decoding the JSON columns at the boundary."""
    post = dict(row)
    for column in ("entities", "media", "links"):
        if column in post and isinstance(post[column], str):
            try:
                post[column] = json.loads(post[column])
            except json.JSONDecodeError:
                post[column] = []
    post["is_read"] = post.get("read_at") is not None
    post["media_kinds"] = sorted({m.get("type", "?") for m in (post.get("media") or [])})
    # Post HTML is rebuilt from arbitrary public-channel text. It is sanitized
    # HERE, at the boundary, so no template can ever emit it raw -- and a post
    # with no usable HTML still has `text` to fall back to.
    from tgreader.sanitize import sanitize
    post["html_safe"] = sanitize(post.get("html"))
    return post


def humanize_size(num: int | None) -> str:
    if not num:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.0f} {unit}"
        num /= 1024
    return f"{num:.0f} TB"


templates.env.filters["humanize_size"] = humanize_size


def _from_json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


templates.env.filters["fromjson"] = _from_json


def _asset_url(name: str) -> str:
    """`/static/<name>?v=<mtime>` so a deploy is picked up without a hard reload.

    StaticFiles answers with Last-Modified/ETag but no Cache-Control, so
    browsers cache app.css/app.js heuristically and kept running the previous
    version after an update -- new markup with old styles and handlers.
    """
    try:
        version = int((WEB_DIR / "static" / name).stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{name}?v={version}"


templates.env.globals["asset_url"] = _asset_url


def _ts(value: str | None, kind: str = "datetime", cls: str = "", empty: str = "never") -> Markup:
    """A stored UTC timestamp as `<time>`, shown in the viewer's local time.

    The server does not know the browser's zone, so the text rendered here is
    UTC and labelled as such; app.js rewrites every `time[data-local]` --
    including ones added later by navigation or Load more -- into local time.
    `kind` is "datetime", "date", or "datetime-tz" (adds the zone name).
    """
    if not value:
        return Markup(escape(empty))
    shown = value[:10] if kind == "date" else value[:16].replace("T", " ") + " UTC"
    return Markup('<time{cls} datetime="{v}" data-local="{k}">{t}</time>').format(
        cls=Markup(f' class="{escape(cls)}"') if cls else "", v=value, k=kind, t=shown)


templates.env.globals["ts"] = _ts


# ---------------------------------------------------------------- feed mode
@app.get("/", response_class=HTMLResponse)
def feed(
    request: Request,
    folder: str | None = None,
    tag: str | None = None,
    channel: str | None = None,
    unread: int = 0,
    starred: int = 0,
    q: str | None = None,
    limit: int = 60,
):
    """The feed column: dense reverse-chronological list, scoped by nav selection.

    `unread` and `starred` narrow any scope; the switch offers one at a time.
    """
    if q:
        rows = db.search_posts(q, limit=limit)
    else:
        rows = db.recent_posts(
            limit=limit,
            folder_slug=folder,
            tag_slug=tag,
            unread_only=bool(unread),
            starred_only=bool(starred),
            channel_handle=channel,
        )

    posts = [row_to_post(r) for r in rows]
    return templates.TemplateResponse(
        request, "feed.html",
        _shell_context(
            posts=posts,
            # A channel scope shows the channel's name and avatar in the feed
            # head, with a link to its settings card.
            channel_obj=db.get_channel(channel) if channel else None,
            # Counts for the All / Unread / Starred switch; a search has no switch.
            scope_counts=None if q else db.count_feed(folder, tag, channel),
            active={"folder": folder, "tag": tag, "channel": channel,
                    "unread": unread, "starred": starred, "q": q},
            limit=limit,
        ),
    )


# ---------------------------------------------------------------- read mode
def _reader_context(post_id: int) -> dict[str, Any]:
    """Everything the reader body needs, built once and shared.

    Both `/read/{id}` (full page) and `/read/{id}/fragment` (3-column shell)
    render `_reader_body.html` through this, so the two cannot drift.
    """
    row = db.get_post(post_id)
    if not row:
        raise HTTPException(status_code=404, detail="post not found")
    post = row_to_post(row)
    return {
        "post": post,
        "channel": db.get_channel(post["handle"]) or {},
        "prev": db.adjacent_post(post_id, "prev"),
        "next": db.adjacent_post(post_id, "next"),
    }


@app.get("/read/{post_id}/fragment", response_class=HTMLResponse)
def read_fragment(request: Request, post_id: int, auto: int = 1):
    """Post body only, for the reader column.

    `auto` defaults to 1 here: opening a post in the 3-column shell IS the read
    signal, so there is no separate confirm to click.
    """
    context = _reader_context(post_id)
    if auto:
        db.mark_read(post_id)
    return templates.TemplateResponse(request, "_reader_body.html", context)


@app.api_route("/media/{post_id}/{index}", methods=["GET", "HEAD"])
def media_file(post_id: int, index: int):
    """Serve cached media, or enqueue a fetch and 404.

    HEAD is accepted so app.js can poll for readiness without pulling the
    body: polling with GET downloaded a whole video just to learn it existed,
    then downloaded it again for the <video> element.

    Deliberately never touches the network. This runs in the web process, and a
    Telegram client here would race the worker's session -- two clients on one
    session raise AuthKeyDuplicated and invalidate the auth key, which needs a
    re-login on a real account. So a miss enqueues work for the worker and the
    browser retries (see app.js).
    """
    from tgreader import media as media_cache

    found = media_cache.lookup(post_id, index)
    if found is None:
        post = db.get_post(post_id)
        # Only queue if this index is actually a downloadable media item. A
        # link_preview entry, or an index past the end of the list, would
        # otherwise queue a fetch the worker can never satisfy -- a row that
        # retries its full budget on every page view before being dropped.
        if post is not None and media_cache.is_downloadable(post, index):
            media_cache.enqueue(post_id, index)
        raise HTTPException(status_code=404, detail="media not cached")

    path, content_type = found
    return FileResponse(
        path,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.get("/avatar/{handle}")
def avatar_file(handle: str):
    """Serve a cached channel avatar.

    Like /media, this reads from disk only -- if the file is absent the UI falls
    back to the placeholder SVG. Avatar *downloading* is the worker's job.
    """
    from tgreader import media as media_cache

    row = db.get_connection().execute(
        "select rel_path, content_type from avatar_cache where handle = ?", (handle,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no avatar")

    path = media_cache.cache_root() / row["rel_path"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="no avatar")
    return FileResponse(
        path,
        media_type=row["content_type"],
        headers={"Cache-Control": "private, max-age=604800"},
    )


@app.get("/read/{post_id}", response_class=HTMLResponse)
def read(request: Request, post_id: int, auto: int = 0):
    context = _reader_context(post_id)
    if auto:
        # Opening a post in read mode is the read signal -- no separate confirm.
        db.mark_read(post_id)

    post = context["post"]
    return templates.TemplateResponse(
        request, "read.html",
        {
            **context,
            "next_in_channel": db.adjacent_post(post_id, "next", channel_handle=post["handle"]),
            "next_unread": db.next_unread(),
            "next_unread_channel": db.next_unread(post["handle"]),
            **_shell_context(),
        },
    )


@app.get("/read", response_class=HTMLResponse)
def read_start(request: Request, channel: str | None = None):
    """Start sequential reading at the oldest unread post."""
    row = db.next_unread(channel)
    if not row:
        return templates.TemplateResponse(
            request, "empty.html",
            _shell_context(message="Nothing unread. You are all caught up."),
        )
    return RedirectResponse(f"/read/{row['id']}?auto=1", status_code=303)


# ---------------------------------------------------------------- channel card
@app.get("/channel/{handle}")
def channel_page(handle: str):
    """Old channel URL, still linked from bookmarks: send it to the card.

    Clicking a channel in the nav now opens its posts in the feed + reader
    columns like a folder or tag does; the management controls live on the
    full-width card under Settings.
    """
    return RedirectResponse(f"/manage/channel/{quote(handle)}", status_code=303)


@app.get("/manage/channel/{handle}", response_class=HTMLResponse)
def channel_card(request: Request, handle: str):
    ch = db.get_channel(handle)
    if not ch:
        raise HTTPException(status_code=404, detail="channel not found")
    return templates.TemplateResponse(
        request, "channel.html",
        _shell_context(
            channel=ch,
            all_tags=db.list_tags(),
            assigned_folders=db.channel_folders(handle),
            assigned_tags=[t["slug"] for t in db.channel_tags(handle)],
            suggestions=db.pending_suggestions(handle),
            unread=db.unread_count(handle),
            post_count=db.count_posts(ch["id"]),
            oldest=db.oldest_post(ch["id"]),
            backfill=db.get_backfill_request(handle),
            active={"view": "manage"},
        ),
    )


# ---------------------------------------------------------------- add channel
@app.get("/add", response_class=HTMLResponse)
def add_channel_page(request: Request):
    """Form for adding a channel without touching the CLI.

    Submitting does NOT subscribe immediately. Doing that here would need a
    Telegram client in the web process -- which races the worker's session --
    and would block for as long as the backfill takes. The handle is validated
    and queued instead; the worker picks it up on its next cycle.
    """
    return templates.TemplateResponse(
        request, "add.html",
        _shell_context(
            pending=db.get_connection().execute(
                "select * from pending_channels order by added_at desc limit 20"
            ).fetchall(),
            active={"view": "add"},
        ),
    )


@app.post("/api/channels")
def api_add_channel(payload: dict):
    """Validate and queue a channel handle for the worker to subscribe."""
    import re

    raw = (payload.get("handle") or "").strip().lstrip("@").strip()
    raw = raw.split("/")[-1] if "/" in raw else raw
    # Telegram usernames are case-insensitive and channels.handle is stored
    # lowercase. A queued "Example_Channel" was tracked under that spelling by the
    # worker, and the case-sensitive checks there then treated the channel as
    # removed: its live events were ignored and its backfill rerun on every
    # restart. Lowercase at the door.
    raw = raw.lower()

    if not raw or not re.fullmatch(r"[A-Za-z0-9_]{4,32}", raw):
        raise HTTPException(
            status_code=400,
            detail="That does not look like a channel handle. Try @example_channel.",
        )
    if db.get_channel(raw):
        raise HTTPException(status_code=409, detail=f"@{raw} is already subscribed.")

    existing = db.get_connection().execute(
        "select * from pending_channels where handle = ? and status = 'queued'",
        (raw,),
    ).fetchone()
    if existing:
        return {"ok": True, "handle": raw, "queued": False,
                "message": f"@{raw} is already queued."}

    with db.transaction() as tx:
        tx.execute(
            # A row from an earlier failed (or removed) attempt is re-queued
            # rather than tripping the unique constraint on handle.
            "insert into pending_channels (handle, added_at, status) values (?, ?, 'queued')"
            " on conflict(handle) do update set added_at = excluded.added_at,"
            " status = 'queued', note = null",
            (raw, db.utcnow()),
        )
    return {
        "ok": True,
        "handle": raw,
        "queued": True,
        "message": f"@{raw} queued. The worker picks it up within ~10 seconds, "
                   "then backfills 30 days; the list below updates as it goes.",
    }


@app.get("/api/pending")
def api_pending():
    rows = db.get_connection().execute(
        "select handle, status, note, added_at from pending_channels"
        " order by added_at desc limit 20"
    ).fetchall()
    return {"pending": [dict(r) for r in rows]}


# ---------------------------------------------------------------- health
@app.get("/health", response_class=HTMLResponse)
def health(request: Request):
    return templates.TemplateResponse(
        request, "health.html",
        _shell_context(rows=db.channel_health_rows(), active={"view": "health"}),
    )


# ---------------------------------------------------------------- diagnostics
@app.get("/diagnostics", response_class=HTMLResponse)
def diagnostics_page(request: Request):
    """Vitals: cache size, per-channel freshness, queue health, flood state.

    Everything here answers a question that has come up repeatedly on this
    project -- is something silently failing? -- and nothing touches Telegram,
    so it is safe to load.
    """
    from tgreader import diagnostics

    return templates.TemplateResponse(
        request, "diagnostics.html",
        _shell_context(d=diagnostics.full_report(), active={"view": "diagnostics"}),
    )


@app.get("/api/diagnostics")
def api_diagnostics():
    from tgreader import diagnostics

    return diagnostics.full_report()


# ---------------------------------------------------------------- daily digest
RUN_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_run_date(value: str) -> bool:
    """A real calendar date, not just the right shape: /digest/2026-13-99 must
    404 rather than render an empty state for a day that never existed."""
    if not RUN_DATE_RE.match(value):
        return False
    from datetime import datetime

    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _digest_context(run_date: str | None) -> dict[str, Any]:
    """Template context for the digest page: the row, its structured render,
    the posts behind the stories, and recent dates for navigation."""
    from tgreader.digest import REASON_LABELS, TYPE_LABELS, load_settings, today_run_date

    row = db.get_digest(run_date) if run_date else db.latest_digest()
    common = {
        "dates": db.list_digests(),
        "requested_date": run_date,
        "type_emoji": TYPE_LABELS,
        "reason_labels": REASON_LABELS,
        "hour": load_settings().hour,
        "today": today_run_date(),
        "active": {"view": "digest"},
    }
    if row is None:
        return _shell_context(digest=None, render=None, posts_by_id={}, **common)
    posts = db.digest_posts(row["id"])
    return _shell_context(
        digest=row,
        render=db.digest_render(row["id"]) or {"sections": []},
        posts_by_id={p["id"]: p for p in posts},
        **common,
    )


@app.get("/digest", response_class=HTMLResponse)
def digest_page(request: Request):
    """Today's (or the latest) digest, read in the app -- no push, no bot."""
    return templates.TemplateResponse(request, "digest.html", _digest_context(None))


# ---------------------------------------------------------------- digest settings
@app.get("/digest/settings", response_class=HTMLResponse)
def digest_settings_page(request: Request):
    """Digest size, selection caps, schedule, provider and model.

    Registered before /digest/{run_date} so "settings" is never read as a
    date. Overrides live in app_settings; .env keeps defaults and the keys.
    """
    from tgreader import digest

    config = load_config()
    settings = digest.load_settings(config)
    # The selection preview is plain SQL over today's window -- cheap enough
    # to run on every page load, and it answers "what would these caps pick".
    preview = digest.generate(dry_run=True, config=config)
    recent = []
    for d in db.list_digests(limit=7):
        row = db.get_digest(d["run_date"])
        render = db.digest_render(row["id"]) if row else None
        recent.append({**dict(d), "model": (render or {}).get("model"),
                       "provider": (render or {}).get("provider"),
                       "stories": (render or {}).get("story_count"),
                       "llm_error": (render or {}).get("llm_error")})
    return templates.TemplateResponse(request, "digest_settings.html", _shell_context(
        s=settings.as_form(),
        overridden=sorted(k[len(digest.SETTINGS_PREFIX):] for k in db.get_settings(digest.SETTINGS_PREFIX)),
        providers=digest.provider_status(config),
        limits=digest.LIMITS,
        instructions_max=digest.INSTRUCTIONS_MAX,
        preview=preview,
        reason_labels=digest.REASON_LABELS,
        recent=recent,
        active={"view": "digest-settings"},
    ))


@app.post("/api/digest/settings")
def api_digest_settings(payload: dict):
    from tgreader import digest

    try:
        settings = digest.save_settings(payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "settings": settings.as_form()}


@app.post("/api/digest/settings/reset")
def api_digest_settings_reset():
    from tgreader import digest

    return {"ok": True, "removed": digest.reset_settings()}


@app.post("/api/digest/settings/check-model")
def api_digest_check_model(payload: dict):
    """Ping the provider/model from the form (saved or not) with a tiny
    prompt, so a typo in the model id shows up now and not at 16:00."""
    from tgreader import digest

    try:
        settings = digest.validate_settings(payload or {}, digest.load_settings())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return digest.check_model(settings)


@app.get("/digest/{run_date}", response_class=HTMLResponse)
def digest_date_page(request: Request, run_date: str):
    if not _valid_run_date(run_date):
        raise HTTPException(status_code=404, detail="no such digest date")
    return templates.TemplateResponse(request, "digest.html", _digest_context(run_date))


@app.post("/api/digest/generate")
def api_digest_generate(payload: dict):
    """Generate (or regenerate) a day's digest on demand.

    Selection is SQL and the model call is an outbound HTTPS request, exactly
    like /api/suggest -- no Telegram client, so this is safe in the web
    process. A regenerate replaces the day's row, and the window is anchored,
    so the same date always regenerates over the same bounds.
    """
    from tgreader import digest

    run_date = (payload or {}).get("date") or None
    if run_date and not _valid_run_date(str(run_date)):
        raise HTTPException(status_code=400, detail="date must be a real YYYY-MM-DD day")
    if not _DIGEST_GENERATION_LOCK.acquire(blocking=False):
        # 409, not 200-with-a-message: the page's post() helper only surfaces
        # HTTP errors, and a 200 made the button silently reload the page as
        # if the generation had been accepted.
        raise HTTPException(status_code=409,
                             detail="A digest generation is already running -- try again in a few minutes.")
    try:
        result = digest.generate(run_date=run_date and str(run_date))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    finally:
        _DIGEST_GENERATION_LOCK.release()
    return {"ok": True, "run_date": result["run_date"], "posts": result["posts"],
            "stories": result["stories"], "channels": result["channels"],
            "model": result["model"]}


@app.post("/api/digest/read")
def api_digest_read(payload: dict):
    """Mark every post in a day's digest as read: reading the summary is
    catching up on those posts."""
    run_date = (payload or {}).get("date")
    if run_date:
        if not _valid_run_date(str(run_date)):
            raise HTTPException(status_code=400, detail="date must be a real YYYY-MM-DD day")
        row = db.get_digest(str(run_date))
    else:
        row = db.latest_digest()
    if row is None:
        raise HTTPException(status_code=404, detail="no digest for that date")
    marked = db.mark_digest_posts_read(int(row["id"]))
    return {"ok": True, "marked": marked, "unread": db.unread_count()}


# ---------------------------------------------------------------- manage
@app.get("/manage", response_class=HTMLResponse)
def manage(request: Request, removed: str | None = None, posts: int = 0, freed: str = ""):
    # Folder NAMES for the Channels table: it listed slugs, which stop
    # matching what the sidebar shows as soon as a folder is renamed.
    names = {f["slug"]: f["name"] for f in db.list_folders()}
    return templates.TemplateResponse(
        request, "manage.html",
        _shell_context(
            feeds=db.get_connection().execute(
                "select * from feed_tokens where revoked = 0 order by created_at desc"
            ).fetchall(),
            channel_folders={c["handle"]: [names.get(s, s) for s in db.channel_folders(c["handle"])]
                             for c in db.list_channels()},
            # Set by the channel card's Remove button, which lands here.
            removed={"handle": removed, "posts": posts, "freed": freed} if removed else None,
            active={"view": "manage"},
        ),
    )


# ---------------------------------------------------------------- JSON API
@app.post("/api/read")
def api_read(payload: dict):
    post_id = payload.get("post_id")
    read = bool(payload.get("read", True))
    if not post_id:
        raise HTTPException(status_code=400, detail="post_id required")
    db.mark_read(int(post_id), read)
    return {"ok": True, "unread": db.unread_count()}


@app.get("/api/unread")
def api_unread():
    """Counts for every sidebar pill; the UI calls this after a read changes."""
    return db.unread_counts()


@app.post("/api/read-all")
def api_read_all(payload: dict):
    handle = payload.get("channel")
    if handle:
        n = db.mark_channel_read(handle)
    else:
        conn = db.get_connection()
        with db.transaction() as tx:
            tx.execute("update posts set read_at = ? where read_at is null", (db.utcnow(),))
        n = conn.total_changes
    return {"ok": True, "marked": n, "unread": db.unread_count()}


@app.post("/api/star")
def api_star(payload: dict):
    """Star a post. Channels are favorited instead, via /api/favorite."""
    post_id = payload.get("post_id")
    starred = bool(payload.get("starred", True))
    if not post_id:
        raise HTTPException(status_code=400, detail="post_id required")
    if not db.set_post_starred(int(post_id), starred):
        raise HTTPException(status_code=404, detail="post not found")
    return {"ok": True, "post_id": int(post_id), "starred": starred,
            "count": db.db_stats()["starred"]}


@app.post("/api/favorite")
def api_favorite(payload: dict):
    handle = payload.get("handle")
    favorite = bool(payload.get("favorite", True))
    if not handle:
        raise HTTPException(status_code=400, detail="handle required")
    db.set_favorite(handle, favorite)
    return {"ok": True, "handle": handle, "favorite": favorite}


# Matches worker.DEEP_BACKFILL_MAX_DAYS; not imported from there because the
# worker module pulls in Telethon, which the web tier must not load.
BACKFILL_MAX_DAYS = 3650


@app.post("/api/channels/backfill")
def api_backfill_channel(payload: dict):
    """Queue a deep backfill of a subscribed channel, past the 30-day default.

    Like the Add page this only queues: the worker owns the Telegram session.
    """
    handle = (payload.get("handle") or "").strip().lstrip("@").lower()
    if not db.get_channel(handle):
        raise HTTPException(status_code=404, detail="channel not found")
    try:
        days = int(payload.get("days"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="days must be a whole number") from None
    if not 1 <= days <= BACKFILL_MAX_DAYS:
        raise HTTPException(status_code=400,
                            detail=f"days must be between 1 and {BACKFILL_MAX_DAYS}")
    if not db.queue_backfill(handle, days):
        return {"ok": True, "queued": False,
                "message": f"A backfill of @{handle} is already in progress."}
    return {"ok": True, "queued": True,
            "message": f"Queued: @{handle} back to {days} days. "
                       "The worker starts within ~10 seconds."}


@app.post("/api/folders")
def api_folders(payload: dict):
    handle = payload.get("handle", "")
    db.set_channel_folders(handle, payload.get("folders", []))
    return {"ok": True, "folders": db.channel_folders(handle)}


@app.post("/api/channels/remove")
def api_remove_channel(payload: dict):
    """Delete a channel, its posts and its cached media and avatar.

    Web-side only, like everything here: the worker notices the row is gone
    within a few seconds (forget_removed) and stops following the channel.
    """
    from tgreader import media

    handle = (payload.get("handle") or "").strip()
    removed = db.remove_channel(handle)
    if not removed:
        raise HTTPException(status_code=404, detail="channel not found")
    freed = media.drop_channel_files(
        removed["handle"], removed["media_paths"], removed["avatar_path"])
    return {"ok": True, "handle": removed["handle"], "posts": removed["posts"],
            "freed": humanize_size(freed) or "0 B"}


# An icon is one emoji, but one emoji can be many code points: a country flag
# is 2, England's flag 7, a family with skin tones 11. 16 leaves room for all
# of those while still refusing a paragraph pasted into the icon box.
FOLDER_ICON_MAX = 16


def _folder_icon(payload: dict) -> str | None:
    icon = (payload.get("icon") or "").strip()
    if len(icon) > FOLDER_ICON_MAX:
        raise HTTPException(status_code=400,
                            detail=f"icon is too long ({FOLDER_ICON_MAX} characters max): use one emoji")
    return icon or None


@app.post("/api/folders/create")
def api_folder_create(payload: dict):
    """Create a folder by name; optionally put a channel in it straight away.

    The Settings forms posted to nowhere (no handler, no endpoint), so the only
    way a folder could exist was by approving a folder suggestion -- which the
    rules classifier almost never produced.
    """
    from tgreader.classify import _slugify

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="folder name required")
    slug = _slugify(payload.get("slug") or name)
    icon = _folder_icon(payload)
    existing = db.get_folder(slug)
    db.create_folder(
        slug, name,
        icon=icon or (existing["icon"] if existing else None),
        # New folders go to the end of the sidebar; re-creating keeps the slot.
        position=existing["position"] if existing else len(db.list_folders()),
    )
    handle = (payload.get("handle") or "").strip()
    if handle:
        db.set_channel_folders(handle, [*db.channel_folders(handle), slug])
    return {"ok": True, "slug": slug, "name": name}


@app.post("/api/folders/rename")
def api_folder_rename(payload: dict):
    """Rename a folder (and set or clear its icon); its slug and channels stay."""
    slug = (payload.get("slug") or "").strip()
    name = " ".join((payload.get("name") or "").split())
    if not name:
        raise HTTPException(status_code=400, detail="folder name required")
    if len(name) > 60:
        raise HTTPException(status_code=400, detail="folder name is too long (60 characters max)")
    if not db.get_folder(slug):
        raise HTTPException(status_code=404, detail="folder not found")
    if db.folder_name_taken(name, except_slug=slug):
        raise HTTPException(status_code=409, detail=f"A folder named “{name}” already exists.")
    icon = _folder_icon(payload)
    db.rename_folder(slug, name, icon)
    return {"ok": True, "slug": slug, "name": name, "icon": icon}


@app.post("/api/folders/delete")
def api_folder_delete(payload: dict):
    """Delete a folder. Channels in it are untouched; only the grouping goes."""
    slug = (payload.get("slug") or "").strip()
    if not db.get_folder(slug):
        raise HTTPException(status_code=404, detail="folder not found")
    db.delete_folder(slug)
    return {"ok": True}


@app.post("/api/tags/create")
def api_tag_create(payload: dict):
    from tgreader.classify import _slugify

    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="tag name required")
    slug = _slugify(payload.get("slug") or name)
    db.create_tag(slug, name)
    return {"ok": True, "slug": slug, "name": name}


@app.post("/api/tags/delete")
def api_tag_delete(payload: dict):
    slug = (payload.get("slug") or "").strip()
    db.delete_tag(slug)
    return {"ok": True}


@app.post("/api/tags")
def api_tags(payload: dict):
    """Add or remove one channel tag, creating the tag if needed."""
    handle = payload.get("handle", "")
    tag = (payload.get("tag") or "").strip()
    if not handle or not tag:
        raise HTTPException(status_code=400, detail="handle and tag required")
    if payload.get("remove"):
        db.remove_channel_tag(handle, tag)
    else:
        db.create_tag(tag, tag)
        db.add_channel_tag(handle, tag)
    return {"ok": True, "tags": [t["slug"] for t in db.channel_tags(handle)]}


@app.post("/api/suggest")
def api_suggest(payload: dict):
    """The 'Suggest classification' button. Writes suggestions, never taxonomy."""
    from tgreader import classify

    handle = payload.get("handle", "")
    if not db.get_channel(handle):
        raise HTTPException(status_code=404, detail="channel not found")
    from tgreader.llm import LLMError

    try:
        found = classify.run_for_channel(handle)
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=f"Classification model failed: {exc}") from exc
    return {
        "ok": True,
        "count": len(found),
        "suggestions": [
            {"kind": s.kind, "value": s.value, "label": s.label,
             "confidence": round(s.confidence, 3), "is_new_tag": s.is_new_tag,
             "reason": s.reason, "source": s.source}
            for s in found
        ],
        "pending": len(db.pending_suggestions(handle)),
    }


@app.post("/api/suggest/resolve")
def api_suggest_resolve(payload: dict):
    """Apply or dismiss a suggestion. Applying creates the tag/folder."""
    suggestion_id = payload.get("id")
    apply_it = bool(payload.get("apply"))
    if not suggestion_id:
        raise HTTPException(status_code=400, detail="id required")

    conn = db.get_connection()
    row = conn.execute(
        """
        select s.*, c.handle from classification_suggestions s
          join channels c on c.id = s.channel_id where s.id = ?
        """,
        (int(suggestion_id),),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="suggestion not found")

    if apply_it:
        evidence = {}
        try:
            evidence = json.loads(row["evidence"] or "{}")
        except json.JSONDecodeError:
            pass
        label = evidence.get("label") or row["value"]
        if row["kind"] == "tag":
            db.create_tag(row["value"], label)
            db.add_channel_tag(row["handle"], row["value"])
        else:
            db.create_folder(row["value"], label)
            current = db.channel_folders(row["handle"])
            db.set_channel_folders(row["handle"], [*current, row["value"]])

    db.resolve_suggestion(int(suggestion_id), applied=apply_it)
    return {"ok": True, "applied": apply_it}


@app.get("/api/posts")
def api_posts(limit: int = 30, offset: int = 0, folder: str | None = None,
              tag: str | None = None, channel: str | None = None,
              unread: int = 0, starred: int = 0):
    """Load more: the next page of the same feed scope.

    It used to ignore `channel` and `offset`, so Load more in a channel view
    appended the newest posts of every channel, from the top, again.
    """
    rows = db.recent_posts(limit=limit, offset=offset, folder_slug=folder, tag_slug=tag,
                           channel_handle=channel, unread_only=bool(unread),
                           starred_only=bool(starred))
    return JSONResponse(
        {"posts": [
            {
                "id": p["id"], "handle": p["handle"], "title": p["title"],
                "date": p["date"], "text": (p["text"] or "")[:400],
                "is_read": p["read_at"] is not None, "url": p["post_url"],
                "favorite": bool(p["favorite"]), "is_starred": bool(p["is_starred"]),
            }
            for p in (row_to_post(r) for r in rows)
        ]}
    )


@app.get("/api/status")
def api_status():
    return {"ok": True, **db.db_stats()}


# ---------------------------------------------------------------- static
# Browsers and iOS probe these root paths regardless of the <link> tags.
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def apple_touch_icon():
    return FileResponse(WEB_DIR / "static" / "apple-touch-icon.png", media_type="image/png")


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return FileResponse(WEB_DIR / "static" / "favicon-32.png", media_type="image/png")


app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")


# ---------------------------------------------------------------- serve
def serve() -> int:
    import uvicorn

    config = load_config()
    user, password = _expected_auth()
    is_loopback = config.bind in ("127.0.0.1", "localhost", "::1")

    if not is_loopback and not (user and password):
        print(
            f"Refusing to bind to {config.bind}:{config.port} -- that is a "
            "non-loopback address and no READER_WEB_USER / READER_WEB_PASSWORD "
            "is configured, so the reader would be open to anyone who can reach "
            "the port.\n"
            "Set both in .env, or bind 127.0.0.1 and use an SSH/Tailscale tunnel."
        )
        return 1

    print(f"tgreader on http://{config.bind}:{config.port}")
    print("auth: " + ("basic" if user else "DISABLED (loopback only)"))
    uvicorn.run(app, host=config.bind, port=config.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())