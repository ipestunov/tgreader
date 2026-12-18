# tgreader — self-hosted Telegram channel reader

Reads Telegram channels over **MTProto with a real user session** (Telethon,
not `t.me/s/` scraping), stores posts in **SQLite**, and serves a FastAPI +
Jinja web UI with folders, tags, feed/read modes, search, per-channel health
scoring, approval-gated classification suggestions and a daily digest page.

Single-user by design: one account, one database, one reader.

## Why a user session, not a bot token

A bot can only read channels where it is an admin — it cannot read arbitrary
public channels. A user session reads any public channel plus any private
channel the account belongs to, and exposes `views`, `forwards`, `edit_date`
and `grouped_id`, which is what the noise/dead scoring is built on.

**The session file is full account takeover.** It is `chmod 600`, lives
outside version control, and is never sent to any external service.

## Features

- **Feed and read modes** — dense reverse-chronological feed with unread
  markers, folder/tag scoping, search and infinite scroll; full-article read
  view with `j`/`k` navigation.
- **Per-channel health** — noise/dead scoring from post metadata
  (views, forwards, edit patterns).
- **Approval-gated classification** — the *Suggest classification* action
  proposes tags and folders from a channel's own recurring vocabulary.
  Nothing is applied until you approve each suggestion, and a dismissed
  suggestion is never re-proposed. Without an LLM key it falls back to
  pure vocabulary rules.
- **Daily digest** — `/digest` clusters the day's posts into stories: every
  post of a ♥ channel plus the standout posts of the rest. Generated in the
  web app, read in the web app — no push delivery. LLM clustering is
  optional; the digest renders without any key.
- **Mobile layout** — the UI collapses to a single-column reader with a
  swipe-open navigation drawer on small screens.
- **Flood-safe ingest** — every Telegram request goes through a rate
  limiter with jitter, and flood waits are persisted to disk so a restart
  cannot reset them.

Not implemented: RSS export, multi-user access.

## Screenshots

![Feed with folders and the reading pane](docs/screenshots/feed.png)

| Daily digest: one story, three channels | Channel health |
|---|---|
| ![Daily digest](docs/screenshots/digest.png) | ![Channel health](docs/screenshots/health.png) |

<img src="docs/screenshots/mobile-feed.png" alt="Mobile feed" width="300">

## Quickstart

Python 3.12+ (developed on 3.14).

```bash
git clone https://github.com/ipestunov/tgreader.git
cd tgreader
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env && chmod 600 .env
$EDITOR .env    # TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE,
                # READER_WEB_USER, READER_WEB_PASSWORD
```

Getting `api_id` / `api_hash`: sign in at <https://my.telegram.org> →
**API development tools** → **Create new application**. Takes about two
minutes.

```bash
.venv/bin/python -m tgreader.ingest.login    # one-time, needs a terminal
.venv/bin/python -m tgreader.cli init        # create reader.db, apply migrations
.venv/bin/python -m tgreader.cli serve       # web UI on READER_BIND:READER_PORT
```

In a second terminal, start the ingest worker, then add channels:

```bash
.venv/bin/python -m tgreader.ingest.worker
.venv/bin/python -m tgreader.cli add-channel @handle --backfill-days 30
```

The web app binds `READER_BIND:READER_PORT` (default `127.0.0.1:8120`) behind
HTTP Basic. **It refuses to start on a non-loopback bind without
`READER_WEB_USER` / `READER_WEB_PASSWORD`** — a reader that can see every
subscribed channel should not be reachable by anyone who can hit the port.
For remote access, keep the loopback bind and use an SSH or Tailscale tunnel.

### Running it as a service

On hosts without `systemd --user`, `scripts/run-service.sh` provides the same
supervision from cron:

```
@reboot      /path/to/tgreader/scripts/run-service.sh web|worker
*/5 * * * *  /path/to/tgreader/scripts/run-service.sh web|worker
```

The runner takes an `flock`, so a second instance is refused rather than
allowed to start — Telethon's session file is **not safe for concurrent
use**, and two clients on one session can raise `AuthKeyDuplicated` and
force a re-login on a real account. The worker restarts with a capped backoff
and stands down after repeated fast failures rather than hammering Telegram.
Logs go to `logs/` (override with `TGREADER_LOG_DIR`).

## Architecture

Two processes share one SQLite file (`reader.db`, WAL mode):

- **Worker** (`tgreader/ingest/worker.py`) — the only process that opens a
  Telegram client. Event handlers for new/edited messages plus a catch-up
  poller that fills gaps after restarts; drains the on-demand media queue.
- **Web** (`tgreader/web/app.py`) — read-mostly FastAPI app. It never opens a
  Telegram client: when the UI needs media, it enqueues a request and the
  worker fulfils it while the page polls.

| Page | What it does |
|---|---|
| `/` | Feed: dense reverse-chronological list, unread markers, folder/tag scoping, search, infinite scroll |
| `/read` | Jumps to the oldest unread post |
| `/read/<id>` | Read mode: full article, media, external links, `j`/`k` to navigate, `n` for next unread |
| `/channel/<handle>` | Star, folders, tags, health, and the *Suggest classification* action |
| `/health` | Noise/dead scores per channel |
| `/digest` | The day's digest with generate-now and mark-read actions |
| `/manage` | Channels, folders, tags |

## Optional LLM features

Classification suggestions and digest clustering call a chat-completions
endpoint (`OPENCODE_GO_API_KEY`, or `OPENROUTER_API_KEY` to switch the digest
model from `/digest/settings`). Both features degrade gracefully without a
key. When a key is set, only channel text you already receive leaves the
host — never credentials or the session.

## Environment notes

Python 3.14.7 / Telethon 1.45.0: `tgcrypto` has no cp314 wheel, so Telethon
runs pure-Python — crypto is slower but correct.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

Tests use temporary databases and never touch Telegram or a real `reader.db`.

## License

MIT — see [LICENSE](LICENSE).
