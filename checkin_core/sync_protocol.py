"""Incremental HTTP sync protocol between executor nodes and single authoritative panel DB."""
from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlparse

from checkin_core.dispatch import _NoRedirectHandler
from checkin_core.outbox import EventOutbox
from checkin_core.store import SystemStore, store_from_env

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


def _chunk_events_by_bytes(
    node: str,
    events: list[dict[str, Any]],
    max_batch_bytes: int,
) -> list[list[dict[str, Any]]]:
    """Split outbox events into UTF-8 JSON payloads bounded by `max_batch_bytes`."""
    limit = max(1, int(max_batch_bytes))
    envelope_bytes = len(json.dumps({"node": node, "events": []}, ensure_ascii=False).encode("utf-8"))
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_bytes = envelope_bytes
    for ev in events:
        ev_bytes = len(json.dumps(ev, ensure_ascii=False).encode("utf-8")) + (2 if cur else 0)
        if cur and cur_bytes + ev_bytes > limit:
            chunks.append(cur)
            cur = [ev]
            cur_bytes = envelope_bytes + len(json.dumps(ev, ensure_ascii=False).encode("utf-8"))
        else:
            cur.append(ev)
            cur_bytes += ev_bytes
    if cur:
        chunks.append(cur)
    return chunks


def push_outbox_events(
    callback_url: str,
    node_token: str,
    node: str,
    outbox: EventOutbox,
    *,
    timeout_s: float = 15.0,
    batch_size: int = 100,
    max_batches: int = 20,
    max_batch_bytes: int = 512_000,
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
        partial_ack = False
        for chunk in _chunk_events_by_bytes(node, batch, max_batch_bytes):
            body = json.dumps({"node": node, "events": chunk}, ensure_ascii=False).encode("utf-8")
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
            total_pushed += len(chunk)
            total_acked += acked
            if len(acked_ids) < len(chunk):
                partial_ack = True
                break
        if partial_ack:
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


def resolve_sync_callback_url(callback_url: str = "", tunnel_port: str = "") -> str:
    """Prefer loopback callback tunnel when reachable so node-side proxies cannot interfere."""
    raw_port = str(tunnel_port or os.environ.get("DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT", "")).strip()
    if raw_port.isdigit() and int(raw_port) > 0:
        port = int(raw_port)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return f"http://127.0.0.1:{port}"
        except OSError:
            pass
    return str(callback_url or os.environ.get("DAILY_CHECKIN_DISPATCH_CALLBACK_URL", "")).strip()


def sync_once_from_env() -> dict[str, Any]:
    """Run one push+pull sync cycle using standard environment variables."""
    cb = resolve_sync_callback_url()
    tok = os.environ.get("DAILY_CHECKIN_DISPATCH_TOKEN", "").strip()
    if not cb or not tok:
        raise RuntimeError("DAILY_CHECKIN_DISPATCH_CALLBACK_URL and DAILY_CHECKIN_DISPATCH_TOKEN are required")
    store = store_from_env()
    node = current_node_name()
    outbox = EventOutbox(store, node=node)
    push_res = push_outbox_events(cb, tok, node, outbox)
    pull_res = pull_panel_delta(cb, tok, node, store)
    return {"ok": True, "node": node, "callback": cb, "push": push_res, "pull": pull_res}


if __name__ == "__main__":
    try:
        summary = sync_once_from_env()
        print(json.dumps(summary, ensure_ascii=False))
        raise SystemExit(0)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
