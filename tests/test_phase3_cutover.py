"""Phase 3 tests: single-DB cutover CLI, parity verification, live convergence E2E, and CLI dry-run smoke."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from checkin_core.dispatch import DispatchStore
from checkin_core.keychain import FileCredentials
from checkin_core.outbox import EventOutbox
from checkin_core.store import SystemStore
from checkin_core.sync_protocol import pull_panel_delta, push_outbox_events
from checkin_core.web import CheckinWebApp

ROOT = Path(__file__).resolve().parents[1]
MIGRATE_SCRIPT = ROOT / "scripts" / "migrate-v2-single-db.py"


def _load_migrate_module():
    spec = importlib.util.spec_from_file_location("migrate_v2_single_db", MIGRATE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_two_node_dbs(tmp_path: Path, day: str) -> tuple[Path, Path, Path]:
    mac_db = tmp_path / "mac.db"
    win_db = tmp_path / "win.db"
    disp_db = tmp_path / "dispatch.db"

    mac = SystemStore(mac_db)
    win = SystemStore(win_db)
    disp = DispatchStore(disp_db)

    # Overlapping site pinned explicitly to mac via dispatch.db site_nodes
    disp.set_site_node("shared_site", "mac")
    mac.upsert_task(day, "shared_site", "https://shared.example.com", status="done", node="mac")
    win.upsert_task(day, "shared_site", "https://shared.example.com", status="pending", node="win")

    # Mac-only site with balance, health, run, AI inspection
    mac.upsert_task(day, "mac_alpha", "https://ma.example.com", status="done", node="mac")
    mac.record_site_balance(
        "mac_alpha", day, {"amount": 88.5, "currency": "USD", "raw_text": "$88.50", "source": "api"}
    )
    mac.record_site_health("mac_alpha", "OK")
    mac_run = mac.create_run(day, "cron", {"http": "http://127.0.0.1:9222"})
    mac.finish_run(mac_run, 0, "ok")
    mac.save_ai_inspection(day, "gpt-4o-mini", 420, "ok", "clean batch", "{}")

    # Win-only site + older shared tombstone
    win.upsert_task(day, "win_beta", "https://wb.example.com", status="pending", node="win")
    win.record_site_balance(
        "win_beta", day, {"amount": 12.0, "currency": "CNY", "raw_text": "12元", "source": "api"}
    )
    win.upsert_task(day, "retired_site", "https://ret.example.com", status="pending", node="win")
    win.delete_site("retired_site")

    # Configs
    mac.set_config("site_timeout_s", "75")
    win.set_config("connect_retries", "3")

    return mac_db, win_db, disp_db


def test_cutover_merge_idempotency_and_parity(tmp_path: Path) -> None:
    mig = _load_migrate_module()
    day = "2026-12-07"
    mac_db, win_db, disp_db = _seed_two_node_dbs(tmp_path, day)
    target = tmp_path / "panel.db"
    sources = [("mac", mac_db), ("win", win_db)]

    # --dry-run must NOT create target DB
    dry = mig.merge_sources_to_single_db(
        sources, target, dispatch_db=disp_db, dry_run=True
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["sites"] == 3
    assert dry["deleted_sites"] == 1
    assert not target.exists()

    # First real merge
    res1 = mig.merge_sources_to_single_db(
        sources, target, dispatch_db=disp_db, sync_dispatch_pins=True
    )
    assert res1["ok"] is True
    assert res1["sites"] == 3
    assert res1["runs_inserted"] == 1
    assert res1["ai_inspections_inserted"] == 1

    parity1 = mig.verify_parity(sources, target, dispatch_db=disp_db, day=day)
    assert parity1["ok"] is True
    assert parity1["checked_sites"] == 3
    assert parity1["mismatches"] == []

    # Second merge onto existing target -> creates SQLite backup & stays strictly idempotent
    res2 = mig.merge_sources_to_single_db(
        sources, target, dispatch_db=disp_db, sync_dispatch_pins=True
    )
    assert res2["backup_path"] is not None
    backup_file = Path(res2["backup_path"])
    assert backup_file.is_file()
    # Backup is a readable SQLite DB
    b_conn = sqlite3.connect(backup_file)
    try:
        assert b_conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 3
    finally:
        b_conn.close()

    assert res2["runs_inserted"] == 0
    assert res2["ai_inspections_inserted"] == 0

    t_conn = sqlite3.connect(target)
    try:
        assert t_conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 3
        assert t_conn.execute("SELECT COUNT(*) FROM daily_tasks").fetchone()[0] == 3
        assert t_conn.execute("SELECT COUNT(*) FROM account_balances").fetchone()[0] == 2
        assert t_conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert t_conn.execute("SELECT COUNT(*) FROM ai_inspections").fetchone()[0] == 1
        shared_row = t_conn.execute(
            "SELECT node FROM sites WHERE name='shared_site'"
        ).fetchone()
        assert shared_row[0] == "mac"
    finally:
        t_conn.close()

    d_store = DispatchStore(disp_db)
    pins = d_store.site_node_map()
    assert pins["win_beta"] == "win"
    assert pins["mac_alpha"] == "mac"


def test_cutover_cli_and_parity_divergence_detection(tmp_path: Path) -> None:
    day = "2026-12-07"
    mac_db, win_db, disp_db = _seed_two_node_dbs(tmp_path, day)
    target = tmp_path / "panel-cli.db"

    proc_ok = subprocess.run(
        [
            sys.executable,
            str(MIGRATE_SCRIPT),
            "--source",
            f"mac={mac_db}",
            "--source",
            f"win={win_db}",
            "--target",
            str(target),
            "--dispatch-db",
            str(disp_db),
            "--day",
            day,
            "--verify-parity",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    payload = json.loads(proc_ok.stdout)
    assert payload["merge"]["ok"] is True
    assert payload["parity"]["ok"] is True

    # Introduce divergence on target task status and confirm CLI --verify-only exits 2
    panel_store = SystemStore(target)
    panel_store.set_task_result(day, "win_beta", "done", "drifted")

    proc_fail = subprocess.run(
        [
            sys.executable,
            str(MIGRATE_SCRIPT),
            "--source",
            f"mac={mac_db}",
            "--source",
            f"win={win_db}",
            "--target",
            str(target),
            "--dispatch-db",
            str(disp_db),
            "--day",
            day,
            "--verify-only",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_fail.returncode == 2
    fail_data = json.loads(proc_fail.stdout)
    assert fail_data["parity"]["ok"] is False
    assert any(m["kind"] == "task_status" and "win_beta" in m["key"] for m in fail_data["parity"]["mismatches"])


def test_e2e_cutover_to_live_single_db_sync_convergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mig = _load_migrate_module()
    day = time.strftime("%Y-%m-%d")
    mac_db, win_db, disp_db = _seed_two_node_dbs(tmp_path, day)
    panel_db = tmp_path / "panel_data" / "system.db"

    merge_res = mig.merge_sources_to_single_db(
        [("mac", mac_db), ("win", win_db)],
        panel_db,
        dispatch_db=disp_db,
        sync_dispatch_pins=True,
    )
    assert merge_res["ok"] is True

    monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_MODE", "remote")
    monkeypatch.setenv("DAILY_CHECKIN_PANEL_AUTHORITY", "single_db")
    monkeypatch.setenv("DAILY_CHECKIN_DISPATCH_DB", str(disp_db))
    monkeypatch.setenv("DAILY_CHECKIN_NO_AUTH", "1")

    panel_store = SystemStore(panel_db)
    creds = FileCredentials(tmp_path / "panel_data" / "creds.json")
    app = CheckinWebApp(store=panel_store, credentials=creds, require_auth=False)
    tok_mac = app.dispatch.add_node("mac", "http://127.0.0.1:18781")
    tok_win = app.dispatch.add_node("win", "http://127.0.0.1:18782")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        # 1. Unified panel view immediately shows all 3 surviving sites across mac + win
        with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        assert state["dispatch"]["authority"] == "single_db"
        by_name = {row["name"]: row for row in state["tasks"]}
        assert set(by_name.keys()) == {"shared_site", "mac_alpha", "win_beta"}
        assert by_name["shared_site"]["node"] == "mac"
        assert by_name["win_beta"]["node"] == "win"

        # 2. Panel triggers manual complete for win_beta & updates tags for mac_alpha
        req_complete = urllib.request.Request(
            f"{base}/api/tasks/complete",
            data=json.dumps({"name": "win_beta", "day": day}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": app.csrf},
            method="POST",
        )
        with urllib.request.urlopen(req_complete, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["status"] == "done"

        req_update = urllib.request.Request(
            f"{base}/api/sites/update",
            data=json.dumps({"name": "mac_alpha", "tags": "prod,vip"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": app.csrf},
            method="POST",
        )
        with urllib.request.urlopen(req_update, timeout=5) as resp:
            assert resp.status == 202

        # 3. Both nodes push new outbox events and pull panel delta -> converge cleanly
        win_store = SystemStore(win_db)
        mac_store = SystemStore(mac_db)
        win_outbox = EventOutbox(win_store, node="win")
        win_outbox.enqueue(
            "site_upserted",
            {"site": "win_gamma", "url": "https://wg.example.com", "day": day},
        )
        assert push_outbox_events(base, tok_win, "win", win_outbox)["acked"] == 1
        assert pull_panel_delta(base, tok_win, "win", win_store, day=day)["ok"] is True
        assert pull_panel_delta(base, tok_mac, "mac", mac_store, day=day)["ok"] is True

        assert {r["name"]: r for r in win_store.tasks(day)}["win_beta"]["status"] == "done"
        mac_site = {r["name"]: r for r in mac_store.tasks(day)}["mac_alpha"]
        assert mac_site["tags"] == "prod,vip"
        assert "win_gamma" in {r["name"] for r in panel_store.tasks(day)}
    finally:
        srv.shutdown()
        srv.server_close()


def test_runner_cli_dry_run_smoke(tmp_path: Path) -> None:
    day = time.strftime("%Y-%m-%d")
    task_file = tmp_path / f"{day}.md"
    task_file.write_text("- [ ] #task #日常 [example](https://example.com)\n", encoding="utf-8")

    env = dict(os.environ)
    env["DAILY_CHECKIN_DB"] = str(tmp_path / "data" / "system.db")
    env["DAILY_CHECKIN_LOG_DIR"] = str(tmp_path / "logs")
    env.pop("CDP_HTTP", None)

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "stealth_checkin_runner.py"),
            "--dry-run",
            "--source",
            "cli",
            "--task-file",
            str(task_file),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "Dry run" in proc.stdout or "Pending" in proc.stdout or "No pending" in proc.stdout


def test_migrate_v2_single_db_prefers_owner_node_and_preserves_same_second_runs(tmp_path: Path) -> None:
    mig_path = ROOT / "scripts" / "migrate-v2-single-db.py"
    spec = importlib.util.spec_from_file_location("migrate_v2_single_db", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mac_db = tmp_path / "mac.db"
    win_db = tmp_path / "win.db"
    dispatch_db = tmp_path / "dispatch.db"
    target_db = tmp_path / "panel_target.db"
    day = "2026-12-08"

    mac = SystemStore(mac_db)
    win = SystemStore(win_db)
    disp = DispatchStore(dispatch_db)
    disp.add_node("mac", "http://127.0.0.1:18766")
    disp.add_node("win", "http://127.0.0.1:18767")
    disp.set_site_node("site_mac", "mac")
    disp.set_site_node("site_win", "win")

    # Owner mac has done/$30 for site_mac; non-owner win has stale pending/$1 with newer timestamp
    mac.upsert_task(day, "site_mac", "https://mac.example.com", status="done", node="mac")
    mac.update_site_balance_manual("site_mac", amount=30.0, raw_text="$30.00", currency="USD", day=day, source="manual")
    mac.record_site_health("site_mac", "OK", "")

    win.upsert_task(day, "site_mac", "https://mac.example.com", status="pending", node="win")
    win.update_site_balance_manual("site_mac", amount=1.0, raw_text="$1.00", currency="USD", day=day, source="manual")
    with win.connect() as db:
        db.execute(
            "UPDATE daily_tasks SET updated_at='2099-01-01T00:00:00' WHERE day=? AND obsidian_name='site_mac'",
            (day,),
        )
        db.execute(
            "UPDATE account_balances SET created_at='2099-01-01T00:00:00'",
        )

    win.upsert_task(day, "site_win", "https://win.example.com", status="done", node="win")
    win.update_site_balance_manual("site_win", amount=15.0, raw_text="$15.00", currency="USD", day=day, source="manual")

    # Same-second runs with distinct cdp_json must BOTH survive dedup
    with mac.connect() as db:
        db.execute(
            "INSERT INTO runs(day,source,started_at,finished_at,exit_code,reason,cdp_json) VALUES(?,?,?,?,?,?,?)",
            (day, "cron", f"{day}T08:00:00", f"{day}T08:01:00", 0, "ok", '{"port":9222}'),
        )
        db.execute(
            "INSERT INTO runs(day,source,started_at,finished_at,exit_code,reason,cdp_json) VALUES(?,?,?,?,?,?,?)",
            (day, "cron", f"{day}T08:00:00", f"{day}T08:01:00", 0, "ok", '{"port":9223}'),
        )

    sources = [("mac", mac_db), ("win", win_db)]
    merge_res = mod.merge_sources_to_single_db(
        sources, target_db, dispatch_db=dispatch_db, dry_run=False, backup=False
    )
    assert merge_res["ok"] is True

    merged = SystemStore(target_db)
    tasks_by_name = {t["name"]: t for t in merged.tasks(day)}
    assert tasks_by_name["site_mac"]["status"] == "done"
    with merged.connect() as db:
        site_bal = db.execute("SELECT last_balance FROM sites WHERE name='site_mac'").fetchone()["last_balance"]
        run_cnt = db.execute("SELECT COUNT(*) FROM runs WHERE started_at=?", (f"{day}T08:00:00",)).fetchone()[0]
    assert site_bal == pytest.approx(30.0)
    assert run_cnt == 2

    parity_ok = mod.verify_parity(sources, target_db, dispatch_db=dispatch_db, day=day)
    assert parity_ok["ok"] is True, parity_ok["mismatches"]

    # Corrupting last_balance must fail verify_parity cleanly
    with merged.connect() as db:
        db.execute("UPDATE sites SET last_balance=999 WHERE name='site_mac'")
    parity_bad = mod.verify_parity(sources, target_db, dispatch_db=dispatch_db, day=day)
    assert parity_bad["ok"] is False
    assert any(m["kind"] == "site_last_balance" for m in parity_bad["mismatches"])
