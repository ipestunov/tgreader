# CLAUDE.md

Guidance for Claude Code when working in this repository. The README covers setup, features and the web UI pages; this file covers what you need to change code safely.

## What this is

`tgreader` is a self-hosted Telegram channel reader. It reads channels over **MTProto with a real user session** (Telethon), stores posts in **SQLite**, and serves a FastAPI + Jinja web UI with folders, tags, feed/read modes, search, per-channel health scores and approval-gated auto-classification.

Paths in `scripts/run-service.sh` default to the checkout directory and can be overridden with environment variables, so the repo runs from any clone. The production instance keeps its `.venv`, `.env`, session and `reader.db` outside version control; a fresh development checkout has none of them.

## Commands

Dependencies live in `requirements.txt` (runtime) and `requirements-dev.txt` (adds `pytest`, `pytest-asyncio`, `httpx` for `TestClient`). Target Python is 3.14.

```bash
python -m pytest tests/ -q                      # full suite
python -m pytest tests/test_web.py -q -k feed   # one file / one test
python -m tgreader.cli init                     # create reader.db, apply migrations
python -m tgreader.cli serve                    # web UI (READER_BIND:READER_PORT)
python -m tgreader.cli add-channel @handle --backfill-days 30
python -m tgreader.cli backfill|list|stats|catchup|stats-rollup
python -m tgreader.ingest.worker                # live ingest worker
python -m tgreader.ingest.login                 # one-time interactive login
```

Tests never touch Telegram or the real `reader.db`; they use `tmp_path` databases. Commands that need the session (`add-channel`, `backfill`, `catchup`, the worker, `spike/` scripts) hit a real account; don't run them unless asked.

## Architecture

Two processes share one SQLite file (`reader.db`, WAL mode):

- **Worker** (`tgreader/ingest/worker.py`): the only process that opens a Telegram client. It combines event handlers (NewMessage/MessageEdited) with a catch-up poller every 10 min that fills gaps after restarts or missed pushes. It also drains `media_queue` every ~8s (`ingest/fetch_media.py`).
- **Web** (`tgreader/web/app.py`): read-mostly. **It must never open a Telegram client.** When the UI needs something from Telegram, such as media, it enqueues a row (`media.enqueue`) and the worker fulfils it while the page polls.

Module map:

| Module | Role |
|---|---|
| `db.py` | **All SQL lives here.** Thread-local connections, `apply_migrations`, idempotent upserts keyed on `(channel_id, msg_id)` |
| `config.py` | Hand-rolled `.env` parser; real env vars (`TELEGRAM_*`, `READER_*`, `DATABASE_URL`) override the file |
| `ingest/extract.py` | Telethon `Message` → posts row dict; promo-link filter; dupe fingerprints |
| `ingest/ratelimit.py` | `RateLimiter` (2s + jitter) and `FloodWaitLedger` persisted to `.flood_ledger.json` |
| `ingest/backfill_entities.py`, `render_html.py` | Re-derive entities/HTML for existing rows |
| `media.py` | On-disk media/avatar cache under `cache/`, queue claim/complete/fail, eviction |
| `sanitize.py` | `nh3`-based HTML sanitizing for anything rendered from Telegram |
| `search.py` | Stemming (`stem_text`) and search |
| `stats.py` | Noise/dead scoring and health rollup |
| `classify.py` | Tag/folder suggestions from per-channel vocabulary (document frequency), with boilerplate/footer stripping |
| `diagnostics.py` | Data for the diagnostics tab |
| `scripts/run-service.sh` | flock'd single-instance runner with capped backoff, driven by cron |
| `scripts/run-maintenance.py`, `scripts/rebuild-html.py` | Periodic/one-off maintenance |
| `spike/001-mtproto-read/` | Phase 0 preflight and gate probes (historical, real-account) |

## Invariants: do not break these

- **One Telegram client per session.** Telethon session files aren't safe for concurrent use; two clients raise `AuthKeyDuplicated` and can force a re-login on a real account. Don't add Telegram calls to the web tier, and don't start the worker or web service as an ad-hoc background process from an agent session. Supervision is `run-service.sh` + cron.
- **Flood safety.** Every Telegram request that could be repeated goes through `RateLimiter.wait()` and respects the `FloodWaitLedger`. Never reset or bypass the ledger. Crash loops must back off rather than reconnect quickly.
- **Writes are idempotent.** Use the `db.upsert_*` helpers; replayed events, edits and backfill overlap must converge. Don't write SQL outside `db.py`.
- **Migrations run on every boot** (`apply_migrations` runs `executescript` on every `migrations/*.sql` in order), so every statement must be safely re-runnable (`create ... if not exists`, guarded updates). Add new migrations as `NNN_name.sql`; never edit applied ones in ways that change their effect. `tests/test_migrations.py` parse-tests them.
- **Timestamps** are ISO-8601 UTC strings without microseconds (`db.utcnow()`), so lexical order is chronological order.
- **Sanitize** any Telegram-sourced HTML via `sanitize.py` before rendering.
- **Classification never auto-applies.** Suggestions are saved as pending; the user approves each one, and dismissed ones are never re-proposed.
- **The web app refuses non-loopback binds without `READER_WEB_USER`/`READER_WEB_PASSWORD`** (HTTP Basic). Keep that guard.

## Secrets and privacy

- `.env`, `*.session*`, `reader.db*`, `cache/`, `.flood_ledger.json` and `spike/*/out/` are gitignored, and must stay that way. The session file amounts to full account takeover.
- The repo is public-facing. Don't commit real channel handles the user reads. Use placeholders like `example_channel` in code, comments, tests and docs (see recent commits). `TGREADER_TEST_CHANNELS` in `.env.example` stays empty.
- Never log or echo `TELEGRAM_PHONE` or credentials.

## Conventions

- Comments explain *why*, often recording a past bug or measurement. Match that density and tone; don't strip existing rationale comments.
- Modules that run as scripts do `sys.path.insert(0, <project root>)` before importing `tgreader`, with `# noqa: E402`. Keep that pattern for new entry points.
- Keep the dependency surface small: the host has little disk and RAM, which is why `.env` parsing is hand-rolled. Ask before adding a dependency.
- Tests: shared fixtures are in `tests/conftest.py` (`client`, `auth`, `seed`). The web `client` fixture deliberately shares one connection with `check_same_thread=False` and monkeypatches `db.get_connection`. Reuse it rather than copying it.
- Web templates: `tgreader/web/templates/`, with partials prefixed `_`. Static assets are in `tgreader/web/static/`.
