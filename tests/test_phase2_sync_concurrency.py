"""Phase 2 tests: schema v11 single-DB sync protocol, HTTP endpoints, dispatch modes, and bounded concurrency."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from argparse import Namespace
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from checkin_core.dispatch import DispatchStore
from checkin_core.dispatch_agent import DispatchAgent
from checkin_core.keychain import FileCredentials
from checkin_core.outbox import EventOutbox, enqueue_best_effort, outbox_enabled
from checkin_core.store import SCHEMA_VERSION, SystemStore
from checkin_core.sync_protocol import (
    current_node_name,
    panel_authority,
    pull_panel_delta,
    push_outbox_events,
    resolve_sync_callback_url,
    sync_mode,
    sync_once_from_env,
)
from checkin_core.web import CheckinWebApp
from checkin_runner import _runtime, engine, task_projection
from checkin_runner.config import CheckinResult
from checkin_runner.models import SiteAdapter


def _build_v10_db(db_path: Path) -> None:
    """Create a minimal v10 schema SQLite DB to verify v10 -> v11 migration."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta(key, value) VALUES ('schema_version', '10');
            CREATE TABLE sites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO sites(name, url, provider, checkin_mode, tags, enabled, created_at, updated_at)
            VALUES ('alpha', 'https://alpha.example.com', 'legacy_browser', 'auto', '', 1, '2026-12-01T08:00:00', '2026-12-01T08:00:00');
            CREATE TABLE daily_tasks (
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
            CREATE TABLE credentials (
                ref TEXT PRIMARY KEY,
                site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                source TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                exit_code INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                cdp_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE run_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
            CREATE TABLE site_health (
                site_id INTEGER PRIMARY KEY REFERENCES sites(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'active',
                failures INTEGER NOT NULL DEFAULT 0,
                last_reason TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE deleted_sites (
                name TEXT PRIMARY KEY,
                deleted_at TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT 'user_delete'
            );
            CREATE TABLE system_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE ai_inspections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'cron',
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                structured_json TEXT NOT NULL DEFAULT '{}',
                remediation_log TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE TABLE account_balances (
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
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_schema_v10_migrates_to_v11(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-v10.db"
    _build_v10_db(db_path)

    store = SystemStore(db_path)
    assert SCHEMA_VERSION >= 11

    with store.connect() as db:
        ver = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert int(ver["value"]) == SCHEMA_VERSION
        cols = {r[1] for r in db.execute("PRAGMA table_info(sites)").fetchall()}
        assert "node" in cols
        tables = {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "outbox_events" in tables
        assert "sync_ingest_log" in tables
        row = db.execute("SELECT name, node FROM sites WHERE name='alpha'").fetchone()
        assert row is not None
        assert row["node"] == ""

    store.update_site_config("alpha", node="mac")
    store.materialize_day("2026-12-07")
    tasks = store.tasks("2026-12-07")
    assert len(tasks) == 1
    assert tasks[0]["site_node"] == "mac"


def test_outbox_lifecycle_and_env_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DAILY_CHECKIN_OUTBOX_ENABLED", raising=False)
    monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "legacy_scp")
    assert outbox_enabled() is False
    monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "events")
    assert outbox_enabled() is True
    monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "legacy_scp")
    monkeypatch.setenv("DAILY_CHECKIN_OUTBOX_ENABLED", "1")
    assert outbox_enabled() is True

    store = SystemStore(tmp_path / "node.db")
    outbox = EventOutbox(store, node="mac")
    e1 = outbox.enqueue("task_result", {"day": "2026-12-07", "site": "s1", "status": "done"})
    e2 = outbox.enqueue("balance_recorded", {"day": "2026-12-07", "site": "s1", "amount": 12.5})
    assert outbox.pending_count() == 2

    batch = outbox.pending(limit=10)
    assert [ev["event_id"] for ev in batch] == [e1, e2]
    assert batch[0]["payload"]["site"] == "s1"

    acked = outbox.ack([e1])
    assert acked == 1
    assert outbox.pending_count() == 1
    assert [ev["event_id"] for ev in outbox.pending()] == [e2]

    pruned = outbox.prune_acked(keep_days=0)
    assert pruned == 1
    assert outbox.pending_count() == 1

    e3 = enqueue_best_effort(store, "day_materialized", {"day": "2026-12-07"}, node="mac")
    assert e3 is not None
    assert outbox.pending_count() == 2


def test_apply_sync_events_all_kinds_and_invariants(tmp_path: Path) -> None:
    panel = SystemStore(tmp_path / "panel.db")
    day = "2026-12-07"

    events = [
        {
            "event_id": "ev-1",
            "kind": "site_upserted",
            "created_at": "2026-12-07T08:00:00",
            "payload": {
                "site": "mac_site",
                "url": "https://mac.example.com",
                "provider": "legacy_browser",
                "checkin_mode": "auto",
                "tags": "vip",
                "day": day,
            },
        },
        {
            "event_id": "ev-2",
            "kind": "catalog_snapshot",
            "created_at": "2026-12-07T08:01:00",
            "payload": {
                "day": day,
                "sites": [
                    {"name": "mac_site", "url": "https://mac.example.com", "enabled": 1},
                    {"name": "mac_two", "url": "https://mac2.example.com", "enabled": 1},
                ],
            },
        },
        {
            "event_id": "ev-3",
            "kind": "task_result",
            "created_at": "2026-12-07T08:05:00",
            "payload": {"day": day, "site": "mac_site", "status": "done", "reason": ""},
        },
        # Older timestamp must NOT regress newer task state
        {
            "event_id": "ev-4",
            "kind": "task_result",
            "created_at": "2026-12-07T08:02:00",
            "payload": {"day": day, "site": "mac_site", "status": "failed", "reason": "stale"},
        },
        {
            "event_id": "ev-5",
            "kind": "balance_recorded",
            "created_at": "2026-12-07T08:05:10",
            "payload": {
                "day": day,
                "site": "mac_site",
                "balance": {"amount": 42.5, "currency": "USD", "raw_text": "$42.50", "source": "api"},
            },
        },
        # Non-finite amount should safely drop numeric value without crashing
        {
            "event_id": "ev-6",
            "kind": "balance_recorded",
            "created_at": "2026-12-07T08:05:15",
            "payload": {
                "day": day,
                "site": "mac_two",
                "balance": {"amount": float("nan"), "raw_text": "N/A"},
            },
        },
        {
            "event_id": "ev-7",
            "kind": "site_health_updated",
            "created_at": "2026-12-07T08:05:20",
            "payload": {"site": "mac_two", "status": "FAIL", "reason": "dead_url"},
        },
        {
            "event_id": "ev-8",
            "kind": "site_health_updated",
            "created_at": "2026-12-07T08:05:30",
            "payload": {"site": "mac_two", "status": "FAIL", "reason": "dead_url"},
        },
        {
            "event_id": "ev-9",
            "kind": "run_recorded",
            "created_at": "2026-12-07T08:06:00",
            "payload": {
                "day": day,
                "source": "cron",
                "exit_code": 0,
                "reason": "ok",
                "items": [{"site_name": "mac_site", "status": "OK", "latency_ms": 1200}],
            },
        },
        {
            "event_id": "ev-10",
            "kind": "day_materialized",
            "created_at": "2026-12-07T08:06:30",
            "payload": {"day": "2026-12-08"},
        },
        {
            "event_id": "ev-11",
            "kind": "ai_inspection_recorded",
            "created_at": "2026-12-07T08:07:00",
            "payload": {
                "day": day,
                "model": "gpt-4o-mini",
                "status": "ok",
                "summary": "all good",
            },
        },
    ]

    res1 = panel.apply_sync_events("mac", events)
    assert res1["applied"] == 11
    assert res1["skipped_duplicate"] == 0
    assert len(res1["acked_event_ids"]) == 11

    # Duplicate replay is strictly idempotent
    res2 = panel.apply_sync_events("mac", events)
    assert res2["applied"] == 0
    assert res2["skipped_duplicate"] == 11
    assert res2["acked_event_ids"] == res1["acked_event_ids"]

    snap = panel.snapshot(day, materialize=False)
    by_name = {t["name"]: t for t in snap["tasks"]}
    assert by_name["mac_site"]["status"] == "done"
    assert by_name["mac_site"]["site_node"] == "mac"
    assert by_name["mac_site"]["last_balance"] == pytest.approx(42.5)
    assert by_name["mac_two"]["site_health_status"] == "suppressed"
    assert panel.get_latest_ai_inspection(day)["summary"] == "all good"
    assert len(panel.tasks("2026-12-08")) == 2

    # Site deletion cleans rows and records tombstone
    del_res = panel.apply_sync_events(
        "mac",
        [{"event_id": "ev-del", "kind": "site_deleted", "payload": {"site": "mac_two"}}],
    )
    assert del_res["applied"] == 1
    assert "mac_two" not in {t["name"] for t in panel.tasks(day)}
    assert "mac_two" in panel.get_deleted_site_names()


def test_panel_delta_export_and_apply_roundtrip(tmp_path: Path) -> None:
    panel = SystemStore(tmp_path / "panel.db")
    win_store = SystemStore(tmp_path / "win.db")
    day = "2026-12-07"

    win_store.upsert_task(day, "win_a", "https://wa.example.com", status="pending", node="win")
    win_store.upsert_task(day, "obsolete_win", "https://old.example.com", status="pending", node="win")

    panel.upsert_task(day, "win_a", "https://wa.example.com", status="done", node="win")
    panel.upsert_task(day, "win_b", "https://wb.example.com", status="pending", node="win")
    panel.upsert_task(day, "mac_only", "https://ma.example.com", status="done", node="mac")
    panel.upsert_task(day, "obsolete_win", "https://old.example.com", status="pending", node="win")
    panel.set_config("site_timeout_s", "90")
    panel.delete_site("obsolete_win")

    delta = panel.export_node_delta("win", day=day)
    site_names = {s["name"] for s in delta["sites"]}
    assert site_names == {"win_a", "win_b"}
    assert "mac_only" not in site_names
    assert "obsolete_win" in {d["name"] for d in delta["deleted_sites"]}

    stats = win_store.apply_panel_delta(delta)
    assert stats["sites"] == 2
    assert stats["deleted"] >= 1
    win_tasks = {t["name"]: t for t in win_store.tasks(day)}
    assert win_tasks["win_a"]["status"] == "done"
    assert "win_b" in win_tasks
    assert "obsolete_win" not in win_tasks
    assert win_store.get_config("site_timeout_s") == "90"


def test_http_single_db_sync_and_unified_panel_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.request
    import urllib.error

    monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_MODE", "remote")
    monkeypatch.setenv("DAILY_CHECKIN_PANEL_AUTHORITY", "single_db")
    monkeypatch.setenv("DAILY_CHECKIN_DATA_DIR", str(tmp_path / "panel_data"))
    monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_DB", str(tmp_path / "panel_data" / "dispatch.db"))
    monkeypatch.setenv("DAILY_CHECKIN_NO_AUTH", "1")

    panel_store = SystemStore(tmp_path / "panel_data" / "system.db")
    creds = FileCredentials(tmp_path / "panel_data" / "creds.json")
    app = CheckinWebApp(store=panel_store, credentials=creds, require_auth=False)
    tok_mac = app.dispatch.add_node("mac", "http://127.0.0.1:18766")
    tok_win = app.dispatch.add_node("win", "http://127.0.0.1:18767")
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.handler())
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        # Unauthenticated sync endpoints must fail with 401
        bad_req = urllib.request.Request(
            f"{base_url}/api/sync/events",
            data=json.dumps({"events": []}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Node-Token": "wrong"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc_info.value.code == 401

        mac_store = SystemStore(tmp_path / "mac.db")
        win_store = SystemStore(tmp_path / "win.db")
        day = time.strftime("%Y-%m-%d")

        mac_outbox = EventOutbox(mac_store, node="mac")
        mac_outbox.enqueue(
            "site_upserted",
            {"site": "mac_one", "url": "https://m1.example.com", "day": day},
        )
        mac_outbox.enqueue(
            "task_result",
            {"site": "mac_one", "day": day, "status": "done", "reason": ""},
        )
        win_outbox = EventOutbox(win_store, node="win")
        win_outbox.enqueue(
            "site_upserted",
            {"site": "win_one", "url": "https://w1.example.com", "day": day},
        )

        res_mac = push_outbox_events(base_url, tok_mac, "mac", mac_outbox)
        res_win = push_outbox_events(base_url, tok_win, "win", win_outbox)
        assert res_mac["acked"] == 2
        assert res_win["acked"] == 1
        assert mac_outbox.pending_count() == 0
        assert win_outbox.pending_count() == 0

        # Panel /api/state serves unified rows directly from single authoritative DB
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        assert state["dispatch"]["authority"] == "single_db"
        by_name = {row["name"]: row for row in state["tasks"]}
        assert by_name["mac_one"]["node"] == "mac"
        assert by_name["mac_one"]["status"] == "done"
        assert by_name["win_one"]["node"] == "win"
        assert by_name["win_one"]["status"] == "pending"

        # Panel manual complete writes single DB directly + enqueues propagation
        complete_req = urllib.request.Request(
            f"{base_url}/api/tasks/complete",
            data=json.dumps({"name": "win_one", "day": day}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": app.csrf},
            method="POST",
        )
        with urllib.request.urlopen(complete_req, timeout=5) as resp:
            comp_data = json.loads(resp.read().decode("utf-8"))
        assert comp_data["ok"] is True
        assert comp_data["status"] == "done"
        assert comp_data["node"] == "win"

        # Win node pulls panel delta and sees manual completion
        pull_res = pull_panel_delta(base_url, tok_win, "win", win_store, day=day)
        assert pull_res["ok"] is True
        win_rows = {row["name"]: row for row in win_store.tasks(day)}
        assert win_rows["win_one"]["status"] == "done"
    finally:
        server.shutdown()
        server.server_close()


def test_dispatch_agent_sync_db_respects_sync_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import urlparse

    data_dir = tmp_path / "agent_data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "system.db"
    monkeypatch.setenv("DAILY_CHECKIN_DB", str(db_path))
    monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "events")
    monkeypatch.setenv("DAILY_CHECKIN_PANEL_AUTHORITY", "single_db")
    monkeypatch.setenv("DAILY_CHECKIN_NODE_NAME", "win")

    store = SystemStore(db_path)
    enqueue_best_effort(
        store,
        "site_upserted",
        {"site": "win_demo", "url": "https://wd.example.com", "day": "2026-12-07"},
        node="win",
    )

    received: list[tuple[str, dict]] = []

    class _SyncStubHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8"))
            received.append((self.path, body))
            acked = [ev["event_id"] for ev in body.get("events", [])]
            raw = json.dumps({"ok": True, "acked_event_ids": acked}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/sync/pull":
                raw = json.dumps(
                    {"ok": True, "sites": [], "tasks": [], "configs": {}, "deleted_sites": []}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SyncStubHandler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_BIND", "127.0.0.1")
        monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_PORT", "0")
        monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_TOKEN", "tok-win")
        monkeypatch.setenv(
            "DAILY_CHECKIN_DISPATCH_CALLBACK_URL", f"http://127.0.0.1:{srv.server_port}"
        )

        agent = DispatchAgent()
        scp_calls: list[list[str]] = []
        monkeypatch.setattr(agent, "_run_sync_command", lambda cmd, timeout_s=120: scp_calls.append(cmd))

        agent._sync_db()
        assert len(received) == 1
        assert received[0][1]["node"] == "win"
        assert EventOutbox(store, node="win").pending_count() == 0
        assert scp_calls == []  # events mode must skip legacy scp

        # dual mode emits events AND runs legacy sync script
        monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "dual")
        agent._sync_db()
        assert len(scp_calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_concurrency_helpers_cli_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert engine.clamp_concurrency(0) == 1
    assert engine.clamp_concurrency(-3) == 1
    assert engine.clamp_concurrency(3) == 3
    assert engine.clamp_concurrency(16) == 4
    assert engine.clamp_concurrency("bad") == 1

    assert engine.is_concurrency_safe(SiteAdapter("a", "https://a.example.com", kind="browser")) is True
    assert engine.is_concurrency_safe(SiteAdapter("b", "https://b.example.com", kind="newapi_profile")) is True
    assert engine.is_concurrency_safe(
        SiteAdapter("c", "https://c.example.com", kind="browser", use_native_click=True)
    ) is False
    assert engine.is_concurrency_safe(SiteAdapter("d", "https://d.example.com", kind="xmiaom")) is False
    assert engine.is_concurrency_safe(SiteAdapter("e", "https://e.example.com", kind="pool")) is False

    args = engine.parse_cli_args(["--concurrency", "3", "--only", "alpha"])
    assert args.concurrency == 3

    monkeypatch.setenv("DAILY_CHECKIN_LOG_DIR", str(tmp_path / "logs"))
    _runtime.reload_env()
    task_projection.write_last_run_status(
        exit_code=0,
        cdp={"http": "http://127.0.0.1:9222"},
        results=[CheckinResult(status="OK", site="alpha", detail="signed", latency_ms=250)],
        telemetry={"concurrency": 3, "parallel_sites": 1, "total_ms": 300},
    )
    saved = json.loads((tmp_path / "logs" / "last-attempt.json").read_text(encoding="utf-8"))
    assert saved["telemetry"]["concurrency"] == 3
    assert saved["telemetry"]["parallel_sites"] == 1


def test_runner_bounded_concurrency_and_outbox_emission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "data" / "system.db"
    monkeypatch.setenv("DAILY_CHECKIN_DB", str(db_path))
    monkeypatch.setenv("DAILY_CHECKIN_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "events")
    monkeypatch.delenv("DAILY_CHECKIN_DISPATCH_CALLBACK_URL", raising=False)
    monkeypatch.delenv("DAILY_CHECKIN_DISPATCH_TOKEN", raising=False)
    _runtime.reload_env()

    today = time.strftime("%Y-%m-%d")
    task_file = tmp_path / f"{today}.md"
    task_file.write_text(
        "\n".join(
            [
                "- [ ] #task #日常 [s1](https://s1.example.com)",
                "- [ ] #task #日常 [s2](https://s2.example.com)",
                "- [ ] #task #日常 [s3](https://s3.example.com)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    adapters = {
        "s1": SiteAdapter("s1", "https://s1.example.com", kind="browser"),
        "s2": SiteAdapter("s2", "https://s2.example.com", kind="browser"),
        "s3": SiteAdapter("s3", "https://s3.example.com", kind="browser"),
    }

    store = SystemStore(db_path)
    for ad in adapters.values():
        store.upsert_task(today, ad.name, ad.url, status="pending", node=current_node_name())

    class _FakeBrowser:
        contexts: list = []

    class _FakeHolder:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def stop(self):
            pass

    monkeypatch.setattr(engine, "discover_cdp_endpoint", lambda **kw: {"http": "http://127.0.0.1:9222", "headless": False})
    monkeypatch.setattr(engine, "PlaywrightHolder", _FakeHolder)
    monkeypatch.setattr(engine, "safe_connect", lambda p: asyncio.sleep(0, result=_FakeBrowser()))
    monkeypatch.setattr(engine, "ensure_connected", lambda p, b, ep: asyncio.sleep(0, result=(b, False)))
    monkeypatch.setattr(engine, "page_ids", lambda b: set())

    tab_seq = 0

    async def fake_open_tab():
        nonlocal tab_seq
        tab_seq += 1
        return f"tab-{tab_seq}"

    async def fake_find_page(browser, tab_id, pre):
        return SimpleNamespace(url="https://example.com")

    active_now = 0
    max_active = 0

    async def fake_checkin_on_page(page, adapter, browser=None):
        nonlocal active_now, max_active
        active_now += 1
        max_active = max(max_active, active_now)
        try:
            await asyncio.sleep(0.65)
            return CheckinResult(status="OK", site=adapter.name, detail=f"ok:{adapter.name}")
        finally:
            active_now -= 1

    async def fake_noop(*args, **kwargs):
        return 0

    monkeypatch.setattr(engine, "silent_open_tab", fake_open_tab)
    monkeypatch.setattr(engine, "find_temp_page", fake_find_page)
    monkeypatch.setattr(engine, "checkin_on_page", fake_checkin_on_page)
    monkeypatch.setattr(engine, "close_extra_pages", fake_noop)
    monkeypatch.setattr(engine, "silent_close_tab", fake_noop)
    monkeypatch.setattr(engine, "safe_disconnect", fake_noop)
    monkeypatch.setattr(engine, "SITE_ADAPTERS", list(adapters.values()))
    monkeypatch.setattr(engine, "resolve_site", lambda name, url: adapters.get(name))

    ec = asyncio.run(
        engine.run(
            [
                "--task-file",
                str(task_file),
                "--site-timeout",
                "30",
                "--batch-timeout",
                "120",
                "--concurrency",
                "3",
            ]
        )
    )
    assert ec == 0
    assert max_active >= 2  # verified parallel execution occurred

    saved = json.loads((tmp_path / "logs" / "last-attempt.json").read_text(encoding="utf-8"))
    assert saved["ok"] == 3
    assert saved["telemetry"]["concurrency"] == 3
    assert saved["telemetry"]["parallel_sites"] == 3
    assert saved["telemetry"]["serial_sites"] == 0
    assert saved["telemetry"]["outbox_enqueued"] >= 7  # 3*(task_result+health) + run_recorded

    pending_events = EventOutbox(store).pending(limit=20)
    kinds = {ev["kind"] for ev in pending_events}
    assert {"task_result", "site_health_updated", "run_recorded"}.issubset(kinds)

    run_ev = next(ev for ev in pending_events if ev["kind"] == "run_recorded")
    run_payload = run_ev["payload"]
    assert run_payload.get("started_at")
    assert run_payload.get("finished_at")
    assert len(run_payload.get("items") or []) == 3
    for it in run_payload["items"]:
        ev_obj = json.loads(it["evidence_json"])
        assert "action" in ev_obj and "confirmation" in ev_obj

    panel_store = SystemStore(tmp_path / "panel-sync-replay.db")
    apply_res = panel_store.apply_sync_events("mac", pending_events)
    assert apply_res["ok"] is True
    with panel_store.connect() as db:
        ri_rows = db.execute("SELECT site_name, status, evidence_json FROM run_items ORDER BY site_name").fetchall()
        assert [r["site_name"] for r in ri_rows] == ["s1", "s2", "s3"]
        assert all(
            json.loads(r["evidence_json"]).get("attribution") == "legacy_unknown"
            and json.loads(r["evidence_json"]).get("projection_status") == "succeeded"
            for r in ri_rows
        )


def test_push_outbox_events_splits_batches_by_byte_budget(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler

    seen_batches: list[list[str]] = []

    class _ChunkedSyncHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length else b"{}"
            assert len(raw_body) <= 500
            body = json.loads(raw_body.decode("utf-8"))
            ids = [ev["event_id"] for ev in body.get("events", [])]
            seen_batches.append(ids)
            raw = json.dumps({"ok": True, "acked_event_ids": ids}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    store = SystemStore(tmp_path / "chunked.db")
    outbox = EventOutbox(store, node="mac")
    for idx in range(5):
        outbox.enqueue(
            "run_recorded",
            {"day": "2026-12-08", "source": "cli", "items": [{"site_name": f"s{idx}", "pad": "x" * 120}]},
        )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ChunkedSyncHandler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        res = push_outbox_events(
            f"http://127.0.0.1:{srv.server_port}",
            "tok-test",
            "mac",
            outbox,
            max_batch_bytes=500,
        )
        assert res["ok"] is True
        assert res["pushed"] == 5
        assert res["acked"] == 5
        assert res["remaining"] == 0
        assert len(seen_batches) >= 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_resolve_sync_callback_url_sync_once_and_script_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import BaseHTTPRequestHandler
    from urllib.parse import urlparse

    class _SyncHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8"))
            acked = [ev["event_id"] for ev in body.get("events", [])]
            raw = json.dumps({"ok": True, "acked_event_ids": acked}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if urlparse(self.path).path == "/api/sync/pull":
                raw = json.dumps(
                    {"ok": True, "sites": [], "tasks": [], "configs": [], "deleted_sites": []}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SyncHandler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        resolved = resolve_sync_callback_url("https://panel.example.com", str(srv.server_port))
        assert resolved == f"http://127.0.0.1:{srv.server_port}"
        fallback = resolve_sync_callback_url("https://panel.example.com", "1")
        assert fallback in ("https://panel.example.com", "http://127.0.0.1:1")

        db_path = tmp_path / "sync-cli.db"
        store = SystemStore(db_path)
        store.upsert_task("2026-12-07", "demo", "https://demo.example.com", node="win")
        monkeypatch.setenv("DAILY_CHECKIN_DB", str(db_path))
        monkeypatch.setenv("DAILY_CHECKIN_SYNC_MODE", "events")
        monkeypatch.setenv("DAILY_CHECKIN_NODE_NAME", "win")
        monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_TOKEN", "tok-test")
        monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_CALLBACK_URL", "https://panel.example.com")
        monkeypatch.setenv("DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT", str(srv.server_port))
        enqueue_best_effort(store, "day_materialized", {"day": "2026-12-07"}, node="win")

        res = sync_once_from_env()
        assert res["ok"] is True
        assert res["callback"] == f"http://127.0.0.1:{srv.server_port}"
        assert res["push"]["acked"] == 1
        assert EventOutbox(store, node="win").pending_count() == 0
    finally:
        srv.shutdown()
        srv.server_close()

    root = Path(__file__).resolve().parents[1]
    mac_sync = (root / "scripts" / "sync-db-to-panel-mac.sh").read_text(encoding="utf-8")
    win_sync = (root / "scripts" / "sync-db-to-panel.ps1").read_text(encoding="utf-8")
    assert "SYNC_MODE_NORM" in mac_sync
    assert "checkin_core.sync_protocol" in mac_sync
    assert 'PANEL_AUTH_NORM" == "single_db"' in mac_sync
    assert "exit 2" in mac_sync
    assert "|| cp " not in mac_sync
    assert "$SyncModeNorm" in win_sync
    assert "checkin_core.sync_protocol" in win_sync
    assert '$PanelAuthNorm -eq "single_db"' in win_sync
    assert "Copy-Item -Force" not in win_sync


def test_import_obsidian_backfills_node_and_preserves_daily_task_ts(tmp_path: Path) -> None:
    store = SystemStore(tmp_path / "obs.db")
    day = "2026-12-08"
    obs_file = tmp_path / "daily.md"
    obs_file.write_text("- [ ] [alpha](https://alpha.example.com)\n", encoding="utf-8")

    # Pre-existing site with empty node gets backfilled cleanly
    store.upsert_site("alpha", url="https://alpha.example.com", node="")
    store.import_obsidian_tasks(
        day,
        [("alpha", "https://alpha.example.com", False)],
        str(obs_file),
        node="mac",
    )
    with store.connect() as db:
        site_row = db.execute("SELECT node FROM sites WHERE name='alpha'").fetchone()
        dt1 = db.execute(
            "SELECT dt.updated_at FROM daily_tasks dt JOIN sites s ON s.id=dt.site_id WHERE dt.day=? AND s.name='alpha'",
            (day,),
        ).fetchone()
    assert site_row["node"] == "mac"

    time.sleep(0.02)
    store.import_obsidian_tasks(
        day,
        [("alpha", "https://alpha.example.com", False)],
        str(obs_file),
        node="mac",
    )
    with store.connect() as db:
        dt2 = db.execute(
            "SELECT dt.updated_at FROM daily_tasks dt JOIN sites s ON s.id=dt.site_id WHERE dt.day=? AND s.name='alpha'",
            (day,),
        ).fetchone()
    assert dt2["updated_at"] == dt1["updated_at"]


def test_apply_panel_delta_resurrects_newer_site_and_clears_tags(tmp_path: Path) -> None:
    exec_store = SystemStore(tmp_path / "exec.db")
    exec_store.upsert_site("zombie", url="https://z.example.com", node="mac")
    exec_store.update_site_config("zombie", tags="vip")
    exec_store.delete_site("zombie")

    exec_store.apply_panel_delta(
        {
            "deleted_sites": [],
            "sites": [
                {
                    "name": "zombie",
                    "url": "https://z2.example.com",
                    "provider": "newapi",
                    "enabled": 1,
                    "checkin_mode": "auto",
                    "tags": "fresh",
                    "node": "mac",
                    "updated_at": "2099-01-01T00:00:00",
                }
            ],
            "tasks": [],
            "configs": [],
        }
    )
    with exec_store.connect() as db:
        zombie_row = db.execute("SELECT url, tags FROM sites WHERE name='zombie'").fetchone()
    assert zombie_row is not None
    assert "zombie" not in exec_store.get_deleted_site_names()

    panel = SystemStore(tmp_path / "panel.db")
    panel.upsert_site("tag_site", url="https://t.example.com", node="mac")
    panel.update_site_config("tag_site", tags="vip,manual")
    panel.apply_sync_events(
        "mac",
        [
            {
                "event_id": "ev-clear-tags",
                "kind": "site_upserted",
                "created_at": "2099-01-01T00:00:00",
                "payload": {"site": "tag_site", "url": "https://t.example.com", "tags": ""},
            }
        ],
    )
    with panel.connect() as db:
        tag_row = db.execute("SELECT tags FROM sites WHERE name='tag_site'").fetchone()
    assert tag_row["tags"] == ""


def test_apply_sync_events_delayed_outbox_unknown_kind_and_prune_acked(tmp_path: Path) -> None:
    panel = SystemStore(tmp_path / "panel.db")
    day = "2026-12-08"
    panel.upsert_site("delay_site", url="https://d.example.com", node="mac")
    panel.materialize_day(day)

    # Delayed task_result earlier than materialize_day(now) still updates system pending scaffolding
    res_delay = panel.apply_sync_events(
        "mac",
        [
            {
                "event_id": "ev-delay-1",
                "kind": "task_result",
                "created_at": "2020-01-01T08:00:00",
                "payload": {"day": day, "site": "delay_site", "status": "done", "reason": "delayed_ok"},
            },
            {
                "event_id": "ev-bal-new",
                "kind": "balance_recorded",
                "created_at": "2026-12-08T08:05:00",
                "payload": {
                    "day": day,
                    "site": "delay_site",
                    "balance": {"amount": 20.0, "currency": "USD", "raw_text": "$20.00"},
                },
            },
            {
                "event_id": "ev-bal-stale",
                "kind": "balance_recorded",
                "created_at": "2026-12-08T08:02:00",
                "payload": {
                    "day": day,
                    "site": "delay_site",
                    "balance": {"amount": 10.0, "currency": "USD", "raw_text": "$10.00"},
                },
            },
            {
                "event_id": "ev-unknown-v99",
                "kind": "future_unknown_kind",
                "created_at": "2026-12-08T08:06:00",
                "payload": {},
            },
        ],
    )
    assert res_delay["applied"] == 3
    assert res_delay["skipped_unknown"] == 1
    assert "ev-unknown-v99" not in res_delay["acked_event_ids"]
    tasks_by_name = {t["name"]: t for t in panel.tasks(day)}
    assert tasks_by_name["delay_site"]["status"] == "done"
    with panel.connect() as db:
        bal_row = db.execute("SELECT last_balance FROM sites WHERE name='delay_site'").fetchone()
    assert bal_row["last_balance"] == pytest.approx(20.0)

    # Manual revert sets source='manual', updated_at=now; stale task_result must NOT overwrite it
    panel.complete_task_manually(day, "delay_site", project_obsidian=False)
    panel.apply_sync_events(
        "mac",
        [
            {
                "event_id": "ev-stale-after-manual",
                "kind": "task_result",
                "created_at": "2020-01-01T08:01:00",
                "payload": {"day": day, "site": "delay_site", "status": "done", "reason": "stale"},
            }
        ],
    )
    tasks_after = {t["name"]: t for t in panel.tasks(day)}
    assert tasks_after["delay_site"]["status"] == "pending"

    outbox = EventOutbox(panel, node="mac")
    ev_old = outbox.enqueue("day_materialized", {"day": day})
    ev_recent = outbox.enqueue("day_materialized", {"day": day})
    ev_pending = outbox.enqueue("day_materialized", {"day": day})
    outbox.ack([ev_old, ev_recent])
    with panel.connect() as db:
        db.execute("UPDATE outbox_events SET acked_at='2020-01-01T00:00:00' WHERE event_id=?", (ev_old,))
        rows_before = db.execute("SELECT event_id FROM outbox_events").fetchall()
    assert len(rows_before) == 3
    pruned = outbox.prune_acked(keep_days=7)
    assert pruned == 1
    with panel.connect() as db:
        remaining = {r["event_id"] for r in db.execute("SELECT event_id FROM outbox_events").fetchall()}
    assert remaining == {ev_recent, ev_pending}


def test_credential_ref_sync_events_and_sso_lock_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = SystemStore(tmp_path / "cred_sync.db")
    panel.upsert_site("c_site", url="https://c.example.com", node="mac")

    up_res = panel.apply_sync_events(
        "mac",
        [
            {
                "event_id": "ev-cred-up",
                "kind": "credential_ref_upserted",
                "created_at": "2026-12-08T09:00:00",
                "payload": {"site": "c_site", "ref": "cred-ref-1", "kind": "token", "label": "main"},
            }
        ],
    )
    assert up_res["applied"] == 1
    assert any(c["ref"] == "cred-ref-1" for c in panel.credential_refs())

    del_res = panel.apply_sync_events(
        "mac",
        [
            {
                "event_id": "ev-cred-del",
                "kind": "credential_ref_deleted",
                "created_at": "2026-12-08T09:01:00",
                "payload": {"ref": "cred-ref-1"},
            }
        ],
    )
    assert del_res["applied"] == 1
    assert panel.credential_refs() == []

    from checkin_runner import sso

    active = 0
    max_active = 0

    async def fake_locked(page, origin_host: str = "", browser=None) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return f"OK:{origin_host}"

    monkeypatch.setattr(sso, "_try_linuxdo_sso_locked", fake_locked)

    async def _run_both():
        return await asyncio.gather(
            sso.try_linuxdo_sso(None, origin_host="a.test"),
            sso.try_linuxdo_sso(None, origin_host="b.test"),
        )

    out = asyncio.run(_run_both())
    assert out == ["OK:a.test", "OK:b.test"]
    assert max_active == 1


def test_balance_recorded_stale_guard_midnight_delta_and_secret_filter(tmp_path: Path) -> None:
    db_path = tmp_path / "panel_sync_fix.db"
    panel = SystemStore(db_path)
    panel.upsert_task("2026-12-07", "late_site", "https://late.example.com", status="done", node="win")
    panel.apply_sync_events(
        "win",
        [
            {
                "event_id": "ev-bal-new",
                "kind": "balance_recorded",
                "created_at": "2026-12-07T23:58:00",
                "payload": {
                    "day": "2026-12-07",
                    "site": "late_site",
                    "balance": {"amount": 20.0, "reward_text": "+5 USD"},
                },
            },
            {
                "event_id": "ev-bal-old",
                "kind": "balance_recorded",
                "created_at": "2026-12-07T08:00:00",
                "payload": {
                    "day": "2026-12-07",
                    "site": "late_site",
                    "balance": {"amount": 10.0, "reward_text": "+1 USD"},
                },
            },
        ],
    )
    rows = {r["name"]: r for r in panel.tasks("2026-12-07")}
    assert rows["late_site"]["last_reward_text"] == "+5 USD"

    panel.set_configs({
        "site_timeout_s": "88",
        "tg_bot_token": "bot:super-secret",
        "ai_inspector_api_key": "sk-secret",
    })
    with panel.connect() as db:
        db.execute(
            "UPDATE daily_tasks SET updated_at=? WHERE day='2026-12-07'",
            ("2026-12-07T23:59:30",),
        )

    delta = panel.export_node_delta("win", since="2026-12-07T23:55:00", day="2026-12-08")
    assert any(t["name"] == "late_site" and t["day"] == "2026-12-07" for t in delta["tasks"])
    cfg_keys = {c["key"] for c in delta["configs"]}
    assert "site_timeout_s" in cfg_keys
    assert "tg_bot_token" not in cfg_keys
    assert "ai_inspector_api_key" not in cfg_keys

    # Subsequent SystemStore() opens hit migration cache instead of opening a write transaction
    from unittest import mock
    with mock.patch.object(SystemStore, "connect", side_effect=AssertionError("migrate cache missed")):
        SystemStore(db_path)
    assert SystemStore(db_path).get_config("site_timeout_s") == "88"
