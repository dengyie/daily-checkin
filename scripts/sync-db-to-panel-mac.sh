#!/bin/zsh
# Atomic authoritative-DB sync executor-node -> panel replica.
#
# Why the dance: scp writes the destination file non-atomically (truncate +
# rewrite), so a panel reader could observe a torn database mid-transfer.
# We instead upload to a temp name and `mv` it into place, which is atomic
# on the same filesystem. WAL is checkpointed first so the single .db file
# is self-contained.
#
# Per-node targets (multi-node, 2026-11-06): every executor node syncs its
# OWN DB to its own replica path on the panel host, so nodes never clobber
# each other. Defaults keep the legacy Mac behaviour byte-for-byte.
#   DAILY_CHECKIN_DB                    local authoritative DB (required)
#   DAILY_CHECKIN_SYNC_SSH_ALIAS        ssh alias of the panel host (default tencent-vps;
#                                       tencent-lh = same host short alias)
#   DAILY_CHECKIN_SYNC_REMOTE_PATH      replica path on the panel host
#                                       (default /opt/daily-checkin/data/system.db;
#                                        e.g. Windows node -> system-win.db)
#
# Best-effort by contract: callers (daily batch, dispatch agent) treat a
# failure as non-fatal — the panel just shows stale state until the next sync.
set -uo pipefail

export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

DB="${DAILY_CHECKIN_DB:-}"
SSH_ALIAS="${DAILY_CHECKIN_SYNC_SSH_ALIAS:-tencent-vps}"
REMOTE_PATH="${DAILY_CHECKIN_SYNC_REMOTE_PATH:-/opt/daily-checkin/data/system.db}"
# POSIX dirname, not zsh's `${path}` + history-modifier syntax: the shebang
# only governs direct execution — `bash script.sh` (e.g. an operator one-liner
# sourcing env.sh) would die with "h: unbound variable" under `set -u`
# (2026-11-13).
REMOTE_DIR="$(dirname "$REMOTE_PATH")"
REMOTE_TMP="${REMOTE_DIR}/.system.db.incoming.$$"

if [[ -z "$DB" || ! -f "$DB" ]]; then
  echo "sync-db-to-panel-mac: DAILY_CHECKIN_DB not set or missing, skip" >&2
  exit 0
fi

# Interactive shells sometimes invoke sync-db-to-panel-mac.sh after exporting
# DAILY_CHECKIN_DB without sourcing staging env.sh first; hydrate unset mode
# flags so single_db / events guards still hold.
ENV_FILE="${DAILY_CHECKIN_ENV_FILE:-$HOME/daily-checkin-staging/env.sh}"
if [[ -z "${DAILY_CHECKIN_SYNC_MODE:-}" && -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

SYNC_MODE_NORM="$(printf '%s' "${DAILY_CHECKIN_SYNC_MODE:-legacy_scp}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
PANEL_AUTH_NORM="$(printf '%s' "${DAILY_CHECKIN_PANEL_AUTHORITY:-replica}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"

# In v2 events mode, sync incrementally via HTTP outbox + delta pull and never
# overwrite the single authoritative panel DB with scp.
if [[ "$SYNC_MODE_NORM" == "events" ]]; then
  SCRIPT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
  REPO_ROOT="${DAILY_CHECKIN_ROOT:-$SCRIPT_ROOT}"
  cd "$REPO_ROOT" || exit 1
  SYNC_PY="${DAILY_CHECKIN_PYTHON:-python3}"
  if [[ -n "$REPO_ROOT" && -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    SYNC_PY="${REPO_ROOT}/.venv/bin/python"
  fi
  "$SYNC_PY" -m checkin_core.sync_protocol
  exit $?
fi

if [[ "$PANEL_AUTH_NORM" == "single_db" ]]; then
  echo "sync-db-to-panel-mac: refusing legacy scp overwrite when DAILY_CHECKIN_PANEL_AUTHORITY=single_db" >&2
  exit 2
fi

# Flush WAL into the main DB and build a consistent online backup snapshot so
# scp never copies live writer state.
sqlite3 "$DB" "PRAGMA wal_checkpoint(TRUNCATE);" 2>/dev/null || true
LOCAL_SNAP="$(mktemp "${TMPDIR:-/tmp}/sync-panel-snap.XXXXXX")"
trap 'rm -f "$LOCAL_SNAP"' EXIT

PY_BIN="${DAILY_CHECKIN_PYTHON:-python3}"
if [[ -n "${DAILY_CHECKIN_ROOT:-}" && -x "${DAILY_CHECKIN_ROOT}/.venv/bin/python" ]]; then
  PY_BIN="${DAILY_CHECKIN_ROOT}/.venv/bin/python"
fi
if ! command -v "$PY_BIN" >/dev/null 2>&1; then
  echo "sync-db-to-panel-mac: python binary missing ($PY_BIN), refusing raw WAL copy" >&2
  exit 1
fi
if ! SYNC_SRC="$DB" SYNC_DST="$LOCAL_SNAP" "$PY_BIN" -c '
import os, sqlite3
src = sqlite3.connect(os.environ["SYNC_SRC"], timeout=10)
dst = sqlite3.connect(os.environ["SYNC_DST"])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
' 2>/dev/null; then
  echo "sync-db-to-panel-mac: sqlite online backup failed, refusing raw WAL copy" >&2
  exit 1
fi

scp -q -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no \
  "$LOCAL_SNAP" "${SSH_ALIAS}:${REMOTE_TMP}" 2>/dev/null || { echo "sync-db-to-panel-mac: scp failed" >&2; exit 1; }

# Atomic swap on the remote side. system.db-wal/-shm are intentionally left
# alone: short-lived panel readers recreate them; the panel no longer writes
# pending-task rows (snapshot materialize=False), so no stale WAL frames can
# be replayed onto the replaced file.
ssh -q -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no "$SSH_ALIAS" \
  "mv ${REMOTE_TMP} ${REMOTE_PATH}" 2>/dev/null \
  || {
    ssh -q -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no "$SSH_ALIAS" \
      "rm -f ${REMOTE_TMP}" 2>/dev/null || true
    echo "sync-db-to-panel-mac: remote mv failed" >&2
    exit 1
  }

exit 0
