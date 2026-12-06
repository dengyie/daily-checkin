"""Durable local transactional outbox for incremental node -> panel sync."""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Sequence

from checkin_core.store import SystemStore

OUTBOX_ENABLED_ENV = "DAILY_CHECKIN_OUTBOX_ENABLED"


def outbox_enabled() -> bool:
    """True when outbox event recording is enabled via sync mode or flag."""
    mode = os.environ.get("DAILY_CHECKIN_SYNC_MODE", "").strip().lower()
    if mode in ("events", "dual"):
        return True
    flag = os.environ.get(OUTBOX_ENABLED_ENV, "").strip().lower()
    return flag in ("1", "true", "yes", "on")


class EventOutbox:
    """SQLite-backed outbox inside the node's local SystemStore."""

    def __init__(self, store: SystemStore, node: str = ""):
        self.store = store
        self.node = str(node or "").strip()

    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        event_id: str | None = None,
    ) -> str:
        eid = event_id or f"ev_{datetime.now().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(6)}"
        now = self.store.now()
        with self.store.connect(immediate=True) as db:
            db.execute(
                """INSERT INTO outbox_events(event_id, node, kind, payload_json, created_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(event_id) DO NOTHING""",
                (
                    eid,
                    self.node,
                    str(kind).strip(),
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
        return eid

    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT seq, event_id, node, kind, payload_json, created_at
                   FROM outbox_events
                   WHERE acked_at IS NULL
                   ORDER BY seq ASC
                   LIMIT ?""",
                (safe_limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            out.append({
                "seq": int(row["seq"]),
                "event_id": str(row["event_id"]),
                "node": str(row["node"] or self.node),
                "kind": str(row["kind"]),
                "payload": payload,
                "created_at": str(row["created_at"]),
            })
        return out

    def ack(self, event_ids: Sequence[str]) -> int:
        ids = [str(x).strip() for x in event_ids if str(x).strip()]
        if not ids:
            return 0
        now = self.store.now()
        placeholders = ",".join("?" for _ in ids)
        with self.store.connect(immediate=True) as db:
            cur = db.execute(
                f"UPDATE outbox_events SET acked_at=? WHERE event_id IN ({placeholders}) AND acked_at IS NULL",
                [now, *ids],
            )
            return cur.rowcount

    def pending_count(self) -> int:
        with self.store.connect() as db:
            row = db.execute("SELECT COUNT(*) FROM outbox_events WHERE acked_at IS NULL").fetchone()
            return int(row[0]) if row else 0

    def prune_acked(self, keep_days: int = 7) -> int:
        days = int(keep_days)
        with self.store.connect(immediate=True) as db:
            if days <= 0:
                cur = db.execute("DELETE FROM outbox_events WHERE acked_at IS NOT NULL")
            else:
                cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
                cur = db.execute(
                    "DELETE FROM outbox_events WHERE acked_at IS NOT NULL AND acked_at < ?",
                    (cutoff,),
                )
            return cur.rowcount


def enqueue_best_effort(
    store: SystemStore,
    kind: str,
    payload: dict[str, Any],
    *,
    node: str = "",
) -> str | None:
    """Append an outbox event if outbox mode is active; never raises."""
    if not outbox_enabled():
        return None
    try:
        resolved_node = node or os.environ.get("DAILY_CHECKIN_NODE_NAME", "").strip()
        if not resolved_node:
            resolved_node = "win" if os.name == "nt" else "mac"
        return EventOutbox(store, node=resolved_node).enqueue(kind, payload)
    except Exception:
        return None
