# daily-checkin v2 Zero-Downtime Cutover Runbook

This runbook documents how to promote the `refactor/v2` architecture from shadow validation to live production on **Mac**, **Windows**, and **Panel Host (`tencent-lh`)** without losing task state, balances, or cron cadence.

> **Safety Contract**: Every v2 feature defaults to legacy-compatible behavior (`DAILY_CHECKIN_SYNC_MODE=legacy_scp`, `DAILY_CHECKIN_PANEL_AUTHORITY=replica`, `DAILY_CHECKIN_CONCURRENCY=1`). Keep live cron/launchd schedules clean until each pre-flight check passes.

---

## 0. Pre-Flight Backups (Mac, Windows, Panel)

Take point-in-time SQLite `.backup()` snapshots before touching any code or env file:

```bash
# Panel host (tencent-lh)
sqlite3 /opt/daily-checkin/data/system.db ".backup '/opt/daily-checkin/data/system.db.pre-v2.bak'"
sqlite3 /opt/daily-checkin/data/dispatch.db ".backup '/opt/daily-checkin/data/dispatch.db.pre-v2.bak'"

# Mac node
sqlite3 ~/.hermes/checkin/system.db ".backup '$HOME/.hermes/checkin/system.db.pre-v2.bak'"
```

```powershell
# Windows node
python -c "import sqlite3, pathlib; p = pathlib.Path.home()/'.hermes/checkin/system.db'; s=sqlite3.connect(p); d=sqlite3.connect(str(p)+'.pre-v2.bak'); s.backup(d); d.close(); s.close()"
```

---

## Stage A: Code Rollout in Legacy-Compatible Mode

1. Fast-forward live checkouts on **Panel**, **Mac**, and **Windows** to the verified `refactor/v2` commit.
2. Verify dependencies and run `--doctor` + unit checks before enabling any v2 flags:
   ```bash
   python stealth_checkin_runner.py --doctor
   python -m pytest tests/test_phase0_hardening.py tests/test_phase1_architecture.py -q
   ```
3. Restart `daily-checkin-web` (panel) and `dispatch_agent` (Mac & Windows).
   - At this point DBs auto-migrate from `v10 -> v11` (`sites.node`, `outbox_events`, `sync_ingest_log`) with **zero behavioral change**.

---

## Stage B: Dual-Write Event Shadow Period (`DAILY_CHECKIN_SYNC_MODE=dual`)

Enable HTTP outbox event delivery alongside existing `scp` DB sync so every run/manual action exercises `/api/sync/events` without removing replica safety:

1. On **Mac** and **Windows** agent/runner env files:
   ```bash
   DAILY_CHECKIN_SYNC_MODE=dual
   DAILY_CHECKIN_NODE_NAME=mac   # 'win' on Windows
   ```
2. Restart both `dispatch_agent` processes and observe at least one manual click + scheduled run:
   - Check logs for `outbox sync ok pushed=... acked=...`.
   - Confirm panel SQLite receives events cleanly:
     ```bash
     sqlite3 /opt/daily-checkin/data/system.db \
       "SELECT node, kind, COUNT(*) FROM sync_ingest_log GROUP BY node, kind;"
     ```
   - Confirm node outbox drains to zero (`SELECT COUNT(*) FROM outbox_events WHERE acked_at IS NULL;` -> `0`).

---

## Stage C: Cutover to Single Authoritative Panel DB + Events Sync

1. Pause web triggers / cron briefly (~30 seconds) or pick an idle window outside `08:00-09:00`.
2. Copy current `mac` and `win` SQLite DBs to panel host temp dir (read-only inputs) and run the idempotent cutover & parity tool:
   ```bash
   python scripts/migrate-v2-single-db.py \
     --source mac=/tmp/v2-cutover/system-mac.db \
     --source win=/tmp/v2-cutover/system-win.db \
     --target /opt/daily-checkin/data/system.db \
     --dispatch-db /opt/daily-checkin/data/dispatch.db \
     --sync-dispatch-pins \
     --verify-parity
   ```
   - Must exit `0` with `"parity": { "ok": true, "mismatches": [] }`.
   - A backup is saved automatically at `/opt/daily-checkin/data/system.db.pre-v2-<timestamp>.bak`.
3. Update **Panel** (`tencent-lh`) environment and restart `daily-checkin-web`:
   ```bash
   DAILY_CHECKIN_PANEL_AUTHORITY=single_db
   ```
4. Update **Mac** and **Windows** node environments and restart agents:
   ```bash
   DAILY_CHECKIN_SYNC_MODE=events
   # Optional bounded tab concurrency for safe adapters (1..4):
   DAILY_CHECKIN_CONCURRENCY=2
   ```

---

## Post-Cutover Verification

1. Panel `GET /api/state` returns `"dispatch": { "authority": "single_db", ... }` and unified rows for both `mac` and `win` sites.
2. Trigger 1 test click (`manual` complete) and 1 single-site run (`POST /api/run`) from the Web UI; verify latency drops below 1s and panel state converges without `scp`.
3. Confirm `last-run.json` contains `"telemetry"` (`concurrency`, `parallel_sites`, `outbox_enqueued`, `sync_mode`).

---

## Instant Rollback

If any unexpected issue arises after Stage C:
1. Revert env flags:
   - Panel: remove `DAILY_CHECKIN_PANEL_AUTHORITY=single_db` (defaults back to `replica`).
   - Nodes: set `DAILY_CHECKIN_SYNC_MODE=legacy_scp` (and `DAILY_CHECKIN_CONCURRENCY=1`).
2. Restore pre-cutover DB if needed from `.pre-v2.bak` and restart services.
