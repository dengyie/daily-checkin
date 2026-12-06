"""Incremental HTTP sync protocol between executor nodes and single authoritative panel DB."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlparse

from checkin_core.dispatch import _NoRedirectHandler
from checkin_core.outbox import EventOutbox
from checkin_core.store import SystemStore

SYNC_MODE_ENV = "DAILY_CHECKIN_SYNC_MODE"
PANEL_AUTHORITY_ENV = "DAILY_CHECKIN_PANEL_AUTHORITY"
NODE_NAME_ENV = "DAILY_CHECKIN_NODE_NAME"


def sync_mode() -> str:
    """Return 'legacy_scp' (default), 'events', or 'dual'."""
    raw = os.environ.get(SYNC_MODE_ENV, "").strip().lower()
    if raw in ("events", "dual", "legacy_scp"):
        return raw
    return "legacy_scp"


def panel_authority() -> str:
    """Return 'replica' (default Phase 0/1 mode) or 'single_db' (Phase 2 authority)."""
    raw = os.environ.get(PANEL_AUTHORITY_ENV, "").strip().lower()
    if raw in ("single_db", "replica"):
        return raw
    return "replica"


def current_node_name() -> str:
    raw = os.environ.get(NODE_NAME_ENV, "").strip()
    if raw:
        return raw
    return "win" if sys.platform == "win32" else "mac"


def _validate_callback_base(callback_url: str) -> str:
    base = str(callback_url or "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid sync callback_url: {callback_url!r}")
    return base


def push_outbox_events(
    callback_url: str,
    node_token: str,
    node: str,
    outbox: EventOutbox,
    *,
    timeout_s: float = 15.0,
    batch_size: int = 100,
    max_batches: int = 20,
) -> dict[str, Any]:
    """Drain pending outbox events to the panel's `/api/sync/events` endpoint."""
    base = _validate_callback_base(callback_url)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    total_pushed = 0
    total_acked = 0

    for _ in range(max(1, int(max_batches))):
        batch = outbox.pending(limit=batch_size)
        if not batch:
            break
        body = json.dumps({"node": node, "events": batch}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/sync/events",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Node-Token": node_token,
                "User-Agent": "DailyCheckinSync/2",
            },
            method="POST",
        )
        with opener.open(req, timeout=timeout_s) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"sync events HTTP {resp.status}")
            res = json.loads(resp.read(1_048_576).decode("utf-8") or "{}")
        acked_ids = res.get("acked_event_ids") or []
        acked = outbox.ack(acked_ids)
        total_pushed += len(batch)
        total_acked += acked
        if len(acked_ids) < len(batch):
            break

    return {
        "ok": True,
        "pushed": total_pushed,
        "acked": total_acked,
        "remaining": outbox.pending_count(),
    }


def pull_panel_delta(
    callback_url: str,
    node_token: str,
    node: str,
    store: SystemStore,
    *,
    day: str = "",
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Pull panel-side catalog/task/config delta and apply locally."""
    base = _validate_callback_base(callback_url)
    since = ""
    with store.connect() as db:
        row = db.execute("SELECT value FROM meta WHERE key='sync_pull_cursor'").fetchone()
        if row:
            since = str(row["value"] or "").strip()

    params: dict[str, str] = {"node": node}
    if since:
        params["since"] = since
    if day:
        params["day"] = day
    qs = urlencode(params)

    req = urllib.request.Request(
        f"{base}/api/sync/pull?{qs}",
        headers={
            "X-Node-Token": node_token,
            "User-Agent": "DailyCheckinSync/2",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout_s) as resp:
        if resp.status != 200:
            raise RuntimeError(f"sync pull HTTP {resp.status}")
        delta = json.loads(resp.read(4_194_304).decode("utf-8") or "{}")

    counts = store.apply_panel_delta(delta)
    server_time = str(delta.get("server_time") or "").strip()
    if server_time:
        with store.connect(immediate=True) as db:
            db.execute(
                "INSERT INTO meta(key,value) VALUES('sync_pull_cursor',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (server_time,),
            )
    return {"ok": True, "applied": counts, "cursor": server_time or since}
