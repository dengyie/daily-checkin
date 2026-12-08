#!/usr/bin/env python3
"""Merge multi-node daily-checkin SQLite DBs into a single v11 authoritative panel DB.

Reads legacy per-node databases (e.g. mac + win) plus optional dispatch.db
site_nodes pins without modifying source DBs, resolves ownership/tombstones
deterministically, creates a SQLite .backup() snapshot before overwriting an
existing target, merges state idempotently, and verifies strict parity.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checkin_core.dispatch import DispatchStore
from checkin_core.store import SystemStore


_TASK_STATUS_RANK = {
    "done": 3,
    "failed": 2,
    "pending": 1,
}


def _parse_source_arg(spec: str) -> tuple[str, Path]:
    if "=" not in spec:
        raise ValueError(f"invalid --source {spec!r} (expected NODE=PATH)")
    node, raw_path = spec.split("=", 1)
    node = node.strip()
    path = Path(raw_path.strip()).expanduser()
    if not node:
        raise ValueError(f"empty node name in --source {spec!r}")
    return node, path


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"source DB not found: {path}")
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_exists(db: sqlite3.Connection, table: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(db, table):
        return set()
    return {str(r[1]) for r in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _load_dispatch_pins(dispatch_db: Path | None) -> dict[str, str]:
    if dispatch_db is None or not dispatch_db.is_file():
        return {}
    conn = _open_readonly(dispatch_db)
    try:
        if not _table_exists(conn, "site_nodes"):
            return {}
        rows = conn.execute("SELECT site_name, node FROM site_nodes").fetchall()
        return {str(r["site_name"]): str(r["node"]) for r in rows if r["site_name"] and r["node"]}
    finally:
        conn.close()


def _read_source_dump(node: str, path: Path, order_idx: int) -> dict[str, Any]:
    conn = _open_readonly(path)
    try:
        site_cols = _table_columns(conn, "sites")
        node_expr = "COALESCE(node, '')" if "node" in site_cols else "''"
        cred_expr = "credential_ref" if "credential_ref" in site_cols else "NULL"
        cm_expr = "COALESCE(checkin_mode, 'auto')" if "checkin_mode" in site_cols else "'auto'"
        tags_expr = "COALESCE(tags, '')" if "tags" in site_cols else "''"
        bal_expr = "last_balance" if "last_balance" in site_cols else "NULL"
        balt_expr = "COALESCE(last_balance_text, '')" if "last_balance_text" in site_cols else "''"
        balc_expr = "COALESCE(last_balance_currency, 'USD')" if "last_balance_currency" in site_cols else "'USD'"
        rew_expr = "COALESCE(last_reward_text, '')" if "last_reward_text" in site_cols else "''"
        balu_expr = "COALESCE(balance_updated_at, '')" if "balance_updated_at" in site_cols else "''"

        sites = [
            dict(r)
            for r in conn.execute(
                f"""SELECT id, name, url, provider, enabled,
                           {cred_expr} AS credential_ref,
                           {cm_expr} AS checkin_mode,
                           {tags_expr} AS tags,
                           {bal_expr} AS last_balance,
                           {balt_expr} AS last_balance_text,
                           {balc_expr} AS last_balance_currency,
                           {rew_expr} AS last_reward_text,
                           {balu_expr} AS balance_updated_at,
                           {node_expr} AS stored_node,
                           created_at, updated_at
                    FROM sites"""
            ).fetchall()
        ]
        for s in sites:
            s["_source_node"] = node
            s["_order_idx"] = order_idx
            s["effective_node"] = str(s.get("stored_node") or "").strip() or node

        site_id_to_name = {int(s["id"]): str(s["name"]) for s in sites}

        dt_cols = _table_columns(conn, "daily_tasks")
        tasks: list[dict[str, Any]] = []
        if _table_exists(conn, "daily_tasks"):
            obs_path_expr = "obsidian_path" if "obsidian_path" in dt_cols else "NULL"
            obs_name_expr = "obsidian_name" if "obsidian_name" in dt_cols else "''"
            dt_rew_expr = "COALESCE(last_reward_text, '')" if "last_reward_text" in dt_cols else "''"
            for r in conn.execute(
                f"""SELECT day, site_id, status, source,
                           {obs_path_expr} AS obsidian_path,
                           {obs_name_expr} AS obsidian_name,
                           COALESCE(last_reason, '') AS last_reason,
                           {dt_rew_expr} AS last_reward_text,
                           updated_at
                    FROM daily_tasks"""
            ).fetchall():
                item = dict(r)
                item["site_name"] = site_id_to_name.get(int(item["site_id"]), "")
                if item["site_name"]:
                    tasks.append(item)

        health: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "site_health"):
            for r in conn.execute(
                "SELECT site_id, status, failures, COALESCE(last_reason,'') AS last_reason, updated_at FROM site_health"
            ).fetchall():
                s_name = site_id_to_name.get(int(r["site_id"]), "")
                if s_name:
                    health[s_name] = dict(r)

        balances: list[dict[str, Any]] = []
        if _table_exists(conn, "account_balances"):
            ab_cols = _table_columns(conn, "account_balances")
            ra_expr = "reward_amount" if "reward_amount" in ab_cols else "NULL"
            rt_expr = "COALESCE(reward_text, '')" if "reward_text" in ab_cols else "''"
            for r in conn.execute(
                f"""SELECT site_id, day, amount, COALESCE(raw_text,'') AS raw_text,
                           COALESCE(currency,'USD') AS currency, COALESCE(source,'api') AS source,
                           {ra_expr} AS reward_amount, {rt_expr} AS reward_text, created_at
                    FROM account_balances"""
            ).fetchall():
                item = dict(r)
                item["site_name"] = site_id_to_name.get(int(item["site_id"]), "")
                if item["site_name"]:
                    balances.append(item)

        creds: list[dict[str, Any]] = []
        if _table_exists(conn, "credentials"):
            c_cols = _table_columns(conn, "credentials")
            if "ref" in c_cols:
                for r in conn.execute(
                    "SELECT ref, site_id, kind, COALESCE(label,'') AS label, updated_at FROM credentials"
                ).fetchall():
                    item = dict(r)
                    item["site_name"] = (
                        site_id_to_name.get(int(item["site_id"]), "")
                        if item["site_id"] is not None
                        else ""
                    )
                    item["_source_node"] = node
                    creds.append(item)

        deleted_sites: list[dict[str, Any]] = []
        if _table_exists(conn, "deleted_sites"):
            d_cols = _table_columns(conn, "deleted_sites")
            reason_expr = "COALESCE(reason,'user_delete')" if "reason" in d_cols else "'user_delete'"
            for r in conn.execute(
                f"SELECT name, deleted_at, {reason_expr} AS reason FROM deleted_sites"
            ).fetchall():
                deleted_sites.append(dict(r))

        configs: list[dict[str, Any]] = []
        if _table_exists(conn, "system_config"):
            for r in conn.execute("SELECT key, value, updated_at FROM system_config").fetchall():
                configs.append(dict(r))

        runs: list[dict[str, Any]] = []
        if _table_exists(conn, "runs"):
            run_items_by_run: dict[int, list[dict[str, Any]]] = {}
            if _table_exists(conn, "run_items"):
                for ri in conn.execute(
                    """SELECT run_id, site_id, site_name, status, stage, reason,
                              provider, latency_ms, evidence_json, created_at
                       FROM run_items ORDER BY id ASC"""
                ).fetchall():
                    run_items_by_run.setdefault(int(ri["run_id"]), []).append(dict(ri))
            for r in conn.execute(
                "SELECT id, day, source, started_at, finished_at, exit_code, reason, cdp_json FROM runs ORDER BY id ASC"
            ).fetchall():
                run_row = dict(r)
                run_row["items"] = run_items_by_run.get(int(run_row["id"]), [])
                runs.append(run_row)

        ai_inspections: list[dict[str, Any]] = []
        if _table_exists(conn, "ai_inspections"):
            for r in conn.execute(
                """SELECT day, source, model, prompt_tokens, completion_tokens, latency_ms,
                          status, summary, structured_json, remediation_log, created_at
                   FROM ai_inspections ORDER BY id ASC"""
            ).fetchall():
                ai_inspections.append(dict(r))

        return {
            "node": node,
            "path": str(path),
            "sites": sites,
            "tasks": tasks,
            "health": health,
            "balances": balances,
            "credentials": creds,
            "deleted_sites": deleted_sites,
            "configs": configs,
            "runs": runs,
            "ai_inspections": ai_inspections,
        }
    finally:
        conn.close()


def _compute_expected_state(
    sources: list[tuple[str, Path]],
    pins: dict[str, str],
) -> dict[str, Any]:
    dumps = [_read_source_dump(node, path, idx) for idx, (node, path) in enumerate(sources)]

    # 1. Collect tombstones per site name (latest deleted_at wins)
    tombstones: dict[str, dict[str, Any]] = {}
    for d in dumps:
        for del_row in d["deleted_sites"]:
            name = str(del_row["name"])
            prev = tombstones.get(name)
            if prev is None or str(del_row["deleted_at"]) > str(prev["deleted_at"]):
                tombstones[name] = dict(del_row)

    # 2. Candidate sites grouped by name
    candidates_by_site: dict[str, list[dict[str, Any]]] = {}
    for d in dumps:
        for s in d["sites"]:
            candidates_by_site.setdefault(str(s["name"]), []).append(s)

    winning_sites: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    surviving_tombstones: dict[str, dict[str, Any]] = dict(tombstones)

    for name, cands in sorted(candidates_by_site.items()):
        pinned = pins.get(name, "")

        def _rank(c: dict[str, Any]) -> tuple[int, int, str, int]:
            c_node = str(c["effective_node"])
            return (
                1 if pinned and c_node == pinned else 0,
                1 if int(c.get("enabled") or 0) == 1 else 0,
                str(c.get("updated_at") or ""),
                -int(c["_order_idx"]),
            )

        ordered = sorted(cands, key=_rank, reverse=True)
        winner = dict(ordered[0])
        # Explicit dispatch pin overrides stale empty/wrong node metadata
        if pinned:
            winner["effective_node"] = pinned

        tomb = tombstones.get(name)
        if tomb is not None:
            # Keep deleted unless an enabled site was updated strictly after tombstone
            is_resurrected = (
                int(winner.get("enabled") or 0) == 1
                and str(winner.get("updated_at") or "") > str(tomb["deleted_at"])
            )
            if not is_resurrected:
                continue
            surviving_tombstones.pop(name, None)

        winning_sites[name] = winner
        if len(cands) > 1:
            conflicts.append(
                {
                    "site": name,
                    "winner_node": winner["effective_node"],
                    "reason": "dispatch_pin" if pinned else "enabled_recency",
                    "candidate_nodes": [str(c["effective_node"]) for c in ordered],
                }
            )

    # 3. Merge site_health from winning owner (else newest updated_at across dumps)
    winning_health: dict[str, dict[str, Any]] = {}
    for name, winner in winning_sites.items():
        owner_node = str(winner["_source_node"])
        best_h: dict[str, Any] | None = None
        for d in dumps:
            if d["node"] == owner_node and name in d["health"]:
                best_h = dict(d["health"][name])
                break
        if best_h is None:
            for d in dumps:
                if name in d["health"]:
                    cand_h = d["health"][name]
                    if best_h is None or str(cand_h.get("updated_at") or "") > str(best_h.get("updated_at") or ""):
                        best_h = dict(cand_h)
        if best_h is not None:
            winning_health[name] = best_h

    # 4. Merge daily_tasks per (site_name, day), preferring winning owner dump
    merged_tasks: dict[tuple[str, str], dict[str, Any]] = {}
    for d in dumps:
        src_node = str(d["node"])
        for t in d["tasks"]:
            s_name = str(t["site_name"])
            winner = winning_sites.get(s_name)
            if winner is None:
                continue
            owner_node = str(winner["_source_node"])
            cand = dict(t)
            cand["_is_owner"] = src_node == owner_node
            key = (s_name, str(t["day"]))
            prev = merged_tasks.get(key)
            if prev is None:
                merged_tasks[key] = cand
                continue
            if cand["_is_owner"] and not prev["_is_owner"]:
                merged_tasks[key] = cand
                continue
            if not cand["_is_owner"] and prev["_is_owner"]:
                continue
            prev_ts = str(prev.get("updated_at") or "")
            new_ts = str(cand.get("updated_at") or "")
            if new_ts > prev_ts:
                merged_tasks[key] = cand
            elif new_ts == prev_ts:
                if _TASK_STATUS_RANK.get(str(cand.get("status")), 0) > _TASK_STATUS_RANK.get(str(prev.get("status")), 0):
                    merged_tasks[key] = cand

    # 5. Merge account_balances per (site_name, day), preferring winning owner dump
    merged_balances: dict[tuple[str, str], dict[str, Any]] = {}
    for d in dumps:
        src_node = str(d["node"])
        for b in d["balances"]:
            s_name = str(b["site_name"])
            winner = winning_sites.get(s_name)
            if winner is None:
                continue
            owner_node = str(winner["_source_node"])
            cand_b = dict(b)
            cand_b["_is_owner"] = src_node == owner_node
            key = (s_name, str(b["day"]))
            prev = merged_balances.get(key)
            if prev is None:
                merged_balances[key] = cand_b
                continue
            if cand_b["_is_owner"] and not prev["_is_owner"]:
                merged_balances[key] = cand_b
                continue
            if not cand_b["_is_owner"] and prev["_is_owner"]:
                continue
            if str(cand_b.get("created_at") or "") > str(prev.get("created_at") or ""):
                merged_balances[key] = cand_b

    # 6. Merge credentials for surviving sites (prefer winning owner node)
    merged_creds: dict[str, dict[str, Any]] = {}
    for d in dumps:
        for c in d["credentials"]:
            s_name = str(c.get("site_name") or "")
            if s_name and s_name not in winning_sites:
                continue
            if s_name and winning_sites[s_name]["_source_node"] != c["_source_node"]:
                continue
            ref = str(c["ref"])
            prev = merged_creds.get(ref)
            if prev is None or str(c.get("updated_at") or "") > str(prev.get("updated_at") or ""):
                merged_creds[ref] = dict(c)

    # 7. Merge system_config (newest updated_at per key)
    merged_configs: dict[str, dict[str, Any]] = {}
    for d in dumps:
        for cfg in d["configs"]:
            k = str(cfg["key"])
            prev = merged_configs.get(k)
            if prev is None or str(cfg.get("updated_at") or "") > str(prev.get("updated_at") or ""):
                merged_configs[k] = dict(cfg)

    # 8. Deduplicate runs & ai_inspections across dumps
    runs: list[dict[str, Any]] = []
    seen_run_keys: set[tuple[str, str, str, str, str]] = set()
    for d in dumps:
        for r in d["runs"]:
            rk = (
                str(r["day"]),
                str(r["source"]),
                str(r["started_at"]),
                str(r.get("reason") or ""),
                str(r.get("cdp_json") or "{}"),
            )
            if rk in seen_run_keys:
                continue
            seen_run_keys.add(rk)
            runs.append(r)

    ai_inspections: list[dict[str, Any]] = []
    seen_ai_keys: set[tuple[str, str, str, str]] = set()
    for d in dumps:
        for ai in d["ai_inspections"]:
            ak = (str(ai["day"]), str(ai["source"]), str(ai["model"]), str(ai["created_at"]))
            if ak in seen_ai_keys:
                continue
            seen_ai_keys.add(ak)
            ai_inspections.append(ai)

    return {
        "sites": winning_sites,
        "health": winning_health,
        "tasks": merged_tasks,
        "balances": merged_balances,
        "credentials": merged_creds,
        "deleted_sites": surviving_tombstones,
        "configs": merged_configs,
        "runs": runs,
        "ai_inspections": ai_inspections,
        "conflicts": conflicts,
    }


def _create_sqlite_backup(target: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = target.with_name(f"{target.name}.pre-v2-{stamp}.bak")
    counter = 1
    while backup_path.exists():
        backup_path = target.with_name(f"{target.name}.pre-v2-{stamp}-{counter}.bak")
        counter += 1
    src_conn = sqlite3.connect(str(target), timeout=10)
    dst_conn = sqlite3.connect(str(backup_path), timeout=10)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return backup_path


def merge_sources_to_single_db(
    sources: list[tuple[str, Path]],
    target: Path,
    *,
    dispatch_db: Path | None = None,
    dry_run: bool = False,
    backup: bool = True,
    sync_dispatch_pins: bool = False,
) -> dict[str, Any]:
    """Merge multi-node source DBs into a single authoritative v11 target DB."""
    if not sources:
        raise ValueError("at least one --source NODE=PATH is required")

    pins = _load_dispatch_pins(dispatch_db)
    expected = _compute_expected_state(sources, pins)

    backup_path: str | None = None
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "target": str(target),
            "backup_path": None,
            "sites": len(expected["sites"]),
            "tasks": len(expected["tasks"]),
            "balances": len(expected["balances"]),
            "deleted_sites": len(expected["deleted_sites"]),
            "configs": len(expected["configs"]),
            "runs": len(expected["runs"]),
            "ai_inspections": len(expected["ai_inspections"]),
            "conflicts": expected["conflicts"],
        }

    if target.exists() and backup:
        backup_path = str(_create_sqlite_backup(target))

    target.parent.mkdir(parents=True, exist_ok=True)
    store = SystemStore(target)
    runs_inserted = 0
    run_items_inserted = 0
    ai_inserted = 0

    with store.connect(immediate=True) as db:
        # 1. Tombstones: purge any obsolete tombstoned sites and record active tombstones.
        for name, del_row in expected["deleted_sites"].items():
            row = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            if row is not None:
                sid = int(row[0])
                db.execute("UPDATE run_items SET site_id=NULL WHERE site_id=?", (sid,))
                db.execute("DELETE FROM daily_tasks WHERE site_id=?", (sid,))
                db.execute("DELETE FROM site_health WHERE site_id=?", (sid,))
                db.execute("DELETE FROM credentials WHERE site_id=?", (sid,))
                db.execute("DELETE FROM account_balances WHERE site_id=?", (sid,))
                db.execute("DELETE FROM sites WHERE id=?", (sid,))
            db.execute(
                """INSERT INTO deleted_sites(name, deleted_at, reason) VALUES(?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     deleted_at=CASE WHEN excluded.deleted_at > deleted_sites.deleted_at
                                     THEN excluded.deleted_at ELSE deleted_sites.deleted_at END,
                     reason=excluded.reason""",
                (name, str(del_row["deleted_at"]), str(del_row.get("reason") or "user_delete")),
            )

        # 2. Winning sites (clearing tombstone if site survived/resurrected).
        target_site_ids: dict[str, int] = {}
        for name, s in expected["sites"].items():
            db.execute("DELETE FROM deleted_sites WHERE name=?", (name,))
            db.execute(
                """INSERT INTO sites(
                       name, url, provider, enabled, credential_ref, checkin_mode, tags,
                       last_balance, last_balance_text, last_balance_currency,
                       last_reward_text, balance_updated_at, node, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     url=excluded.url,
                     provider=excluded.provider,
                     enabled=excluded.enabled,
                     credential_ref=COALESCE(excluded.credential_ref, sites.credential_ref),
                     checkin_mode=excluded.checkin_mode,
                     tags=excluded.tags,
                     last_balance=COALESCE(excluded.last_balance, sites.last_balance),
                     last_balance_text=CASE WHEN excluded.last_balance_text<>'' THEN excluded.last_balance_text ELSE sites.last_balance_text END,
                     last_balance_currency=CASE WHEN excluded.last_balance_currency<>'' THEN excluded.last_balance_currency ELSE sites.last_balance_currency END,
                     last_reward_text=CASE WHEN excluded.last_reward_text<>'' THEN excluded.last_reward_text ELSE sites.last_reward_text END,
                     balance_updated_at=CASE WHEN excluded.balance_updated_at > sites.balance_updated_at THEN excluded.balance_updated_at ELSE sites.balance_updated_at END,
                     node=excluded.node,
                     updated_at=excluded.updated_at""",
                (
                    name,
                    str(s.get("url") or ""),
                    str(s.get("provider") or "legacy_browser"),
                    int(s.get("enabled") if s.get("enabled") is not None else 1),
                    s.get("credential_ref"),
                    str(s.get("checkin_mode") or "auto"),
                    str(s.get("tags") or ""),
                    s.get("last_balance"),
                    str(s.get("last_balance_text") or ""),
                    str(s.get("last_balance_currency") or "USD"),
                    str(s.get("last_reward_text") or ""),
                    str(s.get("balance_updated_at") or ""),
                    str(s["effective_node"]),
                    str(s.get("created_at") or store.now()),
                    str(s.get("updated_at") or store.now()),
                ),
            )
            sid_row = db.execute("SELECT id FROM sites WHERE name=?", (name,)).fetchone()
            target_site_ids[name] = int(sid_row[0])

        # 3. site_health
        for name, h in expected["health"].items():
            sid = target_site_ids.get(name)
            if sid is None:
                continue
            db.execute(
                """INSERT INTO site_health(site_id, status, failures, last_reason, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(site_id) DO UPDATE SET
                     status=excluded.status,
                     failures=excluded.failures,
                     last_reason=excluded.last_reason,
                     updated_at=excluded.updated_at""",
                (
                    sid,
                    str(h.get("status") or "active"),
                    int(h.get("failures") or 0),
                    str(h.get("last_reason") or ""),
                    str(h.get("updated_at") or store.now()),
                ),
            )

        # 4. daily_tasks
        for (s_name, day_str), t in expected["tasks"].items():
            sid = target_site_ids.get(s_name)
            if sid is None:
                continue
            db.execute(
                """INSERT INTO daily_tasks(
                       day, site_id, status, source, obsidian_path, obsidian_name,
                       last_reason, last_reward_text, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(day, site_id) DO UPDATE SET
                     status=excluded.status,
                     source=excluded.source,
                     obsidian_path=COALESCE(excluded.obsidian_path, daily_tasks.obsidian_path),
                     obsidian_name=COALESCE(excluded.obsidian_name, daily_tasks.obsidian_name),
                     last_reason=excluded.last_reason,
                     last_reward_text=CASE WHEN excluded.last_reward_text<>'' THEN excluded.last_reward_text ELSE daily_tasks.last_reward_text END,
                     updated_at=excluded.updated_at
                   WHERE excluded.updated_at >= daily_tasks.updated_at""",
                (
                    day_str,
                    sid,
                    str(t.get("status") or "pending"),
                    str(t.get("source") or "system"),
                    t.get("obsidian_path"),
                    t.get("obsidian_name"),
                    str(t.get("last_reason") or ""),
                    str(t.get("last_reward_text") or ""),
                    str(t.get("updated_at") or store.now()),
                ),
            )

        # 5. account_balances
        for (s_name, day_str), b in expected["balances"].items():
            sid = target_site_ids.get(s_name)
            if sid is None:
                continue
            db.execute(
                """INSERT INTO account_balances(
                       site_id, day, amount, raw_text, currency, source,
                       reward_amount, reward_text, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(site_id, day) DO UPDATE SET
                     amount=COALESCE(excluded.amount, account_balances.amount),
                     raw_text=CASE WHEN excluded.raw_text<>'' THEN excluded.raw_text ELSE account_balances.raw_text END,
                     currency=excluded.currency,
                     source=excluded.source,
                     reward_amount=COALESCE(excluded.reward_amount, account_balances.reward_amount),
                     reward_text=CASE WHEN excluded.reward_text<>'' THEN excluded.reward_text ELSE account_balances.reward_text END,
                     created_at=excluded.created_at
                   WHERE excluded.created_at >= account_balances.created_at""",
                (
                    sid,
                    day_str,
                    b.get("amount"),
                    str(b.get("raw_text") or ""),
                    str(b.get("currency") or "USD"),
                    str(b.get("source") or "api"),
                    b.get("reward_amount"),
                    str(b.get("reward_text") or ""),
                    str(b.get("created_at") or store.now()),
                ),
            )

        # 6. credentials
        for ref, c in expected["credentials"].items():
            s_name = str(c.get("site_name") or "")
            sid = target_site_ids.get(s_name) if s_name else None
            db.execute(
                """INSERT INTO credentials(ref, site_id, kind, label, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(ref) DO UPDATE SET
                     site_id=excluded.site_id,
                     kind=excluded.kind,
                     label=excluded.label,
                     updated_at=excluded.updated_at""",
                (
                    ref,
                    sid,
                    str(c.get("kind") or "token"),
                    str(c.get("label") or ""),
                    str(c.get("updated_at") or store.now()),
                ),
            )

        # 7. system_config
        for k, cfg in expected["configs"].items():
            db.execute(
                """INSERT INTO system_config(key, value, updated_at) VALUES(?,?,?)
                   ON CONFLICT(key) DO UPDATE SET
                     value=excluded.value, updated_at=excluded.updated_at
                   WHERE excluded.updated_at >= system_config.updated_at""",
                (k, str(cfg.get("value") or ""), str(cfg.get("updated_at") or store.now())),
            )

        # 8. runs + run_items (idempotent dedup by natural key incl. cdp_json)
        existing_runs = {
            (str(r["day"]), str(r["source"]), str(r["started_at"]), str(r["reason"] or ""), str(r["cdp_json"] or "{}"))
            for r in db.execute("SELECT day, source, started_at, reason, cdp_json FROM runs").fetchall()
        }
        for r in expected["runs"]:
            rk = (
                str(r["day"]),
                str(r["source"]),
                str(r["started_at"]),
                str(r.get("reason") or ""),
                str(r.get("cdp_json") or "{}"),
            )
            if rk in existing_runs:
                continue
            cur = db.execute(
                """INSERT INTO runs(day, source, started_at, finished_at, exit_code, reason, cdp_json)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    str(r["day"]),
                    str(r["source"]),
                    str(r["started_at"]),
                    r.get("finished_at"),
                    r.get("exit_code"),
                    str(r.get("reason") or ""),
                    str(r.get("cdp_json") or "{}"),
                ),
            )
            new_run_id = int(cur.lastrowid)
            existing_runs.add(rk)
            runs_inserted += 1
            for it in r.get("items") or []:
                s_name = str(it.get("site_name") or "")
                sid = target_site_ids.get(s_name)
                db.execute(
                    """INSERT INTO run_items(
                           run_id, site_id, site_name, status, stage, reason,
                           provider, latency_ms, evidence_json, created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        new_run_id,
                        sid,
                        s_name,
                        str(it.get("status") or "FAIL"),
                        str(it.get("stage") or ""),
                        str(it.get("reason") or ""),
                        str(it.get("provider") or ""),
                        int(it.get("latency_ms") or 0),
                        str(it.get("evidence_json") or "{}"),
                        str(it.get("created_at") or r["started_at"]),
                    ),
                )
                run_items_inserted += 1

        # 9. ai_inspections (idempotent dedup by natural key)
        existing_ai = {
            (str(r["day"]), str(r["source"]), str(r["model"]), str(r["created_at"]))
            for r in db.execute("SELECT day, source, model, created_at FROM ai_inspections").fetchall()
        }
        for ai in expected["ai_inspections"]:
            ak = (str(ai["day"]), str(ai["source"]), str(ai["model"]), str(ai["created_at"]))
            if ak in existing_ai:
                continue
            db.execute(
                """INSERT INTO ai_inspections(
                       day, source, model, prompt_tokens, completion_tokens, latency_ms,
                       status, summary, structured_json, remediation_log, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(ai["day"]),
                    str(ai["source"]),
                    str(ai["model"]),
                    int(ai.get("prompt_tokens") or 0),
                    int(ai.get("completion_tokens") or 0),
                    int(ai.get("latency_ms") or 0),
                    str(ai.get("status") or "ok"),
                    str(ai.get("summary") or ""),
                    str(ai.get("structured_json") or "{}"),
                    str(ai.get("remediation_log") or "[]"),
                    str(ai["created_at"]),
                ),
            )
            existing_ai.add(ak)
            ai_inserted += 1

    if sync_dispatch_pins and dispatch_db is not None:
        d_store = DispatchStore(dispatch_db)
        for name, s in expected["sites"].items():
            d_store.set_site_node(name, str(s["effective_node"]))

    return {
        "ok": True,
        "dry_run": False,
        "target": str(target),
        "backup_path": backup_path,
        "sites": len(expected["sites"]),
        "tasks": len(expected["tasks"]),
        "balances": len(expected["balances"]),
        "deleted_sites": len(expected["deleted_sites"]),
        "configs": len(expected["configs"]),
        "runs_inserted": runs_inserted,
        "run_items_inserted": run_items_inserted,
        "ai_inspections_inserted": ai_inserted,
        "conflicts": expected["conflicts"],
    }


def verify_parity(
    sources: list[tuple[str, Path]],
    target: Path,
    *,
    dispatch_db: Path | None = None,
    day: str = "",
) -> dict[str, Any]:
    """Compare merged target DB against expected deterministic output from sources."""
    if not target.is_file():
        return {
            "ok": False,
            "checked_sites": 0,
            "checked_tasks": 0,
            "checked_configs": 0,
            "mismatches": [{"kind": "target_missing", "key": str(target), "expected": "file", "actual": "missing"}],
        }

    pins = _load_dispatch_pins(dispatch_db)
    expected = _compute_expected_state(sources, pins)
    mismatches: list[dict[str, Any]] = []

    conn = _open_readonly(target)
    try:
        actual_sites = {
            str(r["name"]): dict(r)
            for r in conn.execute(
                "SELECT id, name, enabled, COALESCE(node,'') AS node, last_balance FROM sites"
            ).fetchall()
        }
        actual_deleted = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM deleted_sites").fetchall()
        }
        actual_configs = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM system_config").fetchall()
        }
        actual_health = {
            str(r["name"]): str(r["status"] or "active")
            for r in conn.execute(
                "SELECT s.name, sh.status FROM site_health sh JOIN sites s ON s.id=sh.site_id"
            ).fetchall()
        }
        task_sql = (
            "SELECT s.name, dt.day, dt.status FROM daily_tasks dt JOIN sites s ON s.id=dt.site_id"
            + (" WHERE dt.day=?" if day else "")
        )
        task_rows = conn.execute(task_sql, (day,) if day else ()).fetchall()
        actual_tasks = {(str(r["name"]), str(r["day"])): str(r["status"]) for r in task_rows}
    finally:
        conn.close()

    checked_sites = 0
    for name, exp_s in expected["sites"].items():
        checked_sites += 1
        act = actual_sites.get(name)
        if act is None:
            mismatches.append({"kind": "site_missing", "key": name, "expected": exp_s["effective_node"], "actual": None})
            continue
        if str(act["node"]) != str(exp_s["effective_node"]):
            mismatches.append(
                {
                    "kind": "site_node",
                    "key": name,
                    "expected": exp_s["effective_node"],
                    "actual": act["node"],
                }
            )
        if int(act["enabled"]) != int(exp_s.get("enabled") if exp_s.get("enabled") is not None else 1):
            mismatches.append(
                {
                    "kind": "site_enabled",
                    "key": name,
                    "expected": exp_s.get("enabled"),
                    "actual": act["enabled"],
                }
            )
        if exp_s.get("last_balance") is not None and act["last_balance"] != exp_s.get("last_balance"):
            mismatches.append(
                {
                    "kind": "site_last_balance",
                    "key": name,
                    "expected": exp_s.get("last_balance"),
                    "actual": act["last_balance"],
                }
            )

    for name, exp_h in expected["health"].items():
        act_h = actual_health.get(name)
        if act_h != str(exp_h.get("status") or "active"):
            mismatches.append(
                {
                    "kind": "site_health_status",
                    "key": name,
                    "expected": exp_h.get("status"),
                    "actual": act_h,
                }
            )

    for del_name in expected["deleted_sites"]:
        if del_name in actual_sites:
            mismatches.append(
                {"kind": "zombie_site", "key": del_name, "expected": "deleted", "actual": "present"}
            )
        if del_name not in actual_deleted:
            mismatches.append(
                {"kind": "missing_tombstone", "key": del_name, "expected": "tombstoned", "actual": "absent"}
            )

    checked_tasks = 0
    for (s_name, t_day), exp_t in expected["tasks"].items():
        if day and t_day != day:
            continue
        checked_tasks += 1
        act_status = actual_tasks.get((s_name, t_day))
        if act_status != str(exp_t.get("status")):
            mismatches.append(
                {
                    "kind": "task_status",
                    "key": f"{t_day}:{s_name}",
                    "expected": exp_t.get("status"),
                    "actual": act_status,
                }
            )

    checked_configs = 0
    for k, exp_cfg in expected["configs"].items():
        checked_configs += 1
        if actual_configs.get(k) != str(exp_cfg.get("value") or ""):
            mismatches.append(
                {
                    "kind": "config_value",
                    "key": k,
                    "expected": exp_cfg.get("value"),
                    "actual": actual_configs.get(k),
                }
            )

    return {
        "ok": len(mismatches) == 0,
        "checked_sites": checked_sites,
        "checked_tasks": checked_tasks,
        "checked_configs": checked_configs,
        "mismatches": mismatches,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Merge multi-node daily-checkin DBs into single authoritative v11 panel DB.")
    ap.add_argument("--source", action="append", default=[], help="Source DB in NODE=PATH format (repeatable)")
    ap.add_argument("--target", required=True, help="Target authoritative single DB path")
    ap.add_argument("--dispatch-db", default="", help="Optional dispatch.db path for site_nodes pin resolution")
    ap.add_argument("--day", default="", help="Optional YYYY-MM-DD day filter for parity verification")
    ap.add_argument("--dry-run", action="store_true", help="Compute merge plan without writing target")
    ap.add_argument("--no-backup", action="store_true", help="Skip pre-cutover SQLite backup of existing target")
    ap.add_argument("--sync-dispatch-pins", action="store_true", help="Backfill dispatch.db site_nodes pins after merge")
    ap.add_argument("--verify-parity", action="store_true", help="Verify parity after merging")
    ap.add_argument("--verify-only", action="store_true", help="Only run parity verification without modifying target")
    args = ap.parse_args(argv)

    sources = [_parse_source_arg(spec) for spec in args.source]
    if not sources:
        ap.error("at least one --source NODE=PATH is required")
    target = Path(args.target).expanduser()
    dispatch_db = Path(args.dispatch_db).expanduser() if args.dispatch_db else None

    if args.verify_only:
        parity = verify_parity(sources, target, dispatch_db=dispatch_db, day=args.day)
        print(json.dumps({"parity": parity}, ensure_ascii=False, indent=2))
        return 0 if parity["ok"] else 2

    result = merge_sources_to_single_db(
        sources,
        target,
        dispatch_db=dispatch_db,
        dry_run=args.dry_run,
        backup=not args.no_backup,
        sync_dispatch_pins=args.sync_dispatch_pins,
    )
    output: dict[str, Any] = {"merge": result}
    exit_code = 0
    if args.verify_parity and not args.dry_run:
        parity = verify_parity(sources, target, dispatch_db=dispatch_db, day=args.day)
        output["parity"] = parity
        if not parity["ok"]:
            exit_code = 2
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
