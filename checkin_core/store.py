"""SQLite authority for daily-checkin tasks, sites, runs, jobs and credential refs."""
from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence


def obsidian_vault_root() -> Path:
    env_vault = os.environ.get("OBSIDIAN_VAULT_ROOT")
    if env_vault:
        return Path(env_vault).resolve()
    return (
        Path.home()
        / "Library"
        / "Mobile Documents"
        / "iCloud~md~obsidian"
        / "Documents"
        / "obsidian-note"
    ).resolve()


def obsidian_daily_task_path(day: str) -> Path:
    return (obsidian_vault_root() / "Note" / "Task" / "daily" / f"{day} 每日任务.md").resolve()


def default_db_path() -> Path:
    env_db = os.environ.get("DAILY_CHECKIN_DB")
    if env_db:
        return Path(env_db)
    staging_db = Path.home() / "daily-checkin-staging" / "data" / "system.db"
    if staging_db.exists():
        return staging_db
    return Path.home() / ".hermes" / "checkin" / "system.db"


def build_run_item_payload(result: Any) -> dict[str, Any]:
    """Normalize a CheckinResult or dict into the run_items + evidence_json payload."""
    raw = asdict(result) if is_dataclass(result) else dict(result)
    evidence = {
        k: raw.get(k)
        for k in (
            "action",
            "confirmation",
            "identity",
            "pre_state",
            "post_state",
            "transition",
            "attribution",
            "business_status",
            "business_reason",
            "projection_status",
            "projection_reason",
            "balance",
        )
    }
    if not evidence.get("attribution"):
        evidence["attribution"] = "legacy_unknown"
    return {
        "site_name": str(raw.get("site_name") or raw.get("site") or ""),
        "status": str(raw.get("status") or "FAIL"),
        "stage": str(raw.get("stage") or ""),
        "reason": str(raw.get("reason") or ""),
        "provider": str(raw.get("provider") or ""),
        "latency_ms": int(raw.get("latency_ms") or 0),
        "evidence_json": json.dumps(evidence, ensure_ascii=False),
    }


DEFAULT_DB = default_db_path()
SCHEMA_VERSION = 11
logger = logging.getLogger("checkin.store")

_MIGRATED_DB_KEYS: set[tuple[str, int, int, int]] = set()
_MIGRATE_LOCK = threading.Lock()
_MAX_MIGRATED_CACHE = 512
_EXPORT_OMITTED_CONFIG_KEYS: frozenset[str] = frozenset({
    "tg_bot_token",
    "ai_inspector_api_key",
    "ai_inspector_fallback_api_key",
    "vision_api_key",
    "ai_inspector_channels",
})

DEFAULT_SYSTEM_CONFIGS: dict[str, str] = {
    "schedule_cron_time": "08:10",
    "batch_timeout_s": "7200",
    "site_timeout_s": "60",
    "cf_wait_s": "80",
    "captcha_wait_s": "40",
    "sso_timeout_s": "45",
    "connect_retries": "3",
    "tg_notify_enabled": "true",
    "tg_bot_token": "",
    "tg_chat_id": "",
    "tg_notify_policy": "all",
    "ai_inspector_enabled": "false",
    "ai_inspector_base_url": "",
    "ai_inspector_api_key": "",
    "ai_inspector_model": "gpt-4o-mini",
    "ai_inspector_policy": "on_failure",
    "ai_inspector_fallback_enabled": "false",
    "ai_inspector_fallback_base_url": "",
    "ai_inspector_fallback_api_key": "",
    "ai_inspector_fallback_model": "gpt-4o-mini",
    "ai_inspector_channels": "[]",
    "ai_auto_retry_enabled": "true",
    "ai_auto_retry_max": "3",
}



# Same join as tasks(), used to read OTHER executor nodes' replica DBs on the
# panel host in strict read-only mode. `immutable=1` is deliberate: the panel
# never writes replicas, node agents replace them via atomic `mv`, so an
# immutable reader either sees the whole old file or the whole new one — and
# it must not create -shm/-wal next to a replica the node will overwrite.
_TASKS_SQL = """SELECT s.id site_id,s.name,s.url,s.provider,s.enabled,s.credential_ref,
                       COALESCE(s.node,'') site_node,
                       COALESCE(s.checkin_mode,'auto') checkin_mode,
                       COALESCE(s.tags,'') tags,
                       s.last_balance,
                       COALESCE(s.last_balance_text,'') last_balance_text,
                       COALESCE(s.last_balance_currency,'USD') last_balance_currency,
                       COALESCE(s.last_reward_text,'') last_reward_text,
                       COALESCE(s.balance_updated_at,'') balance_updated_at,
                       s.created_at site_created_at,
                       t.day,t.status,t.source,t.obsidian_path,t.last_reason,
                       CASE WHEN t.last_reward_text<>'' THEN t.last_reward_text
                            ELSE s.last_reward_text END task_reward_text,
                       t.updated_at
                       ,COALESCE(h.status,'active') site_health_status
                       ,COALESCE(h.failures,0) site_health_failures
                       ,COALESCE(h.last_reason,'') site_health_reason
                FROM daily_tasks t JOIN sites s ON s.id=t.site_id
                LEFT JOIN site_health h ON h.site_id=s.id
                WHERE t.day=? AND s.enabled=1 ORDER BY s.id"""


def _ro_sqlite_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def read_only_tasks(db_path: str | Path, day: str) -> list[dict[str, Any]]:
    """Read a node replica's task rows without touching the file (no WAL/shm)."""
    path = Path(db_path)
    if not path.exists():
        return []
    uri = _ro_sqlite_uri(path)
    db = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        rows = db.execute(_TASKS_SQL, (day,)).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error as exc:
        logger.warning("read_only_tasks failed for %s: %s", path, exc)
        return []  # replica mid-replacement or unreadable: skip, stay empty
    finally:
        # sqlite3 的 `with` 只提交/回滚，从不 close。Windows 上一个未 close 的
        # ro 连接会让文件句柄滞留到 GC，副本/测试 teardown 即撞 WinError 32。
        db.close()


