#!/usr/bin/env bash
# Single-instance service runner for tgreader.
#
#   scripts/run-service.sh web|worker
#
# Why this exists instead of a bare cron line:
#
# 1. SINGLE INSTANCE. Telethon's session file is not safe for concurrent use.
#    Two clients on one session can raise AuthKeyDuplicated and invalidate the
#    session, forcing a re-login on a real Telegram account. `flock -n` makes a
#    second start exit immediately instead.
#
# 2. BOUNDED RESTART. A crash loop that reconnects every few seconds looks like
#    abuse to Telegram. The worker restarts with a capped backoff (30s rising to
#    5min) and gives up after a run of fast failures rather than hammering.
#
# 3. LOGGING. All output goes to a file, so nothing depends on a terminal.
#
# On hosts without systemd --user, supervision is cron + this script.

set -uo pipefail

# Cron runs with a minimal environment. Set a known PATH so the coreutils this
# script calls (flock, date, mkdir, sleep) resolve regardless of what the
# invoking environment provides.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# Python block-buffers stdout when it is a file, so the worker's prints sat in
# a 8 KiB buffer and never reached the log: a failing avatar step printed
# "photo has no file_reference" every 10 minutes for hours, and the log showed
# nothing after startup. Unbuffered output makes the log reflect what ran.
export PYTHONUNBUFFERED=1

SERVICE="${1:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${TGREADER_LOG_DIR:-${ROOT}/logs}"
LOCK_DIR="${ROOT}/.locks"
PY="${ROOT}/.venv/bin/python"

# Consecutive fast failures before the worker stands down. Prevents an
# unattended login storm against a real account.
MAX_FAST_FAILURES="${TGREADER_MAX_FAST_FAILURES:-5}"
FAST_FAIL_SECONDS=20

case "$SERVICE" in
  web)    MODULE="tgreader.web.app" ;;
  worker) MODULE="tgreader.ingest.worker" ;;
  *) echo "usage: $0 web|worker" >&2; exit 2 ;;
esac

mkdir -p "$LOG_DIR" "$LOCK_DIR"
LOG="${LOG_DIR}/tgreader-${SERVICE}.log"
LOCK="${LOCK_DIR}/${SERVICE}.lock"

log() { printf '%s [%s] %s\n' "$(date -Is)" "$SERVICE" "$*" >> "$LOG"; }

if [ ! -x "$PY" ]; then
  log "FATAL: interpreter not found at $PY"
  exit 1
fi

# ---- single instance -------------------------------------------------------
# FD 9 is held for the lifetime of this process, so the lock is released
# automatically if the process dies for any reason, including SIGKILL.
exec 9>"$LOCK"
if ! flock -n 9; then
  log "already running (lock held) -- refusing to start a second instance"
  exit 0
fi

cd "$ROOT" || { log "FATAL: cannot cd to $ROOT"; exit 1; }

# ---- web: no restart loop --------------------------------------------------
# A web crash should be visible rather than silently restarted forever; there
# is no other supervisor on a cron-driven host either.
if [ "$SERVICE" = "web" ]; then
  log "starting ${MODULE} (pid $$)"
  "$PY" -m "$MODULE" >> "$LOG" 2>&1
  code=$?
  log "exited with code ${code}"
  exit "$code"
fi

# ---- worker: bounded restart ----------------------------------------------
fast_failures=0
while true; do
  log "starting ${MODULE} (pid $$)"
  started_at=$(date +%s)
  "$PY" -m "$MODULE" >> "$LOG" 2>&1
  code=$?
  ran_for=$(( $(date +%s) - started_at ))
  log "exited with code ${code} after ${ran_for}s"

  # A stopped-by-design exit (no channels configured, missing creds) must not
  # be retried -- retrying cannot fix it and only spams the log.
  if [ "$code" -eq 1 ]; then
    log "exit 1 is a configuration problem, not a crash -- standing down"
    exit 1
  fi

  if [ "$ran_for" -lt "$FAST_FAIL_SECONDS" ]; then
    fast_failures=$((fast_failures + 1))
  else
    fast_failures=0
  fi

  if [ "$fast_failures" -ge "$MAX_FAST_FAILURES" ]; then
    log "STANDING DOWN after ${fast_failures} fast failures -- needs a human."
    log "Check the log above; a repeated auth error may need a fresh login."
    exit 1
  fi

  # Capped backoff: 30s, 60s, 90s ... capped at 300s.
  delay=$(( fast_failures * 30 ))
  [ "$delay" -lt 30 ] && delay=30
  [ "$delay" -gt 300 ] && delay=300
  log "restarting in ${delay}s"
  sleep "$delay"
done