def read_only_balance_history(
    db_path: str | Path, site_name: str, limit: int = 30
) -> list[dict[str, Any]]:
    """Read balance history for a site from a node replica without creating WAL/shm."""
    path = Path(db_path)
    if not path.exists():
        return []
    try:
        safe_limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        safe_limit = 30
    uri = _ro_sqlite_uri(path)
    db = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        site = db.execute("SELECT id FROM sites WHERE name=?", (site_name,)).fetchone()
        if not site:
            return []
        rows = db.execute(
            """SELECT id, site_id, day, amount, raw_text, currency, source,
                      reward_amount, reward_text, created_at
               FROM account_balances
               WHERE site_id=?
               ORDER BY day DESC, id DESC
               LIMIT ?""",
            (site[0], safe_limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error as exc:
        logger.warning("read_only_balance_history failed for %s: %s", path, exc)
        return []
    finally:
        db.close()


class SystemStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.migrate()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def connect(self, *, immediate: bool = False):
        if immediate:
            db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        else:
            db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        committed = False
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA foreign_keys=ON")
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if immediate:
                db.execute("COMMIT")
            else:
                db.commit()
            committed = True
        finally:
            if not committed and getattr(db, "in_transaction", False):
                try:
                    if immediate:
                        db.execute("ROLLBACK")
                    else:
                        db.rollback()
                except Exception:
                    logger.warning("rollback failed", exc_info=True)
            db.close()

    def migrate(self) -> None:
        resolved = str(self.path.resolve())
        try:
            st = os.stat(resolved)
        except OSError:
            st = None
        if st is not None and st.st_size > 0:
            birthtime_ns = getattr(st, "st_birthtime_ns", None)
            cache_key = (resolved, int(st.st_dev), int(st.st_ino), int(birthtime_ns or 0))
            with _MIGRATE_LOCK:
                hit = cache_key in _MIGRATED_DB_KEYS
            if hit:
                if birthtime_ns is not None:
                    return
                try:
                    ro = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)
                    try:
                        ver_row = ro.execute(
                            "SELECT value FROM meta WHERE key='schema_version'"
                        ).fetchone()
                        if ver_row is not None and int(ver_row[0]) >= SCHEMA_VERSION:
                            return
                    finally:
                        ro.close()
                except Exception:
                    pass
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sites(
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    url TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT 'legacy_browser',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    credential_ref TEXT,
                    checkin_mode TEXT NOT NULL DEFAULT 'auto',
                    tags TEXT NOT NULL DEFAULT '',
                    last_balance REAL,
                    last_balance_text TEXT NOT NULL DEFAULT '',
                    last_balance_currency TEXT NOT NULL DEFAULT 'USD',
                    last_reward_text TEXT NOT NULL DEFAULT '',
                    balance_updated_at TEXT NOT NULL DEFAULT '',
                    node TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily_tasks(
                    day TEXT NOT NULL,
                    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source TEXT NOT NULL DEFAULT 'system',
                    obsidian_path TEXT,
                    obsidian_name TEXT,
                    last_reason TEXT NOT NULL DEFAULT '',
                    last_reward_text TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(day, site_id)
                );
                CREATE TABLE IF NOT EXISTS site_health(
                    site_id INTEGER PRIMARY KEY REFERENCES sites(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'active',
                    failures INTEGER NOT NULL DEFAULT 0,
                    last_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs(
                    id INTEGER PRIMARY KEY,
                    day TEXT NOT NULL,
                    source TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    exit_code INTEGER,
                    reason TEXT NOT NULL DEFAULT '',
                    cdp_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS run_items(
                    id INTEGER PRIMARY KEY,
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    site_id INTEGER REFERENCES sites(id),
                    site_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    evidence_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs(
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL,
                    site_names_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    exit_code INTEGER,
                    message TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS credentials(
                    ref TEXT PRIMARY KEY,
                    site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS system_config(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ai_inspections(
                    id INTEGER PRIMARY KEY,
                    day TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'cron',
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    latency_ms INTEGER DEFAULT 0,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    structured_json TEXT NOT NULL DEFAULT '{}',
                    remediation_log TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_balances(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site_id INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
                    day TEXT NOT NULL,
                    amount REAL,
                    raw_text TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'USD',
                    source TEXT NOT NULL DEFAULT 'api',
                    reward_amount REAL,
                    reward_text TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(site_id, day)
                );
                CREATE TABLE IF NOT EXISTS deleted_sites (
                    name TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'user_delete'
                );
                CREATE TABLE IF NOT EXISTS outbox_events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    node TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    acked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sync_ingest_log(
                    event_id TEXT PRIMARY KEY,
                    node TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_day_status ON daily_tasks(day,status);
                CREATE INDEX IF NOT EXISTS idx_tasks_site ON daily_tasks(site_id);
                CREATE INDEX IF NOT EXISTS idx_outbox_unacked ON outbox_events(acked_at,seq);
                CREATE INDEX IF NOT EXISTS idx_items_run ON run_items(run_id);
                CREATE INDEX IF NOT EXISTS idx_items_site ON run_items(site_id);
                CREATE INDEX IF NOT EXISTS idx_creds_site ON credentials(site_id);
                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status,id);
                CREATE INDEX IF NOT EXISTS idx_ai_inspections_day ON ai_inspections(day);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_balances_site_day ON account_balances(site_id,day);
                """
            )
            # Version-gated schema migration: CREATE TABLE IF NOT EXISTS is a
            # no-op on existing DBs, so columns added to the DDL after a DB was
            # created must be added explicitly here. Each migration below runs
            # only once, when the stored schema_version is older than the step.
            row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            stored_version = int(row[0]) if row else 0
            if stored_version < SCHEMA_VERSION:
                if stored_version < 2:
                    # v1 -> v2: sites gained the credential_ref column.
                    SystemStore._migrate_column(db, "sites", "credential_ref", "TEXT")
                if stored_version < 3:
                    # v2 -> v3: site_health + credentials tables are created by
                    # the CREATE TABLE IF NOT EXISTS block above; no ALTERs needed.
                    pass
                if stored_version < 4:
                    # v3 -> v4: checkin_mode and tags on sites table.
                    SystemStore._migrate_column(db, "sites", "checkin_mode", "TEXT NOT NULL DEFAULT 'auto'")
                    SystemStore._migrate_column(db, "sites", "tags", "TEXT NOT NULL DEFAULT ''")
                if stored_version < 5:
                    # v4 -> v5: system_config table for dynamic scheduler & notify configuration.
                    pass
                if stored_version < 6:
                    # v5 -> v6: ai_inspections table for post-checkin AI inspection & auto-remediation.
                    pass
                if stored_version < 7:
                    # v6 -> v7: sites balance snapshot columns + account_balances table
                    SystemStore._migrate_column(db, "sites", "last_balance", "REAL")
                    SystemStore._migrate_column(db, "sites", "last_balance_text", "TEXT NOT NULL DEFAULT ''")
                    SystemStore._migrate_column(db, "sites", "balance_updated_at", "TEXT NOT NULL DEFAULT ''")
                if stored_version < 8:
                    # v7 -> v8: sites last_balance_currency column
                    SystemStore._migrate_column(db, "sites", "last_balance_currency", "TEXT NOT NULL DEFAULT 'USD'")
                if stored_version < 9:
                    # v8 -> v9: sites last_reward_text, daily_tasks last_reward_text, account_balances reward fields
                    SystemStore._migrate_column(db, "sites", "last_reward_text", "TEXT NOT NULL DEFAULT ''")
                    SystemStore._migrate_column(db, "daily_tasks", "last_reward_text", "TEXT NOT NULL DEFAULT ''")
                    SystemStore._migrate_column(db, "account_balances", "reward_amount", "REAL")
                    SystemStore._migrate_column(db, "account_balances", "reward_text", "TEXT NOT NULL DEFAULT ''")
                if stored_version < 10:
                    # v9 -> v10: deleted_sites tombstone table to prevent resurrected deleted sites
                    db.execute(
                        """CREATE TABLE IF NOT EXISTS deleted_sites (
                               name TEXT PRIMARY KEY,
                               deleted_at TEXT NOT NULL,
                               reason TEXT NOT NULL DEFAULT 'user_delete'
                           )"""
                    )
                if stored_version < 11:
                    # v10 -> v11: single authoritative DB + event outbox + ingest dedup log
                    SystemStore._migrate_column(db, "sites", "node", "TEXT NOT NULL DEFAULT ''")
                    db.execute(
                        """CREATE TABLE IF NOT EXISTS outbox_events(
                               seq INTEGER PRIMARY KEY AUTOINCREMENT,
                               event_id TEXT NOT NULL UNIQUE,
                               node TEXT NOT NULL DEFAULT '',
                               kind TEXT NOT NULL,
                               payload_json TEXT NOT NULL,
                               created_at TEXT NOT NULL,
                               acked_at TEXT
                           )"""
                    )
                    db.execute(
                        """CREATE TABLE IF NOT EXISTS sync_ingest_log(
                               event_id TEXT PRIMARY KEY,
                               node TEXT NOT NULL,
                               kind TEXT NOT NULL,
                               applied_at TEXT NOT NULL
                           )"""
                    )
                    db.execute("CREATE INDEX IF NOT EXISTS idx_sites_node ON sites(node)")
                    db.execute("CREATE INDEX IF NOT EXISTS idx_outbox_unacked ON outbox_events(acked_at,seq)")
                db.execute(
                    "INSERT INTO meta(key,value) VALUES('schema_version',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )
        try:
            st_after = os.stat(resolved)
            birthtime_after = getattr(st_after, "st_birthtime_ns", None)
            key_after = (
                resolved,
                int(st_after.st_dev),
                int(st_after.st_ino),
                int(birthtime_after or 0),
            )
            with _MIGRATE_LOCK:
                if len(_MIGRATED_DB_KEYS) >= _MAX_MIGRATED_CACHE:
                    _MIGRATED_DB_KEYS.clear()
                _MIGRATED_DB_KEYS.add(key_after)
        except OSError:
            pass

    @staticmethod
    def _migrate_column(db, table: str, col_name: str, col_def: str) -> None:
        """Add column to table if it doesn't exist. Safe to call repeatedly."""
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        if col_name not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
            logger.info("migrate: added column %s.%s", table, col_name)

    @staticmethod
    def now() -> str:
        return datetime.now().isoformat(timespec="seconds")

    def upsert_site(
        self, name: str, url: str = "", provider: str = "legacy_browser", *, node: str = ""
    ) -> int:
        now = self.now()
        clean_node = str(node or "").strip()
        with self.connect() as db:
            db.execute("DELETE FROM deleted_sites WHERE name=?", (name,))
            db.execute(
                """INSERT INTO sites(name,url,provider,node,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     url=CASE WHEN excluded.url<>'' THEN excluded.url ELSE sites.url END,
                     provider=CASE WHEN excluded.provider<>'' THEN excluded.provider ELSE sites.provider END,
                     node=CASE WHEN excluded.node<>'' THEN excluded.node ELSE sites.node END,
                     updated_at=excluded.updated_at""",
                (name, url, provider, clean_node, now, now),
            )
            return int(db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()[0])

    def upsert_task(
        self, day: str, name: str, url: str = "", *, provider: str = "legacy_browser",
        checkin_mode: str = "auto", tags: str = "", status: str = "pending",
        source: str = "system", obsidian_path: str | None = None, node: str = "",
    ) -> None:
        """Insert/replace one daily task, atomically with its site row.

        The site upsert and the task INSERT share one transaction (previously
        two connections: upsert_site committed alone, so a failure on the task
        INSERT left a stray committed site row).
        """
        now = self.now()
        mode_clean = str(checkin_mode or "auto").strip().lower() or "auto"
        clean_node = str(node or "").strip()
        tags_explicit_empty = False
        if mode_clean == "auto" and tags:
            tags = ",".join(
                t.strip() for t in str(tags).split(",")
                if t.strip() and t.strip().lower() != "manual"
            )
            tags_explicit_empty = not tags
        with self.connect(immediate=True) as db:
            db.execute("DELETE FROM deleted_sites WHERE name=?", (name,))
            db.execute(
                """INSERT INTO sites(name,url,provider,checkin_mode,tags,node,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     url=CASE WHEN excluded.url<>'' THEN excluded.url ELSE sites.url END,
                     provider=CASE WHEN excluded.provider<>'' THEN excluded.provider ELSE sites.provider END,
                     checkin_mode=CASE WHEN excluded.checkin_mode<>'' THEN excluded.checkin_mode ELSE sites.checkin_mode END,
                     tags=CASE WHEN ? THEN '' WHEN excluded.tags<>'' THEN excluded.tags ELSE sites.tags END,
                     node=CASE WHEN excluded.node<>'' THEN excluded.node ELSE sites.node END,
                     updated_at=excluded.updated_at""",
                (name, url, provider, mode_clean, tags, clean_node, now, now, 1 if tags_explicit_empty else 0),
            )
            site_id = int(db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()[0])
            db.execute(
                """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_path,obsidian_name,updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(day,site_id) DO UPDATE SET
                     status=excluded.status, source=excluded.source,
                     obsidian_path=COALESCE(excluded.obsidian_path,daily_tasks.obsidian_path),
                     obsidian_name=excluded.obsidian_name, updated_at=excluded.updated_at""",
                (day, site_id, status, source, obsidian_path, name, now),
            )

    def import_obsidian_tasks(
        self, day: str, rows: Iterable[tuple[str, str, bool]], path: str,
        catalog_urls: dict[str, str] | None = None,
        *, node: str = "",
    ) -> int:
        """Import new catalog rows without overriding authoritative system state.

        Single transaction for the whole batch (was N+1 connections: one per row
        for upsert_site + one for the task upsert). Authorization contract is
        unchanged — ON CONFLICT keeps current status/source, only refreshing
        obsidian_path/obsidian_name without advancing updated_at on no-ops.
        """
        count = 0
        now = self.now()
        catalog_urls = catalog_urls or {}
        clean_node = str(node or os.environ.get("DAILY_CHECKIN_NODE_NAME") or "").strip()
        with self.connect(immediate=True) as db:
            tombstones = {row[0] for row in db.execute("SELECT name FROM deleted_sites").fetchall()}
            for name, url, done in rows:
                if name in tombstones:
                    logger.info("skipping tombstoned deleted site in obsidian import: %s", name)
                    continue
                if name in catalog_urls:
                    url = catalog_urls[name]
                db.execute(
                    """INSERT INTO sites(name,url,provider,node,created_at,updated_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(name) DO UPDATE SET
                         url=CASE WHEN excluded.url<>'' AND excluded.url<>sites.url THEN excluded.url ELSE sites.url END,
                         provider=sites.provider,
                         node=CASE WHEN COALESCE(sites.node,'')='' AND excluded.node<>'' THEN excluded.node ELSE sites.node END,
                         updated_at=CASE WHEN excluded.url<>'' AND excluded.url<>sites.url THEN excluded.updated_at ELSE sites.updated_at END""",
                    (name, url, "legacy_browser", clean_node, now, now),
                )
                site_id = int(db.execute(
                    "SELECT id FROM sites WHERE name=?", (name,)
                ).fetchone()[0])
                db.execute(
                    """INSERT INTO daily_tasks(
                           day,site_id,status,source,obsidian_path,obsidian_name,updated_at
                       ) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(day,site_id) DO UPDATE SET
                           obsidian_path=excluded.obsidian_path,
                           obsidian_name=excluded.obsidian_name
                       WHERE daily_tasks.obsidian_path IS NOT excluded.obsidian_path
                          OR daily_tasks.obsidian_name IS NOT excluded.obsidian_name""",
                    (
                        day, site_id, "done" if done else "pending", "obsidian",
                        path, name, now,
                    ),
                )
                count += 1
        return count

    def is_site_deleted(self, name: str) -> bool:
        clean = str(name).strip() if name else ""
        if not clean:
            return False
        with self.connect() as db:
            row = db.execute("SELECT 1 FROM deleted_sites WHERE name=?", (clean,)).fetchone()
            return row is not None

    def get_deleted_site_names(self) -> set[str]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT name FROM deleted_sites").fetchall()}

    def tasks(self, day: str, *, pending_only: bool = False) -> list[dict[str, Any]]:
        where = "AND t.status='pending'" if pending_only else ""
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT s.id site_id,s.name,s.url,s.provider,s.enabled,s.credential_ref,
                           COALESCE(s.node,'') site_node,
                           COALESCE(s.checkin_mode,'auto') checkin_mode,
                           COALESCE(s.tags,'') tags,
                           s.last_balance,
                           COALESCE(s.last_balance_text,'') last_balance_text,
                           COALESCE(s.last_balance_currency,'USD') last_balance_currency,
                           COALESCE(s.last_reward_text,'') last_reward_text,
                           COALESCE(s.balance_updated_at,'') balance_updated_at,
                           s.created_at site_created_at,
                           t.day,t.status,t.source,t.obsidian_path,t.last_reason,
                           CASE WHEN t.last_reward_text<>'' THEN t.last_reward_text
                                ELSE s.last_reward_text END task_reward_text,
                           t.updated_at
                           ,COALESCE(h.status,'active') site_health_status
                           ,COALESCE(h.failures,0) site_health_failures
                           ,COALESCE(h.last_reason,'') site_health_reason
                    FROM daily_tasks t JOIN sites s ON s.id=t.site_id
                    LEFT JOIN site_health h ON h.site_id=s.id
                    WHERE t.day=? AND s.enabled=1 {where} ORDER BY s.id""",
                (day,),
            ).fetchall()
            return [dict(r) for r in rows]



    def materialize_day(self, day: str) -> int:
        """Create today's pending tasks from the authoritative enabled site catalog."""
        now = self.now()
        with self.connect() as db:
            before = db.total_changes
            db.execute(
                """INSERT OR IGNORE INTO daily_tasks(
                       day,site_id,status,source,obsidian_name,updated_at
                   )
                   SELECT ?,id,'pending','system',name,? FROM sites WHERE enabled=1""",
                (day, now),
            )
            return db.total_changes - before

    def set_task_result(
        self, day: str, name: str, status: str, reason: str = "",
        *, only_if_not_done: bool = False,
    ) -> None:
        # only_if_not_done guards the crash path: a business result that already
        # committed "done" must never be overwritten by a later "failed" written
        # from the per-site exception handler (e.g. when add_run_item raises after
        # the success status was already persisted).
        guard = " AND status!='done'" if only_if_not_done else ""
        with self.connect() as db:
            db.execute(
                f"""UPDATE daily_tasks SET status=?,last_reason=?,updated_at=?
                   WHERE day=? AND site_id=(SELECT id FROM sites WHERE name=?){guard}""",
                (status, reason, self.now(), day, name),
            )

    def record_site_health(self, name: str, status: str, reason: str = "") -> None:
        """Update durable health only for a real site attempt."""
        deterministic = {
            "dead_url", "blocked", "business_ineligible", "feature_unavailable",
        }
        now = self.now()
        with self.connect(immediate=True) as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if not site:
                return
            site_id = int(site[0])
            current = db.execute(
                "SELECT failures,last_reason FROM site_health WHERE site_id=?", (site_id,)
            ).fetchone()
            if status in {"OK", "ALREADY"}:
                next_status, failures, next_reason = "active", 0, ""
            elif reason in deterministic:
                previous_failures = int(current[0]) if current else 0
                previous_reason = str(current[1]) if current else ""
                failures = previous_failures + 1 if previous_reason == reason else 1
                next_status = "suppressed" if failures >= 2 else "active"
                next_reason = reason
            else:
                # A transient/auth/UI failure is new evidence, so do not let
                # an old deterministic streak suppress the next full run.
                failures = 0
                next_status = "active"
                next_reason = ""
            db.execute(
                "INSERT INTO site_health(site_id,status,failures,last_reason,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(site_id) DO UPDATE SET status=excluded.status,failures=excluded.failures,"
                "last_reason=excluded.last_reason,updated_at=excluded.updated_at",
                (site_id, next_status, failures, next_reason, now),
            )

    def save_ai_inspection(
        self,
        day: str,
        model: str,
        latency_ms: int,
        status: str,
        summary: str,
        structured_json: str,
        remediation_log: str = "[]",
        source: str = "cron",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> int:
        now = self.now()
        with self.connect() as db:
            cur = db.execute(
                """INSERT INTO ai_inspections(
                       day, source, model, prompt_tokens, completion_tokens,
                       latency_ms, status, summary, structured_json, remediation_log, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    day, source, model, int(prompt_tokens), int(completion_tokens),
                    int(latency_ms), status, summary, structured_json, remediation_log, now,
                ),
            )
            return int(cur.lastrowid)

    def get_latest_ai_inspection(self, day: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM ai_inspections WHERE day=? ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
            return dict(row) if row else None

    def update_latest_ai_remediation_log(
        self,
        day: str,
        remediation_log: Sequence[dict[str, Any]] | str,
    ) -> bool:
        """Update remediation_log for the latest ai_inspection on given day."""
        log_json = (
            remediation_log
            if isinstance(remediation_log, str)
            else json.dumps(list(remediation_log), ensure_ascii=False)
        )
        with self.connect(immediate=True) as db:
            row = db.execute(
                "SELECT id FROM ai_inspections WHERE day=? ORDER BY id DESC LIMIT 1",
                (day,),
            ).fetchone()
            if not row:
                return False
            db.execute(
                "UPDATE ai_inspections SET remediation_log=? WHERE id=?",
                (log_json, row["id"]),
            )
            return True

    def get_site_failures(self, site_name: str) -> int:
        with self.connect() as db:
            row = db.execute(
                """SELECT sh.failures FROM site_health sh
                   JOIN sites s ON sh.site_id = s.id
                   WHERE s.name = ?""",
                (site_name,),
            ).fetchone()
            return int(row["failures"]) if row else 0

    def get_today_retry_count(self, site_name: str, day: str) -> int:
        with self.connect() as db:
            row = db.execute(
                "SELECT value FROM meta WHERE key = ?",
                (f"ai_retry:{day}:{site_name}",),
            ).fetchone()
            return int(row["value"]) if row else 0

    def increment_today_retry_count(self, site_name: str, day: str) -> int:
        with self.connect(immediate=True) as db:
            key = f"ai_retry:{day}:{site_name}"
            db.execute(
                """INSERT INTO meta(key, value) VALUES(?, '1')
                   ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(meta.value AS INTEGER) + 1 AS TEXT)""",
                (key,),
            )
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return int(row["value"]) if row else 1

    def suppress_site(self, name: str, reason: str = "ai:suppressed") -> None:
        now = self.now()
        with self.connect(immediate=True) as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if not site:
                return
            site_id = int(site[0])
            db.execute(
                "INSERT INTO site_health(site_id, status, failures, last_reason, updated_at) "
                "VALUES(?, 'suppressed', 1, ?, ?) "
                "ON CONFLICT(site_id) DO UPDATE SET status='suppressed', "
                "last_reason=excluded.last_reason, updated_at=excluded.updated_at",
                (site_id, reason, now),
            )

    def create_run(self, day: str, source: str = "cli", cdp: dict | None = None) -> int:
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO runs(day,source,started_at,cdp_json) VALUES(?,?,?,?)",
                (day, source, self.now(), json.dumps(cdp or {}, ensure_ascii=False)),
            )
            return int(cur.lastrowid)

    def add_run_item(self, run_id: int, result: Any) -> None:
        item = build_run_item_payload(result)
        name = item["site_name"]
        with self.connect(immediate=True) as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            db.execute(
                """INSERT INTO run_items(run_id,site_id,site_name,status,stage,reason,provider,
                       latency_ms,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    site[0] if site else None,
                    name,
                    item["status"],
                    item["stage"],
                    item["reason"],
                    item["provider"],
                    item["latency_ms"],
                    item["evidence_json"],
                    self.now(),
                ),
            )

    def record_site_balance(self, name: str, day: str, balance: Any) -> None:
        """Record account balance snapshot on sites table and append to account_balances."""
        if not balance:
            return
        raw = asdict(balance) if is_dataclass(balance) else dict(balance)
        amount = raw.get("amount")
        try:
            amount = float(amount) if amount is not None else None
            if amount is not None and not math.isfinite(amount):
                amount = None
        except (TypeError, ValueError):
            amount = None
        raw_text = str(raw.get("raw_text") or "").strip()
        currency = str(raw.get("currency") or "USD").strip()
        source = str(raw.get("source") or "api").strip()
        reward_amount = raw.get("reward_amount")
        try:
            reward_amount = float(reward_amount) if reward_amount is not None else None
            if reward_amount is not None and not math.isfinite(reward_amount):
                reward_amount = None
        except (TypeError, ValueError):
            reward_amount = None
        reward_text = str(raw.get("reward_text") or "").strip()
        if amount is None and not raw_text and reward_amount is None and not reward_text:
            return
        now = self.now()
        with self.connect(immediate=True) as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if not site:
                return
            site_id = site[0]
            db.execute(
                """UPDATE sites SET
                     last_balance=CASE WHEN ? IS NOT NULL THEN ? ELSE last_balance END,
                     last_balance_text=CASE WHEN ?<>'' THEN ? ELSE last_balance_text END,
                     last_balance_currency=CASE WHEN ?<>'' THEN ? ELSE last_balance_currency END,
                     last_reward_text=CASE WHEN ?<>'' THEN ? ELSE last_reward_text END,
                     balance_updated_at=?
                   WHERE id=?""",
                (amount, amount, raw_text, raw_text, currency, currency, reward_text, reward_text, now, site_id),
            )
            if reward_text:
                db.execute(
                    """UPDATE daily_tasks SET last_reward_text=?
                       WHERE day=? AND site_id=?""",
                    (reward_text, day, site_id),
                )
            db.execute(
                """INSERT INTO account_balances(site_id, day, amount, raw_text, currency, source,
                                                reward_amount, reward_text, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(site_id, day) DO UPDATE SET
                     amount=COALESCE(excluded.amount, account_balances.amount),
                     raw_text=CASE WHEN excluded.raw_text<>'' THEN excluded.raw_text ELSE account_balances.raw_text END,
                     currency=CASE WHEN excluded.currency<>'' THEN excluded.currency ELSE account_balances.currency END,
                     source=excluded.source,
                     reward_amount=COALESCE(excluded.reward_amount, account_balances.reward_amount),
                     reward_text=CASE WHEN excluded.reward_text<>'' THEN excluded.reward_text ELSE account_balances.reward_text END,
                     created_at=excluded.created_at""",
                (site_id, day, amount, raw_text, currency, source, reward_amount, reward_text, now),
            )

    def get_site_balance_history(self, name: str, limit: int = 30) -> list[dict[str, Any]]:
        """Return historical balance records for a site."""
        try:
            safe_limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            safe_limit = 30
        with self.connect() as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if not site:
                return []
            site_id = site[0]
            rows = db.execute(
                """SELECT id, site_id, day, amount, raw_text, currency, source,
                          reward_amount, reward_text, created_at
                   FROM account_balances
                   WHERE site_id=?
                   ORDER BY day DESC, id DESC
                   LIMIT ?""",
                (site_id, safe_limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_site_balance_manual(
        self,
        name: str,
        amount: float | None,
        currency: str = "USD",
        raw_text: str = "",
        day: str = "",
        source: str = "manual",
    ) -> dict[str, Any] | None:
        """Manually update or adjust a site balance and record to daily history."""
        day = day or self.now()[:10]
        currency = (currency or "USD").strip().upper()
        if not raw_text and amount is not None:
            if currency == "USD":
                raw_text = f"${amount:.2f}"
            elif currency == "CNY":
                raw_text = f"¥{amount:.2f}"
            elif currency == "POINTS":
                formatted_amt = int(amount) if amount.is_integer() else f"{amount:.1f}"
                raw_text = f"{formatted_amt} 积分"
            else:
                raw_text = f"{amount:.2f} {currency}"
        evidence = {
            "amount": amount,
            "raw_text": raw_text,
            "currency": currency,
            "source": source,
        }
        with self.connect() as db:
            site = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if not site:
                raise ValueError(f"site not found: {name}")
        self.record_site_balance(name, day, evidence)
        return evidence

    def finish_run(self, run_id: int, exit_code: int, reason: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET finished_at=?,exit_code=?,reason=? WHERE id=?",
                (self.now(), int(exit_code), reason, run_id),
            )

    def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as db:
            runs = [dict(r) for r in db.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)
            ).fetchall()]
            for run in runs:
                run["items"] = [dict(x) for x in db.execute(
                    "SELECT site_name,status,stage,reason,provider,latency_ms,evidence_json "
                    "FROM run_items WHERE run_id=? ORDER BY id", (run["id"],)
                ).fetchall()]
            return runs

    def create_job(self, kind: str, site_names: list[str] | None = None) -> int:
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO jobs(kind,site_names_json,created_at) VALUES(?,?,?)",
                (kind, json.dumps(site_names or [], ensure_ascii=False), self.now()),
            )
            return int(cur.lastrowid)

    def claim_job(self, job_id: int) -> bool:
        """Atomically transition a job from queued to running.

        Returns True if this worker process successfully claimed the job,
        False if another worker already claimed it or status changed.
        """
        now = self.now()
        with self.connect() as db:
            cur = db.execute(
                "UPDATE jobs SET status='running',started_at=? WHERE id=? AND status='queued'",
                (now, job_id),
            )
            return cur.rowcount > 0

    def update_job(self, job_id: int, status: str, **fields: Any) -> None:
        allowed = {"started_at", "finished_at", "exit_code", "message"}
        vals = {k: v for k, v in fields.items() if k in allowed}
        sets = ["status=?"] + [f"{k}=?" for k in vals]
        with self.connect() as db:
            db.execute(
                f"UPDATE jobs SET {','.join(sets)} WHERE id=?",
                [status, *vals.values(), job_id],
            )

    def jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)
            ).fetchall()]

    def set_credential_ref(self, site_name: str, ref: str, kind: str, label: str = "") -> None:
        """Record a credential reference, atomically with its site row.

        The site upsert, credential INSERT, and site.credential_ref update share
        one transaction (previously the site upsert committed on its own).
        """
        now = self.now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO sites(name,url,provider,created_at,updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     url=CASE WHEN excluded.url<>'' THEN excluded.url ELSE sites.url END,
                     provider=CASE WHEN excluded.provider<>'' THEN excluded.provider ELSE sites.provider END,
                     updated_at=excluded.updated_at""",
                (site_name, "", "legacy_browser", now, now),
            )
            site_id = int(db.execute("SELECT id FROM sites WHERE name=?", (site_name,)).fetchone()[0])
            db.execute(
                "INSERT INTO credentials(ref,site_id,kind,label,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(ref) DO UPDATE SET kind=excluded.kind,label=excluded.label,updated_at=excluded.updated_at",
                (ref, site_id, kind, label, now),
            )
            db.execute("UPDATE sites SET credential_ref=?,updated_at=? WHERE id=?", (ref, now, site_id))

    def update_site_config(self, name: str, **fields: Any) -> dict[str, Any]:
        """Update mutable configuration fields of a site row."""
        allowed = {"checkin_mode", "tags", "enabled", "url", "provider", "node"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            raise ValueError("no valid fields to update")

        # 归一化 checkin_mode 大小写与空白符，防止模式匹配被旁路跳过
        if "checkin_mode" in updates:
            updates["checkin_mode"] = str(updates["checkin_mode"] or "").strip().lower()
            if not updates["checkin_mode"]:
                updates["checkin_mode"] = "auto"

        now = self.now()
        updates["updated_at"] = now

        with self.connect(immediate=True) as db:
            # 当切换为 auto 时，在统一事务内清除传入或现存的 'manual' 标签，杜绝幻读/脏写
            if updates.get("checkin_mode") == "auto":
                if "tags" in updates:
                    clean_tags = ",".join(
                        t.strip() for t in str(updates["tags"]).split(",")
                        if t.strip() and t.strip().lower() != "manual"
                    )
                    updates["tags"] = clean_tags
                else:
                    curr = db.execute("SELECT tags FROM sites WHERE name=?", (name,)).fetchone()
                    if curr and curr[0]:
                        tags_set = [t.strip() for t in str(curr[0]).split(",") if t.strip()]
                        if any(t.lower() == "manual" for t in tags_set):
                            clean_tags = ",".join(
                                t for t in tags_set if t.lower() != "manual"
                            )
                            updates["tags"] = clean_tags

            sets = [f"{k}=?" for k in updates]
            params = list(updates.values()) + [name]
            cur = db.execute(f"UPDATE sites SET {', '.join(sets)} WHERE name=?", params)
            if cur.rowcount == 0:
                # Upsert site if not present
                db.execute(
                    """INSERT INTO sites(name,url,provider,checkin_mode,tags,enabled,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        name,
                        str(updates.get("url", "")),
                        str(updates.get("provider", "legacy_browser")),
                        str(updates.get("checkin_mode", "auto")),
                        str(updates.get("tags", "")),
                        int(updates.get("enabled", 1)),
                        now,
                        now,
                    ),
                )
            row = db.execute("SELECT * FROM sites WHERE name=?", (name,)).fetchone()
            return dict(row) if row else {}

    def delete_credential_ref(self, ref: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE sites SET credential_ref=NULL WHERE credential_ref=?", (ref,))
            db.execute("DELETE FROM credentials WHERE ref=?", (ref,))

    def delete_site(self, name: str, ignore_missing: bool = False) -> dict[str, Any]:
        """Permanently delete a site by name, cascading daily_tasks, site_health,
        account_balances, and credentials rows. Preserves historical run_items by disassociating site_id.
        Records a tombstone in deleted_sites and projects removal to Obsidian task files.
        If ignore_missing=True, gracefully tombstones and cleans up Markdown even if the site
        is absent from the sites table.
        Returns dictionary with deleted site metadata and counts.
        """
        clean_name = str(name).strip() if name is not None else ""
        if not clean_name:
            raise ValueError("site name required")

        now = self.now()
        with self.connect(immediate=True) as db:
            site = db.execute(
                "SELECT id, name, credential_ref FROM sites WHERE name=?",
                (clean_name,),
            ).fetchone()
            if not site:
                if not ignore_missing:
                    raise ValueError(f"site not found: {clean_name}")
                # Defensive tombstone even if site row does not exist in sites table
                db.execute(
                    """INSERT INTO deleted_sites(name, deleted_at, reason)
                       VALUES(?, ?, 'user_delete')
                       ON CONFLICT(name) DO UPDATE SET deleted_at=excluded.deleted_at""",
                    (clean_name, now),
                )
                site_id = None
                cred_ref = None
                cred_refs: list[str] = []
                tasks_count = 0
                obsidian_paths: list[str] = []
            else:
                site_id = int(site["id"])
                cred_ref = site["credential_ref"]

                # Collect all credential refs associated with this site before deletion
                cred_refs = [
                    row[0] for row in db.execute(
                        "SELECT ref FROM credentials WHERE site_id=? AND ref IS NOT NULL AND ref!=''",
                        (site_id,),
                    ).fetchall()
                ]
                if cred_ref and cred_ref not in cred_refs:
                    cred_refs.append(cred_ref)

                # Collect any obsidian task file paths referencing this site before cascade delete
                obsidian_paths = [
                    row[0] for row in db.execute(
                        "SELECT DISTINCT obsidian_path FROM daily_tasks WHERE site_id=? AND obsidian_path IS NOT NULL AND obsidian_path!=''",
                        (site_id,),
                    ).fetchall()
                ]

                tasks_count = int(db.execute(
                    "SELECT COUNT(*) FROM daily_tasks WHERE site_id=?",
                    (site_id,),
                ).fetchone()[0])

                # Disassociate run_items.site_id to NULL to preserve historical records safely
                db.execute("UPDATE run_items SET site_id=NULL WHERE site_id=?", (site_id,))

                # Record tombstone in deleted_sites to prevent resurrection on future sync/cron
                db.execute(
                    """INSERT INTO deleted_sites(name, deleted_at, reason)
                       VALUES(?, ?, 'user_delete')
                       ON CONFLICT(name) DO UPDATE SET deleted_at=excluded.deleted_at""",
                    (clean_name, now),
                )

                # Explicitly delete child rows to guarantee cascade even when PRAGMA foreign_keys is OFF
                db.execute("DELETE FROM daily_tasks WHERE site_id=?", (site_id,))
                db.execute("DELETE FROM site_health WHERE site_id=?", (site_id,))
                db.execute("DELETE FROM credentials WHERE site_id=?", (site_id,))
                db.execute("DELETE FROM account_balances WHERE site_id=?", (site_id,))
                db.execute("DELETE FROM sites WHERE id=?", (site_id,))

        # Synchronously project deletion to active Obsidian markdown daily task files
        self._project_obsidian_site_deleted(clean_name, candidate_paths=obsidian_paths)

        return {
            "name": clean_name,
            "site_id": site_id,
            "credential_ref": cred_ref,
            "credential_refs": cred_refs,
            "deleted_tasks": tasks_count,
        }

    def _is_canonical_db(self) -> bool:
        """True when this store IS the machine's canonical system DB.

        Only the canonical DB may fall back to the user's real Obsidian daily
        note (the ``vault_default`` path) when projecting a change.  Temp or
        replica DBs — tests, another node's copy — are restricted to files
        they recorded themselves, otherwise a test that deletes a site named
        e.g. ``hiyo`` silently strips that line from *today's* real note and
        the next day's seed no longer contains the row (2026-12-15: the hiyo
        row vanished from the 12-09 / 12-12 / 12-15 notes every time the
        suite ran).
        """
        try:
            return self.path.resolve() == default_db_path().resolve()
        except OSError:
            return False

    def _project_obsidian_site_deleted(
        self, name: str, candidate_paths: list[str | Path] | None = None
    ) -> bool:
        """Best-effort removal of markdown task lines for a deleted site from disk.
        Removes all matching check-in task lines for this site.
        Returns True if at least one file was modified, False otherwise.
        """
        import re
        from datetime import datetime
        vault_root = obsidian_vault_root()
        today = datetime.now().strftime("%Y-%m-%d")
        vault_default = obsidian_daily_task_path(today)

        paths_to_check: list[Path] = []
        if candidate_paths:
            for cp in candidate_paths:
                p = Path(cp).resolve()
                if p not in paths_to_check:
                    paths_to_check.append(p)

        if self._is_canonical_db() and vault_default not in paths_to_check:
            paths_to_check.append(vault_default)

        escaped = re.escape(name)
        pattern = re.compile(
            rf"^\s*-\s*\[[ xX]\]\s*(?=.*#task)(?=.*#日常)[^\n]*\[{escaped}\](?:\([^)]*\))?[^\n]*$",
            re.IGNORECASE,
        )

        tasks_dir_raw = os.environ.get("DAILY_CHECKIN_TASKS_DIR", "").strip()
        tasks_dir = Path(tasks_dir_raw).resolve() if tasks_dir_raw else None
        db_dir = self.path.parent.resolve()
        has_env_vault = bool(os.environ.get("OBSIDIAN_VAULT_ROOT", "").strip())

        modified = False
        for p in paths_to_check:
            try:
                if not p.is_file():
                    continue
                allowed = (
                    p.is_relative_to(vault_root)
                    or p == vault_default
                    or (tasks_dir is not None and p.is_relative_to(tasks_dir))
                    or (
                        not has_env_vault
                        and p.is_relative_to(db_dir)
                        and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+每日任务\.md", p.name))
                    )
                )
                if not allowed or p.suffix.lower() != ".md":
                    logger.warning("obsidian_path outside vault root ignored on delete: %s", p)
                    continue

                lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
                new_lines = []
                file_changed = False
                for line in lines:
                    stripped = line.rstrip("\r\n")
                    if pattern.match(stripped):
                        file_changed = True
                        continue
                    new_lines.append(line)

                if file_changed:
                    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
                    try:
                        tmp.write_text("".join(new_lines), encoding="utf-8")
                        tmp.replace(p)
                    finally:
                        if tmp.exists():
                            try:
                                tmp.unlink()
                            except OSError:
                                pass
                    logger.info("projected site deletion to obsidian: %s (removed %s)", p, name)
                    modified = True
            except Exception as e:
                logger.warning("failed to project site deletion to %s: %s", p, e)

        return modified


    def _project_obsidian_manual_done(self, day: str, name: str) -> bool:
        """Best-effort update of markdown task note on disk if available.
        Returns True if a matching markdown task line was updated, False otherwise."""
        import re
        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
            logger.warning("invalid day format for obsidian projection: %s", day)
            return False

        vault_root = obsidian_vault_root()
        vault_default = obsidian_daily_task_path(day)

        candidate_paths = []
        with self.connect() as db:
            row = db.execute(
                "SELECT obsidian_path FROM daily_tasks WHERE day=? AND site_id=(SELECT id FROM sites WHERE name=?)",
                (day, name),
            ).fetchone()
            if row and row["obsidian_path"]:
                cand = Path(row["obsidian_path"]).resolve()
                if cand.is_relative_to(vault_root):
                    candidate_paths.append(cand)
                else:
                    logger.warning("obsidian_path outside vault root ignored: %s", cand)

        if self._is_canonical_db() and vault_default not in candidate_paths:
            candidate_paths.append(vault_default)

        projected = False
        for p in candidate_paths:
            try:
                if p.is_file():
                    text = p.read_text(encoding="utf-8")
                    if re.search(rf"(?m)^\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\]", text):
                        projected = True
                        continue
                    patterns = [
                        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\]\([^)]*\).*)",
                        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\].*)",
                        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常[^\n]*\[{re.escape(name)}\].*)",
                    ]
                    for pat in patterns:
                        new_text, n = re.subn(pat, r"\1[x]\2", text, count=1)
                        if n:
                            new_text = re.sub(
                                rf"(?m)^(\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\].*?)(\s+#auto-fail:\S+)",
                                r"\1",
                                new_text,
                            )
                            tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
                            try:
                                tmp.write_text(new_text, encoding="utf-8")
                                tmp.replace(p)
                            finally:
                                if tmp.exists():
                                    try:
                                        tmp.unlink()
                                    except OSError:
                                        pass
                            logger.info("projected manual done to obsidian: %s", p)
                            projected = True
                            break
            except Exception as e:
                logger.warning("failed to project manual done to %s: %s", p, e)
        return projected

    def complete_task_manually(self, day: str, name: str, *, project_obsidian: bool = True) -> dict[str, Any]:
        """Toggle a site task's manual status for the given day atomically."""
        import re
        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
            raise ValueError(f"invalid day format for manual completion: {day}")
        now = self.now()
        with self.connect(immediate=True) as db:
            cur = db.execute(
                "SELECT dt.status FROM daily_tasks dt "
                "JOIN sites s ON s.id=dt.site_id WHERE dt.day=? AND s.name=?",
                (day, name),
            ).fetchone()
            already_done = bool(cur and cur["status"] in ("done", "OK", "ALREADY"))
            if already_done:
                res = self._revert_task_manually_in_tx(db, day, name, now)
            else:
                site = db.execute("SELECT id, url, provider FROM sites WHERE name=?", (name,)).fetchone()
                if not site:
                    db.execute("DELETE FROM deleted_sites WHERE name=?", (name,))
                    db.execute(
                        """INSERT INTO sites(name,url,provider,checkin_mode,tags,enabled,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (name, "", "manual", "manual", "manual", 1, now, now),
                    )
                    site = db.execute("SELECT id, url, provider FROM sites WHERE name=?", (name,)).fetchone()
                if not site:
                    raise ValueError(f"site not found: {name}")
                site_id = int(site["id"])
                provider = str(site["provider"] or "manual")

                db.execute(
                    """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_name,last_reason,updated_at)
                       VALUES(?,?,'done','manual',?,'manual_confirmed',?)
                       ON CONFLICT(day,site_id) DO UPDATE SET
                         status='done', source='manual', last_reason='manual_confirmed', updated_at=excluded.updated_at""",
                    (day, site_id, name, now),
                )
                db.execute(
                    """INSERT INTO site_health(site_id,status,failures,last_reason,updated_at) VALUES(?,'active',0,'',?)
                       ON CONFLICT(site_id) DO UPDATE SET status='active',failures=0,last_reason='',updated_at=excluded.updated_at""",
                    (site_id, now),
                )
                cur_run = db.execute(
                    "INSERT INTO runs(day,source,started_at,finished_at,exit_code,reason,cdp_json) VALUES(?,?,?,?,0,'manual_done','{}')",
                    (day, "manual", now, now),
                )
                run_id = int(cur_run.lastrowid)
                evidence = {
                    "action": {"name": "manual_checkin", "status": "OK"},
                    "confirmation": {"type": "manual_confirmation", "user_verified": True},
                    "attribution": "manual_user_action",
                    "business_status": "done",
                    "business_reason": "manual_confirmed",
                }
                db.execute(
                    """INSERT INTO run_items(run_id,site_id,site_name,status,stage,reason,provider,latency_ms,evidence_json,created_at)
                       VALUES(?,?,?,'OK','manual','manual_confirmed',?,0,?,?)""",
                    (run_id, site_id, name, provider, json.dumps(evidence, ensure_ascii=False), now),
                )
                res = {"ok": True, "site": name, "day": day, "status": "done", "action": "mark_done"}

        if res["action"] == "revert":
            res["obsidian_projected"] = self._project_obsidian_manual_revert(day, name) if project_obsidian else False
        else:
            res["obsidian_projected"] = self._project_obsidian_manual_done(day, name) if project_obsidian else False
        return res

    @staticmethod
    def _revert_task_manually_in_tx(db, day: str, name: str, now: str) -> dict[str, Any]:
        site = db.execute("SELECT id, url, provider FROM sites WHERE name=?", (name,)).fetchone()
        if not site:
            raise ValueError(f"site not found: {name}")
        site_id = int(site["id"])
        provider = str(site["provider"] or "manual")

        db.execute(
            """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_name,last_reason,updated_at)
               VALUES(?,?,'pending','manual',?,'manual_reverted',?)
               ON CONFLICT(day,site_id) DO UPDATE SET
                 status='pending', source='manual', last_reason='manual_reverted', updated_at=excluded.updated_at""",
            (day, site_id, name, now),
        )
        cur = db.execute(
            "INSERT INTO runs(day,source,started_at,finished_at,exit_code,reason,cdp_json) VALUES(?,?,?,?,0,'manual_reverted','{}')",
            (day, "manual", now, now),
        )
        run_id = int(cur.lastrowid)
        db.execute(
            """INSERT INTO run_items(run_id,site_id,site_name,status,stage,reason,provider,latency_ms,evidence_json,created_at)
               VALUES(?,?,?,'PENDING','manual','manual_reverted',?,0,'{}',?)""",
            (run_id, site_id, name, provider, now),
        )
        return {"ok": True, "site": name, "day": day, "status": "pending", "action": "revert"}

    def revert_task_manually(self, day: str, name: str, *, project_obsidian: bool = True) -> dict[str, Any]:
        """Revert a manually completed site task back to pending for the given day, and sync obsidian if file exists."""
        import re
        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
            raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day}")
        now = self.now()
        with self.connect(immediate=True) as db:
            res = self._revert_task_manually_in_tx(db, day, name, now)
        res["obsidian_projected"] = self._project_obsidian_manual_revert(day, name) if project_obsidian else False
        return res


    def _project_obsidian_manual_revert(self, day: str, name: str) -> bool:
        """Best-effort update of markdown task note on disk back to unchecked if available.
        Returns True if a matching markdown task line was reverted, False otherwise."""
        import re
        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
            logger.warning("invalid day format for obsidian revert projection: %s", day)
            return False

        vault_root = obsidian_vault_root()
        vault_default = obsidian_daily_task_path(day)

        candidate_paths = []
        with self.connect() as db:
            row = db.execute(
                "SELECT obsidian_path FROM daily_tasks WHERE day=? AND site_id=(SELECT id FROM sites WHERE name=?)",
                (day, name),
            ).fetchone()
            if row and row["obsidian_path"]:
                cand = Path(row["obsidian_path"]).resolve()
                if cand.is_relative_to(vault_root):
                    candidate_paths.append(cand)
                else:
                    logger.warning("obsidian_path outside vault root ignored: %s", cand)

        if self._is_canonical_db() and vault_default not in candidate_paths:
            candidate_paths.append(vault_default)

        projected = False
        for p in candidate_paths:
            try:
                if p.is_file():
                    text = p.read_text(encoding="utf-8")
                    if re.search(rf"(?m)^\s*-\s*\[\s\]\s*#task\s*#日常\s*\[{re.escape(name)}\]", text):
                        projected = True
                        continue
                    patterns = [
                        rf"(?m)^(\s*-\s*)\[[xX]\](\s*#task\s*#日常\s*\[{re.escape(name)}\]\([^)]*\).*)",
                        rf"(?m)^(\s*-\s*)\[[xX]\](\s*#task\s*#日常\s*\[{re.escape(name)}\]\s*$)",
                        rf"(?m)^(\s*-\s*)\[[xX]\](\s*#task\s*#日常[^\n]*\[{re.escape(name)}\].*)",
                    ]
                    for pat in patterns:
                        new_text, n = re.subn(pat, r"\1[ ]\2", text, count=1)
                        if n:
                            tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
                            try:
                                tmp.write_text(new_text, encoding="utf-8")
                                tmp.replace(p)
                            finally:
                                if tmp.exists():
                                    try:
                                        tmp.unlink()
                                    except OSError:
                                        pass
                            logger.info("projected manual revert to obsidian: %s", p)
                            projected = True
                            break
            except Exception as e:
                logger.warning("failed to project manual revert to %s: %s", p, e)
        return projected


    def credential_refs(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                """SELECT c.ref,s.name site,c.kind,c.label,c.updated_at
                   FROM credentials c LEFT JOIN sites s ON s.id=c.site_id
                   ORDER BY c.updated_at DESC"""
            ).fetchall()]

    def daily_history(self, days: int = 14) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT day,
                          COUNT(*) as total,
                          SUM(CASE WHEN status IN ('done', 'OK', 'ALREADY') THEN 1 ELSE 0 END) as done_count,
                          SUM(CASE WHEN status IN ('failed', 'FAIL') THEN 1 ELSE 0 END) as fail_count,
                          SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending_count
                   FROM daily_tasks
                   GROUP BY day
                   ORDER BY day DESC
                   LIMIT ?""",
                (max(1, min(days, 90)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def total_runs_count(self) -> int:
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*) FROM runs").fetchone()
            return int(row[0]) if row else 0

    def checkpoint_wal(self) -> None:
        """Flush the WAL into the main DB file so an external whole-file
        replacement (per-node scp+mv sync) can never replay stale WAL frames
        over the incoming database."""
        db = sqlite3.connect(self.path, timeout=10)
        try:
            row = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row and int(row[0] or 0) != 0:
                logger.warning("wal_checkpoint(TRUNCATE) busy=%s log=%s checkpointed=%s", row[0], row[1], row[2])
        finally:
            db.close()

    def snapshot(self, day: str, materialize: bool = True) -> dict[str, Any]:
        if materialize:
            # The panel host (dispatch "remote" mode) treats system.db as a
            # read-only replica synced from the executor node, so it must not
            # write pending-task rows here — that would create WAL frames the
            # next wholesale scp replacement could trip over.
            self.materialize_day(day)
        return {
            "schema_version": SCHEMA_VERSION,
            "day": day,
            "tasks": self.tasks(day),
            "credentials": self.credential_refs(),
            "runs": self.recent_runs(30),
            "jobs": self.jobs(30),
            "history": self.daily_history(14),
            "total_runs_count": self.total_runs_count(),
            "ai_inspection": self.get_latest_ai_inspection(day),
        }


    @staticmethod
    def _env_config_fallbacks() -> dict[str, str]:
        return {
            "schedule_cron_time": "08:10",
            "batch_timeout_s": os.environ.get("BATCH_TIMEOUT_S", "7200"),
            "site_timeout_s": os.environ.get("SITE_TIMEOUT_S", "60"),
            "cf_wait_s": os.environ.get("CF_WAIT_S", "80"),
            "captcha_wait_s": os.environ.get("CAPTCHA_WAIT_S", "40"),
            "sso_timeout_s": os.environ.get("SSO_TIMEOUT_S", "45"),
            "connect_retries": os.environ.get("CONNECT_RETRIES", "3"),
            "tg_notify_enabled": "true" if os.environ.get("DAILY_CHECKIN_TG_BOT_TOKEN") else "false",
            "tg_bot_token": os.environ.get("DAILY_CHECKIN_TG_BOT_TOKEN", ""),
            "tg_chat_id": os.environ.get("DAILY_CHECKIN_TG_CHAT_ID", ""),
            "tg_notify_policy": "all",
            "ai_inspector_enabled": os.environ.get("CHECKIN_AI_INSPECTOR_ENABLED", "false"),
            "ai_inspector_base_url": os.environ.get("CHECKIN_AI_INSPECTOR_BASE_URL", ""),
            "ai_inspector_api_key": os.environ.get("CHECKIN_AI_INSPECTOR_API_KEY", ""),
            "ai_inspector_model": os.environ.get("CHECKIN_AI_INSPECTOR_MODEL", "gpt-4o-mini"),
            "ai_inspector_policy": os.environ.get("CHECKIN_AI_INSPECTOR_POLICY", "on_failure"),
            "ai_inspector_fallback_enabled": os.environ.get("CHECKIN_AI_INSPECTOR_FALLBACK_ENABLED", "false"),
            "ai_inspector_fallback_base_url": os.environ.get("CHECKIN_AI_INSPECTOR_FALLBACK_BASE_URL", ""),
            "ai_inspector_fallback_api_key": os.environ.get("CHECKIN_AI_INSPECTOR_FALLBACK_API_KEY", ""),
            "ai_inspector_fallback_model": os.environ.get("CHECKIN_AI_INSPECTOR_FALLBACK_MODEL", "gpt-4o-mini"),
            "ai_inspector_channels": os.environ.get("CHECKIN_AI_INSPECTOR_CHANNELS", "[]"),
            "ai_auto_retry_enabled": os.environ.get("CHECKIN_AI_AUTO_RETRY_ENABLED", "true"),
            "ai_auto_retry_max": os.environ.get("CHECKIN_AI_AUTO_RETRY_MAX", "3"),
        }

    def get_config(self, key: str, default: str | None = None) -> str | None:
        """Get a configuration string value from system_config table or fallback."""
        with self.connect() as db:
            row = db.execute("SELECT value FROM system_config WHERE key=?", (key,)).fetchone()
            if row is not None:
                return str(row["value"])
        if default is not None:
            return default
        return self._env_config_fallbacks().get(key, DEFAULT_SYSTEM_CONFIGS.get(key, ""))

    def get_ai_channels(self) -> list[Any]:
        """Return prioritized list of configured AI channels with fallback support."""
        from checkin_core.ai_inspector_models import AIChannelConfig
        channels_json = self.get_config("ai_inspector_channels", "[]") or "[]"
        channels: list[AIChannelConfig] = []
        if channels_json and channels_json != "[]":
            try:
                raw_list = json.loads(channels_json)
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, dict):
                            channels.append(AIChannelConfig.from_dict(item))
            except Exception as e:
                logger.warning("Failed to parse ai_inspector_channels: %s", e)

        if not channels:
            primary_url = (self.get_config("ai_inspector_base_url") or "").strip()
            primary_key = (self.get_config("ai_inspector_api_key") or "").strip()
            primary_model = (self.get_config("ai_inspector_model") or "gpt-4o-mini").strip()
            if primary_url and primary_key:
                channels.append(AIChannelConfig(
                    name="Primary (主用渠道)",
                    base_url=primary_url,
                    api_key=primary_key,
                    model=primary_model,
                    enabled=True,
                ))

            fb_enabled = str(self.get_config("ai_inspector_fallback_enabled") or "false").lower() in ("true", "1", "yes")
            fb_url = (self.get_config("ai_inspector_fallback_base_url") or "").strip()
            fb_key = (self.get_config("ai_inspector_fallback_api_key") or "").strip()
            fb_model = (self.get_config("ai_inspector_fallback_model") or "gpt-4o-mini").strip()
            if fb_enabled and fb_url and fb_key:
                channels.append(AIChannelConfig(
                    name="Fallback (备用降级渠道)",
                    base_url=fb_url,
                    api_key=fb_key,
                    model=fb_model,
                    enabled=True,
                ))
        return channels

    def get_explicit_configs(self) -> dict[str, str]:
        """Return only configs explicitly persisted in system_config (excluding fallbacks)."""
        with self.connect() as db:
            rows = db.execute("SELECT key, value FROM system_config").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def get_all_configs(self) -> dict[str, str]:
        """Return all merged system configs with defaults and environment fallbacks."""
        configs = dict(DEFAULT_SYSTEM_CONFIGS)
        fallbacks = self._env_config_fallbacks()
        for k in configs:
            if k in fallbacks and fallbacks[k] is not None:
                configs[k] = fallbacks[k]
        with self.connect() as db:
            for r in db.execute("SELECT key, value FROM system_config").fetchall():
                configs[r["key"]] = str(r["value"])
        return configs

    def set_config(self, key: str, value: str) -> None:
        """Set a single config key-value pair."""
        now = self.now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO system_config(key, value, updated_at) VALUES(?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, str(value), now),
            )

    def set_configs(self, mapping: dict[str, Any]) -> dict[str, str]:
        """Set multiple configuration keys in one transaction."""
        now = self.now()
        with self.connect() as db:
            for k, v in mapping.items():
                if k in DEFAULT_SYSTEM_CONFIGS or k.startswith("custom_"):
                    db.execute(
                        """INSERT INTO system_config(key, value, updated_at) VALUES(?,?,?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                        (k, str(v), now),
                    )
        return self.get_all_configs()

    # ------------------------------------------------- v11 incremental sync

    def _ensure_site_in_tx(
        self, db: sqlite3.Connection, name: str, now: str,
        *, url: str = "", provider: str = "legacy_browser", node: str = "",
        checkin_mode: str = "", tags: str | None = None, enabled: int | None = None,
        allow_tombstoned: bool = False,
    ) -> int | None:
        if not name:
            return None
        if not allow_tombstoned:
            if db.execute("SELECT 1 FROM deleted_sites WHERE name=?", (name,)).fetchone():
                return None
        else:
            db.execute("DELETE FROM deleted_sites WHERE name=?", (name,))
        clean_node = str(node or "").strip()
        mode_val = str(checkin_mode or "").strip().lower()
        en_val = 1 if enabled is None else (1 if enabled else 0)
        has_tags = tags is not None
        tags_val = str(tags or "") if has_tags else ""
        db.execute(
            """INSERT INTO sites(name,url,provider,checkin_mode,tags,enabled,node,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                 url=CASE WHEN excluded.url<>'' THEN excluded.url ELSE sites.url END,
                 provider=CASE WHEN excluded.provider<>'' THEN excluded.provider ELSE sites.provider END,
                 checkin_mode=CASE WHEN ?<>'' THEN excluded.checkin_mode ELSE sites.checkin_mode END,
                 tags=CASE WHEN ? THEN excluded.tags ELSE sites.tags END,
                 enabled=CASE WHEN ? THEN excluded.enabled ELSE sites.enabled END,
                 node=CASE WHEN excluded.node<>'' THEN excluded.node ELSE sites.node END,
                 updated_at=excluded.updated_at""",
            (
                name, url, provider or "legacy_browser", mode_val or "auto", tags_val,
                en_val, clean_node, now, now, mode_val, 1 if has_tags else 0, 1 if enabled is not None else 0,
            ),
        )
        row = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
        return int(row[0]) if row else None

    def apply_sync_events(self, node: str, events: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Atomically ingest a batch of executor outbox events with idempotent dedup."""
        clean_node = str(node or "").strip()
        now = self.now()
        applied = 0
        skipped_duplicate = 0
        skipped_unknown = 0
        acked: list[str] = []

        with self.connect(immediate=True) as db:
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                event_id = str(ev.get("event_id") or "").strip()
                kind = str(ev.get("kind") or "").strip()
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                ev_ts = str(ev.get("created_at") or payload.get("ts") or now).strip() or now
                panel_ts = max(ev_ts, now)
                if not event_id or not kind:
                    continue

                if db.execute("SELECT 1 FROM sync_ingest_log WHERE event_id=?", (event_id,)).fetchone():
                    skipped_duplicate += 1
                    acked.append(event_id)
                    continue

                handled = True
                if kind == "site_upserted":
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    site_id = self._ensure_site_in_tx(
                        db,
                        site_name,
                        panel_ts,
                        url=str(payload.get("url") or ""),
                        provider=str(payload.get("provider") or "legacy_browser"),
                        node=str(payload.get("node") or clean_node),
                        checkin_mode=str(payload.get("checkin_mode") or ""),
                        tags=str(payload["tags"]) if "tags" in payload and payload["tags"] is not None else None,
                        enabled=payload.get("enabled"),
                        allow_tombstoned=bool(payload.get("force_clear_tombstone", False)),
                    )
                    day = str(payload.get("day") or "").strip()
                    if site_id is not None and day:
                        status = str(payload.get("status") or "pending").strip() or "pending"
                        db.execute(
                            """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_name,updated_at)
                               VALUES(?,?,?,?,?,?)
                               ON CONFLICT(day,site_id) DO NOTHING""",
                            (day, site_id, status, str(payload.get("source") or "sync"), site_name, ev_ts),
                        )

                elif kind == "catalog_snapshot":
                    entries = payload.get("sites") if isinstance(payload.get("sites"), list) else []
                    day = str(payload.get("day") or "").strip()
                    for item in entries:
                        if not isinstance(item, dict):
                            continue
                        s_name = str(item.get("name") or item.get("site") or "").strip()
                        site_id = self._ensure_site_in_tx(
                            db,
                            s_name,
                            panel_ts,
                            url=str(item.get("url") or ""),
                            provider=str(item.get("provider") or "legacy_browser"),
                            node=str(item.get("node") or clean_node),
                            checkin_mode=str(item.get("checkin_mode") or ""),
                            tags=str(item["tags"]) if "tags" in item and item["tags"] is not None else None,
                            enabled=item.get("enabled"),
                        )
                        if site_id is not None and day and item.get("enabled", 1):
                            db.execute(
                                """INSERT OR IGNORE INTO daily_tasks(day,site_id,status,source,obsidian_name,updated_at)
                                   VALUES(?,?,'pending','system',?,?)""",
                                (day, site_id, s_name, ev_ts),
                            )

                elif kind == "task_result":
                    day = str(payload.get("day") or "").strip()
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    status = str(payload.get("status") or "pending").strip() or "pending"
                    reason = str(payload.get("reason") or "")
                    only_if_not_done = bool(payload.get("only_if_not_done", False))
                    if day and site_name:
                        site_id = self._ensure_site_in_tx(
                            db,
                            site_name,
                            panel_ts,
                            url=str(payload.get("url") or ""),
                            provider=str(payload.get("provider") or "legacy_browser"),
                            node=str(payload.get("node") or clean_node),
                        )
                        if site_id is not None:
                            cur = db.execute(
                                "SELECT status, source, updated_at FROM daily_tasks WHERE day=? AND site_id=?",
                                (day, site_id),
                            ).fetchone()
                            if cur is None:
                                db.execute(
                                    """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_name,last_reason,updated_at)
                                       VALUES(?,?,?,'sync',?,?,?)""",
                                    (day, site_id, status, site_name, reason, ev_ts),
                                )
                            else:
                                cur_status = str(cur["status"] or "")
                                cur_source = str(cur["source"] or "")
                                cur_ts = str(cur["updated_at"] or "")
                                is_system_pending = cur_status == "pending" and cur_source == "system"
                                if only_if_not_done and cur_status == "done":
                                    pass
                                elif not is_system_pending and cur_ts and ev_ts and ev_ts < cur_ts:
                                    pass  # Never overwrite newer authoritative state
                                else:
                                    db.execute(
                                        """UPDATE daily_tasks
                                           SET status=?, source='sync', last_reason=?, updated_at=?
                                           WHERE day=? AND site_id=?""",
                                        (status, reason, ev_ts, day, site_id),
                                    )

                elif kind == "balance_recorded":
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    day = str(payload.get("day") or "").strip()
                    bal = payload.get("balance") if isinstance(payload.get("balance"), dict) else payload
                    amount = bal.get("amount")
                    try:
                        amount = float(amount) if amount is not None else None
                        if amount is not None and not math.isfinite(amount):
                            amount = None
                    except (TypeError, ValueError):
                        amount = None
                    reward_amount = bal.get("reward_amount")
                    try:
                        reward_amount = float(reward_amount) if reward_amount is not None else None
                        if reward_amount is not None and not math.isfinite(reward_amount):
                            reward_amount = None
                    except (TypeError, ValueError):
                        reward_amount = None
                    raw_text = str(bal.get("raw_text") or "").strip()
                    currency = str(bal.get("currency") or "USD").strip()
                    source = str(bal.get("source") or "api").strip()
                    reward_text = str(bal.get("reward_text") or "").strip()
                    if site_name and day and (amount is not None or raw_text or reward_amount is not None or reward_text):
                        site_id = self._ensure_site_in_tx(db, site_name, panel_ts, node=clean_node)
                        if site_id is not None:
                            cur_b = db.execute("SELECT COALESCE(balance_updated_at,'') FROM sites WHERE id=?", (site_id,)).fetchone()
                            cur_bal_ts = str(cur_b[0] or "") if cur_b else ""
                            if not (cur_bal_ts and ev_ts and ev_ts < cur_bal_ts):
                                db.execute(
                                    """UPDATE sites SET
                                         last_balance=CASE WHEN ? IS NOT NULL THEN ? ELSE last_balance END,
                                         last_balance_text=CASE WHEN ?<>'' THEN ? ELSE last_balance_text END,
                                         last_balance_currency=CASE WHEN ?<>'' THEN ? ELSE last_balance_currency END,
                                         last_reward_text=CASE WHEN ?<>'' THEN ? ELSE last_reward_text END,
                                         balance_updated_at=?
                                       WHERE id=?""",
                                    (amount, amount, raw_text, raw_text, currency, currency, reward_text, reward_text, ev_ts, site_id),
                                )
                                if reward_text:
                                    db.execute(
                                        "UPDATE daily_tasks SET last_reward_text=? WHERE day=? AND site_id=?",
                                        (reward_text, day, site_id),
                                    )
                            db.execute(
                                """INSERT INTO account_balances(site_id, day, amount, raw_text, currency, source,
                                                                reward_amount, reward_text, created_at)
                                   VALUES(?,?,?,?,?,?,?,?,?)
                                   ON CONFLICT(site_id, day) DO UPDATE SET
                                     amount=COALESCE(excluded.amount, account_balances.amount),
                                     raw_text=CASE WHEN excluded.raw_text<>'' THEN excluded.raw_text ELSE account_balances.raw_text END,
                                     currency=CASE WHEN excluded.currency<>'' THEN excluded.currency ELSE account_balances.currency END,
                                     source=excluded.source,
                                     reward_amount=COALESCE(excluded.reward_amount, account_balances.reward_amount),
                                     reward_text=CASE WHEN excluded.reward_text<>'' THEN excluded.reward_text ELSE account_balances.reward_text END,
                                     created_at=excluded.created_at
                                   WHERE excluded.created_at >= account_balances.created_at""",
                                (site_id, day, amount, raw_text, currency, source, reward_amount, reward_text, ev_ts),
                            )

                elif kind == "site_health_updated":
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    status = str(payload.get("status") or "").strip()
                    reason = str(payload.get("reason") or "").strip()
                    if site_name:
                        site_id = self._ensure_site_in_tx(db, site_name, panel_ts, node=clean_node)
                        if site_id is not None:
                            deterministic = {"dead_url", "blocked", "business_ineligible", "feature_unavailable"}
                            curr = db.execute("SELECT failures,last_reason FROM site_health WHERE site_id=?", (site_id,)).fetchone()
                            if status in {"OK", "ALREADY"}:
                                next_status, failures, next_reason = "active", 0, ""
                            elif reason in deterministic:
                                prev_f = int(curr[0]) if curr else 0
                                prev_r = str(curr[1]) if curr else ""
                                failures = prev_f + 1 if prev_r == reason else 1
                                next_status = "suppressed" if failures >= 2 else "active"
                                next_reason = reason
                            else:
                                next_status, failures, next_reason = "active", 0, ""
                            db.execute(
                                """INSERT INTO site_health(site_id,status,failures,last_reason,updated_at) VALUES(?,?,?,?,?)
                                   ON CONFLICT(site_id) DO UPDATE SET
                                     status=excluded.status,failures=excluded.failures,last_reason=excluded.last_reason,updated_at=excluded.updated_at""",
                                (site_id, next_status, failures, next_reason, panel_ts),
                            )

                elif kind == "credential_ref_upserted":
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    ref = str(payload.get("ref") or "").strip()
                    cred_kind = str(payload.get("kind") or "token").strip().lower() or "token"
                    label = str(payload.get("label") or "").strip()
                    if site_name and ref:
                        site_id = self._ensure_site_in_tx(db, site_name, panel_ts, node=clean_node)
                        if site_id is not None:
                            db.execute(
                                """INSERT INTO credentials(ref, site_id, kind, label, updated_at)
                                   VALUES(?,?,?,?,?)
                                   ON CONFLICT(ref) DO UPDATE SET
                                     site_id=excluded.site_id, kind=excluded.kind,
                                     label=excluded.label, updated_at=excluded.updated_at""",
                                (ref, site_id, cred_kind, label, panel_ts),
                            )
                            db.execute(
                                "UPDATE sites SET credential_ref=?, updated_at=? WHERE id=?",
                                (ref, panel_ts, site_id),
                            )

                elif kind == "credential_ref_deleted":
                    ref = str(payload.get("ref") or "").strip()
                    if ref:
                        db.execute(
                            "UPDATE sites SET credential_ref=NULL, updated_at=? WHERE credential_ref=?",
                            (panel_ts, ref),
                        )
                        db.execute("DELETE FROM credentials WHERE ref=?", (ref,))

                elif kind == "run_recorded":
                    day = str(payload.get("day") or "").strip()
                    source = str(payload.get("source") or "sync").strip()
                    exit_code = int(payload.get("exit_code") or 0)
                    reason = str(payload.get("reason") or "").strip()
                    cdp = payload.get("cdp") if isinstance(payload.get("cdp"), dict) else {}
                    started_at = str(payload.get("started_at") or ev_ts)
                    finished_at = str(payload.get("finished_at") or ev_ts)
                    items = payload.get("items") if isinstance(payload.get("items"), list) else []
                    if day:
                        cur = db.execute(
                            "INSERT INTO runs(day,source,started_at,finished_at,exit_code,reason,cdp_json) VALUES(?,?,?,?,?,?,?)",
                            (day, source, started_at, finished_at, exit_code, reason, json.dumps(cdp, ensure_ascii=False)),
                        )
                        run_id = int(cur.lastrowid)
                        for it in items:
                            if not isinstance(it, dict):
                                continue
                            s_name = str(it.get("site_name") or it.get("site") or "").strip()
                            site_row = db.execute("SELECT id FROM sites WHERE name=?", (s_name,)).fetchone() if s_name else None
                            ev_json = it.get("evidence_json")
                            if not isinstance(ev_json, str):
                                ev_json = json.dumps(ev_json or {}, ensure_ascii=False)
                            db.execute(
                                """INSERT INTO run_items(run_id,site_id,site_name,status,stage,reason,provider,
                                       latency_ms,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    run_id, site_row[0] if site_row else None, s_name,
                                    str(it.get("status") or "FAIL"), str(it.get("stage") or ""),
                                    str(it.get("reason") or ""), str(it.get("provider") or ""),
                                    int(it.get("latency_ms") or 0), ev_json, panel_ts,
                                ),
                            )

                elif kind == "site_deleted":
                    site_name = str(payload.get("site") or payload.get("name") or "").strip()
                    if site_name:
                        site_row = db.execute("SELECT id FROM sites WHERE name=?", (site_name,)).fetchone()
                        if site_row:
                            sid = int(site_row[0])
                            db.execute("UPDATE run_items SET site_id=NULL WHERE site_id=?", (sid,))
                            db.execute("DELETE FROM daily_tasks WHERE site_id=?", (sid,))
                            db.execute("DELETE FROM site_health WHERE site_id=?", (sid,))
                            db.execute("DELETE FROM credentials WHERE site_id=?", (sid,))
                            db.execute("DELETE FROM account_balances WHERE site_id=?", (sid,))
                            db.execute("DELETE FROM sites WHERE id=?", (sid,))
                        db.execute(
                            """INSERT INTO deleted_sites(name, deleted_at, reason)
                               VALUES(?, ?, 'sync_delete')
                               ON CONFLICT(name) DO UPDATE SET deleted_at=excluded.deleted_at""",
                            (site_name, panel_ts),
                        )

                elif kind == "day_materialized":
                    day = str(payload.get("day") or "").strip()
                    if day:
                        db.execute(
                            """INSERT OR IGNORE INTO daily_tasks(day,site_id,status,source,obsidian_name,updated_at)
                               SELECT ?,id,'pending','system',name,? FROM sites
                               WHERE enabled=1 AND node=?""",
                            (day, ev_ts, clean_node),
                        )

                elif kind == "ai_inspection_recorded":
                    db.execute(
                        """INSERT INTO ai_inspections(day, source, model, prompt_tokens, completion_tokens,
                                                      latency_ms, status, summary, structured_json, remediation_log, created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            str(payload.get("day") or ""), str(payload.get("source") or "cron"),
                            str(payload.get("model") or ""), int(payload.get("prompt_tokens") or 0),
                            int(payload.get("completion_tokens") or 0), int(payload.get("latency_ms") or 0),
                            str(payload.get("status") or "ok"), str(payload.get("summary") or ""),
                            str(payload.get("structured_json") or "{}"),
                            str(payload.get("remediation_log") or "[]"), panel_ts,
                        ),
                    )
                else:
                    handled = False

                if not handled:
                    skipped_unknown += 1
                    logger.warning("skipping unknown sync event kind=%s event_id=%s", kind, event_id)
                    continue

                db.execute(
                    "INSERT INTO sync_ingest_log(event_id, node, kind, applied_at) VALUES(?,?,?,?)",
                    (event_id, clean_node, kind, now),
                )
                acked.append(event_id)
                applied += 1

        return {
            "ok": True,
            "applied": applied,
            "skipped_duplicate": skipped_duplicate,
            "skipped_unknown": skipped_unknown,
            "acked_event_ids": acked,
        }

    def export_node_delta(
        self,
        node: str,
        *,
        since: str = "",
        day: str = "",
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        """Export panel-side mutations relevant to `node` since optional ISO timestamp."""
        clean_node = str(node or "").strip()
        since_ts = str(since or "").strip()
        day_str = str(day or "").strip() or datetime.now().strftime("%Y-%m-%d")
        server_time = self.now()
        with self.connect() as db:
            node_filter = "node=?" if clean_node else "1=1"
            node_params = (clean_node,) if clean_node else ()
            task_node_filter = "s.node=?" if clean_node else "1=1"
            if since_ts:
                site_rows = db.execute(
                    f"""SELECT name, url, provider, enabled, checkin_mode, tags, COALESCE(node,'') node, updated_at
                        FROM sites WHERE {node_filter} AND updated_at >= ?""",
                    (*node_params, since_ts),
                ).fetchall()
                task_rows = db.execute(
                    f"""SELECT s.name, dt.day, dt.status, dt.source, dt.last_reason, dt.updated_at
                        FROM daily_tasks dt JOIN sites s ON s.id=dt.site_id
                        WHERE {task_node_filter} AND dt.updated_at >= ?""",
                    (*node_params, since_ts),
                ).fetchall()
                del_rows = db.execute(
                    "SELECT name, deleted_at, reason FROM deleted_sites WHERE deleted_at >= ?",
                    (since_ts,),
                ).fetchall()
                cfg_rows = db.execute(
                    "SELECT key, value, updated_at FROM system_config WHERE updated_at >= ?",
                    (since_ts,),
                ).fetchall()
            else:
                site_rows = db.execute(
                    f"""SELECT name, url, provider, enabled, checkin_mode, tags, COALESCE(node,'') node, updated_at
                        FROM sites WHERE {node_filter}""",
                    node_params,
                ).fetchall()
                task_rows = db.execute(
                    f"""SELECT s.name, dt.day, dt.status, dt.source, dt.last_reason, dt.updated_at
                        FROM daily_tasks dt JOIN sites s ON s.id=dt.site_id
                        WHERE dt.day=? AND {task_node_filter}""",
                    (day_str, *node_params),
                ).fetchall()
                del_rows = db.execute("SELECT name, deleted_at, reason FROM deleted_sites").fetchall()
                cfg_rows = db.execute("SELECT key, value, updated_at FROM system_config").fetchall()
        filtered_cfgs = [
            dict(r) for r in cfg_rows
            if include_secrets or str(r["key"]) not in _EXPORT_OMITTED_CONFIG_KEYS
        ]
        return {
            "ok": True,
            "node": clean_node,
            "day": day_str,
            "server_time": server_time,
            "sites": [dict(r) for r in site_rows],
            "tasks": [dict(r) for r in task_rows],
            "deleted_sites": [dict(r) for r in del_rows],
            "configs": filtered_cfgs,
        }

    def apply_panel_delta(self, delta: dict[str, Any]) -> dict[str, int]:
        """Apply incremental panel mutations locally on an executor node DB."""
        if not isinstance(delta, dict):
            return {"sites": 0, "tasks": 0, "deleted": 0, "configs": 0}
        now = self.now()
        counts = {"sites": 0, "tasks": 0, "deleted": 0, "configs": 0}
        with self.connect(immediate=True) as db:
            for d_item in delta.get("deleted_sites") or []:
                s_name = str(d_item.get("name") or "").strip() if isinstance(d_item, dict) else ""
                if not s_name:
                    continue
                site_row = db.execute("SELECT id FROM sites WHERE name=?", (s_name,)).fetchone()
                if site_row:
                    sid = int(site_row[0])
                    db.execute("UPDATE run_items SET site_id=NULL WHERE site_id=?", (sid,))
                    db.execute("DELETE FROM daily_tasks WHERE site_id=?", (sid,))
                    db.execute("DELETE FROM site_health WHERE site_id=?", (sid,))
                    db.execute("DELETE FROM credentials WHERE site_id=?", (sid,))
                    db.execute("DELETE FROM account_balances WHERE site_id=?", (sid,))
                    db.execute("DELETE FROM sites WHERE id=?", (sid,))
                db.execute(
                    """INSERT INTO deleted_sites(name, deleted_at, reason)
                       VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET deleted_at=excluded.deleted_at""",
                    (s_name, str(d_item.get("deleted_at") or now), str(d_item.get("reason") or "panel_delete")),
                )
                counts["deleted"] += 1

            for s_item in delta.get("sites") or []:
                if not isinstance(s_item, dict):
                    continue
                s_name = str(s_item.get("name") or "").strip()
                if not s_name:
                    continue
                s_upd = str(s_item.get("updated_at") or now)
                tomb = db.execute("SELECT deleted_at FROM deleted_sites WHERE name=?", (s_name,)).fetchone()
                allow_resurrect = bool(
                    tomb is not None
                    and int(s_item.get("enabled") if s_item.get("enabled") is not None else 1) == 1
                    and s_upd > str(tomb[0] or "")
                )
                sid = self._ensure_site_in_tx(
                    db,
                    s_name,
                    s_upd,
                    url=str(s_item.get("url") or ""),
                    provider=str(s_item.get("provider") or "legacy_browser"),
                    node=str(s_item.get("node") or ""),
                    checkin_mode=str(s_item.get("checkin_mode") or ""),
                    tags=str(s_item["tags"]) if "tags" in s_item and s_item["tags"] is not None else None,
                    enabled=s_item.get("enabled"),
                    allow_tombstoned=allow_resurrect,
                )
                if sid is not None:
                    counts["sites"] += 1

            for t_item in delta.get("tasks") or []:
                if not isinstance(t_item, dict):
                    continue
                s_name = str(t_item.get("name") or "").strip()
                day = str(t_item.get("day") or "").strip()
                status = str(t_item.get("status") or "").strip()
                t_ts = str(t_item.get("updated_at") or now)
                if not s_name or not day or not status:
                    continue
                site_row = db.execute("SELECT id FROM sites WHERE name=?", (s_name,)).fetchone()
                if not site_row:
                    continue
                sid = int(site_row[0])
                cur = db.execute("SELECT updated_at FROM daily_tasks WHERE day=? AND site_id=?", (day, sid)).fetchone()
                if cur is None:
                    db.execute(
                        """INSERT INTO daily_tasks(day,site_id,status,source,obsidian_name,last_reason,updated_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (day, sid, status, str(t_item.get("source") or "panel"), s_name, str(t_item.get("last_reason") or ""), t_ts),
                    )
                    counts["tasks"] += 1
                elif not cur["updated_at"] or t_ts >= str(cur["updated_at"]):
                    db.execute(
                        "UPDATE daily_tasks SET status=?, last_reason=?, updated_at=? WHERE day=? AND site_id=?",
                        (status, str(t_item.get("last_reason") or ""), t_ts, day, sid),
                    )
                    counts["tasks"] += 1

            for c_item in delta.get("configs") or []:
                if not isinstance(c_item, dict):
                    continue
                k = str(c_item.get("key") or "").strip()
                if k:
                    db.execute(
                        """INSERT INTO system_config(key,value,updated_at) VALUES(?,?,?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                           WHERE excluded.updated_at >= system_config.updated_at""",
                        (k, str(c_item.get("value") or ""), str(c_item.get("updated_at") or now)),
                    )
                    counts["configs"] += 1
        return counts


def store_from_env() -> SystemStore:

    return SystemStore(default_db_path())
