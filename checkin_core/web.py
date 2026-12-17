"""Local-only control plane and web API for daily-checkin."""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import queue
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import urllib.request

from checkin_core.keychain import CredentialStore, make_ref, credential_store_from_env
from checkin_core.notify import _send_telegram_raw
from checkin_core.store import (
    SystemStore,
    store_from_env,
    obsidian_daily_task_path,
    read_only_tasks,
    read_only_balance_history,
)
from checkin_core.dispatch import (
    DeliveryWorker,
    DispatchStore,
    _NoRedirectHandler,
    convention_node_for_site,
    dispatch_db_path,
    dispatch_mode,
    make_delivery_worker,
)
from checkin_core.sync_protocol import panel_authority
from checkin_core.web_support.executor import JobExecutor
from checkin_core.web_support.replicas import (
    NODE_REPLICAS_ENV,
    _dedupe_tasks_by_owner,
    node_replicas,
)
from checkin_core.web_support.security import (
    CORS_ALLOW_HEADERS,
    CORS_ALLOW_METHODS,
    CORS_ORIGINS_ENV,
    CSRF_FILENAME,
    SECRET_MASK,
    TOKEN_FILENAME,
    WEB_PASSWORD_ENV,
    _AuthRateLimiter,
    _clean_site_name,
    _constant_eq,
    _validate_ai_test_url,
    allowed_cors_origins,
    include_cors_headers,
    load_or_create_csrf,
    load_or_create_token,
    mask_config_secrets,
    unmask_incoming_config_secrets,
    web_password,
)

_STDLIB_URLOPEN = urllib.request.urlopen


def _open_ai_test_request(req, *, timeout: float, context):
    """Send `/api/ai/test` request without following redirects (unless mocked in tests)."""
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout, context=context)
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=context),
    )
    return opener.open(req, timeout=timeout)

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_CRED_KINDS = {"token", "cookie", "password"}


class CheckinWebApp:
    def __init__(
        self,
        store: SystemStore | None = None,
        credentials=None,
        require_auth: bool = True,
    ):
        self.require_auth = require_auth
        self.store = store or store_from_env()
        self.token_path = self.store.path.parent / TOKEN_FILENAME
        self.auth_token, self.token_created = load_or_create_token(self.token_path)
        self.credentials = credentials or credential_store_from_env()
        self.csrf_path = self.store.path.parent / CSRF_FILENAME
        self.csrf = load_or_create_csrf(self.csrf_path)
        self._auth_limiter = _AuthRateLimiter()
        # Dispatch mode: the cloud panel ("remote") only enqueues durable jobs
        # and pushes them to executor-node agents; it never spawns a local
        # runner (there is no CDP browser on the panel host). Local mode keeps
        # the legacy in-process executor untouched.
        self.dispatch_mode = dispatch_mode()
        self.dispatch: DispatchStore | None = None
        self.delivery: DeliveryWorker | None = None
        if self.dispatch_mode == "remote":
            self.dispatch = DispatchStore(dispatch_db_path(self.store.path))
            # Naming-convention routing gets a reality check against what each
            # node actually runs: the panel can read every node's replica, so
            # a `_win`-suffixed site that lives on mac (yunzhi_win) is routed
            # by evidence, not by its name.
            self.dispatch.node_sites_provider = self._make_node_sites_provider()
            self.executor = JobExecutor(self.store, start_worker=False)
            self.delivery = make_delivery_worker(self.dispatch)
        else:
            self.executor = JobExecutor(self.store)
            # Durable jobs survived a possible earlier web-process crash; requeue
            # any that were still pending before the API went away.
            self.executor.recover_stale_jobs()

    # Paths whose writes are only meaningful on the executor node that owns
    # the authoritative DB (the panel host's system.db is a synced replica
    # that would be clobbered by the next push). The panel rejects them with
    # a clear operator-facing message instead of silently losing the data.
    REMOTE_BLOCKED_WRITE_PATHS = frozenset({
        "/api/sync/obsidian",
        # Everything below was removed from this list and dispatches to the
        # owning executor node instead (authoritative DB + keychain live
        # there): add_site (/api/tasks), update_site (/api/sites/update),
        # set_credential/delete_credential (/api/credentials*),
        # update_config (/api/config/update), delete_site (/api/sites/delete).
    })
    REMOTE_BLOCKED_MESSAGE = "看板模式下该操作需在执行节点本地完成（权威数据在 Mac 节点）"

    def _make_node_sites_provider(self):
        """Build the DispatchStore.node_sites_provider callback.

        Returns ``{node: set(site names that node actually runs)}`` gathered
        from the primary store (default node) and each node's read-only
        replica. Memoization (TTL) lives in DispatchStore._memoize_node_sites;
        this function only does the raw reads.
        """
        store = self.store
        dispatch = self.dispatch

        def _read_sites_sqlite(path: Path, ro: bool) -> set[str]:
            if ro:
                uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
                db = sqlite3.connect(uri, uri=True, timeout=5)
            else:
                db = sqlite3.connect(path, timeout=5)
            try:
                rows = db.execute("SELECT name FROM sites WHERE enabled=1").fetchall()
                return {str(r[0]) for r in rows}
            finally:
                db.close()

        def provider() -> dict[str, set[str]]:
            data: dict[str, set[str]] = {}
            try:
                default_node = dispatch.default_node()
            except Exception:
                default_node = None
            if panel_authority() == "single_db":
                db = None
                try:
                    db = sqlite3.connect(store.path, timeout=5)
                    rows = db.execute(
                        "SELECT name, COALESCE(node, '') FROM sites WHERE enabled=1"
                    ).fetchall()
                    fallback = str(default_node or "")
                    for s_name, s_node in rows:
                        owner = str(s_node or "").strip() or fallback
                        if owner:
                            data.setdefault(owner, set()).add(str(s_name))
                except sqlite3.Error:
                    pass
                finally:
                    if db is not None:
                        db.close()
                return data
            if default_node:
                try:
                    data[str(default_node)] = _read_sites_sqlite(store.path, ro=False)
                except sqlite3.Error:
                    pass
            for node, replica_path in node_replicas().items():
                try:
                    data[node] = _read_sites_sqlite(replica_path, ro=True)
                except sqlite3.Error:
                    continue  # replica mid-replacement: leave it unknown
            return data

        return dispatch._memoize_node_sites(provider)

    def _wake_delivery(self) -> None:
        """Nudge the dispatch sweeper so a new job/result is handled at once."""
        if self.delivery is not None and self.delivery.auto_wake:
            self.delivery.wake()

    def _dispatch_write(self, kind: str, payload: dict, node_hint: str | None = None):
        """Enqueue an authoritative-write job for the owning executor node and
        return the 202 payload the frontend's dispatch-tracking toast expects.
        Every panel write that lands in the authoritative DB / keychain goes
        through this: the panel replica must never be written directly."""
        node = node_hint
        site = str(payload.get("site") or "").strip()
        if not node and site:
            node = self.dispatch.node_for_site_with_evidence(site)
        if not node:
            node = self.dispatch.default_node()
        job_id = self.dispatch.enqueue(kind, payload=payload, node=node)
        self._wake_delivery()
        return {
            "ok": True,
            "queued": True,
            "job_id": job_id,
            "node": node,
            "mode": "remote",
        }

    def handler(self):
        app = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "DailyCheckin/1"

            def log_message(self, format: str, *args) -> None:
                try:
                    print(f"web {self.address_string()} {format % args}", flush=True)
                except Exception:
                    pass

            def allowed_host(self) -> bool:
                host = self.headers.get("Host", "").split(":", 1)[0].strip("[]").lower()
                return host in {
                    "127.0.0.1",
                    "localhost",
                    "::1",
                    "check.example.com",
                    "check-api.example.com",
                    "check.mangoqwq.com",
                    "check-api.mangoqwq.com",
                }

            def send_json(self, data, status=HTTPStatus.OK):
                raw = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                include_cors_headers(self)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def read_json(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0:
                    raise ValueError("invalid Content-Length")
                if length > 1_000_000:
                    raise ValueError("request too large")
                ct = self.headers.get("Content-Type", "")
                if ct and not ct.split(";")[0].strip().lower() == "application/json":
                    raise ValueError("Content-Type must be application/json")
                return json.loads(self.rfile.read(length) or b"{}")

            def check_csrf(self) -> bool:
                return secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), app.csrf)

            def _client_ip(self) -> str:
                peer = (self.client_address[0] if self.client_address else "").split("%", 1)[0].strip()
                trust_proxy = os.environ.get("DAILY_CHECKIN_TRUST_PROXY", "").strip() == "1"
                peer_is_loopback = False
                if peer:
                    try:
                        peer_is_loopback = ipaddress.ip_address(peer).is_loopback
                    except ValueError:
                        peer_is_loopback = peer in ("127.0.0.1", "::1", "localhost")
                if peer_is_loopback or trust_proxy:
                    fwd = (self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
                    if fwd:
                        return fwd
                return peer or "unknown"

            def _auth_attempt_present(self) -> bool:
                return bool(
                    (self.headers.get("X-DailyCheckin-Password") or "").strip()
                    or (self.headers.get("Authorization") or "").strip()
                )

            def check_auth(self) -> bool:
                if not getattr(app, "require_auth", True) or os.environ.get("DAILY_CHECKIN_NO_AUTH") == "1":
                    return True
                client_ip = self._client_ip()
                if app._auth_limiter.is_limited(client_ip):
                    return False
                # Password gate (X-DailyCheckin-Password) takes precedence.
                pwd = web_password()
                req_pwd = (self.headers.get("X-DailyCheckin-Password") or "").strip()
                if pwd is not None and _constant_eq(req_pwd, pwd):
                    app._auth_limiter.reset(client_ip)
                    return True
                if pwd is not None:
                    if self._auth_attempt_present():
                        app._auth_limiter.record_failure(client_ip)
                    return False
                # Legacy/token fallback: Authorization: Bearer <web.token>
                header = self.headers.get("Authorization", "")
                scheme, _, token = header.partition(" ")
                if scheme.lower() != "bearer" or not token:
                    if self._auth_attempt_present():
                        app._auth_limiter.record_failure(client_ip)
                    return False
                if _constant_eq(token.strip(), app.auth_token):
                    app._auth_limiter.reset(client_ip)
                    return True
                app._auth_limiter.record_failure(client_ip)
                return False

            def _send_auth_rejected(self) -> None:
                if app._auth_limiter.is_limited(self._client_ip()):
                    self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
                    raw = json.dumps({"error": "too many failed auth attempts"}, ensure_ascii=False).encode()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Retry-After", "60")
                    include_cors_headers(self)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(raw)
                    return
                if self.command == "HEAD":
                    self.send_response(HTTPStatus.UNAUTHORIZED)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    include_cors_headers(self)
                    self.end_headers()
                    return
                self.send_json({"error": "auth"}, HTTPStatus.UNAUTHORIZED)

            def check_node_token(self) -> str | None:
                """Authenticate an executor-node callback via X-Node-Token.

                Returns the authenticated node name, or None. Machine-to-machine
                path: intentionally bypasses web auth/CSRF but still passes the
                allowed_host gate checked by every do_* entrypoint.
                """
                if not app.dispatch:
                    return None
                token = (self.headers.get("X-Node-Token") or "").strip()
                return app.dispatch.verify_node_token(token)

            def handle_dispatch_api(self, path: str) -> None:
                node = self.check_node_token()
                if not node:
                    self.send_json({"error": "auth"}, HTTPStatus.UNAUTHORIZED)
                    return
                if path == "/api/dispatch/heartbeat":
                    app.dispatch.heartbeat(node)
                    self.send_json({"ok": True, "node": node})
                    return
                if path == "/api/dispatch/result":
                    try:
                        body = self.read_json()
                    except ValueError as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                        return
                    status = str(body.get("status") or "").strip()
                    if status not in ("done", "failed"):
                        self.send_json(
                            {"error": "status must be 'done' or 'failed'"},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    try:
                        job_id = int(body.get("job_id"))
                    except (TypeError, ValueError):
                        self.send_json({"error": "job_id required"}, HTTPStatus.BAD_REQUEST)
                        return
                    exit_code = body.get("exit_code")
                    try:
                        exit_code = int(exit_code) if exit_code is not None else None
                    except (TypeError, ValueError):
                        exit_code = None
                    message = str(body.get("message") or "")[:4000]
                    if not app.dispatch.finish(job_id, node, status, exit_code, message):
                        # Wrong owner / unknown job / non-running state.
                        self.send_json(
                            {"error": "job not finishable by this node"},
                            HTTPStatus.CONFLICT,
                        )
                        return
                    if status == "done":
                        self._echo_remote_write(job_id, node)
                    app._wake_delivery()
                    self.send_json({"ok": True, "job_id": job_id, "status": status})
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def handle_sync_get(self, path: str) -> None:
                """Handle node-authenticated GET /api/sync/* pull endpoints."""
                node = self.check_node_token()
                if not node:
                    self.send_json({"error": "auth"}, HTTPStatus.UNAUTHORIZED)
                    return
                if path == "/api/sync/pull":
                    try:
                        parsed = urlparse(self.path)
                        params = parse_qs(parsed.query)
                        since = (params.get("since") or [""])[0]
                        day = (params.get("day") or [""])[0] or datetime.now().strftime("%Y-%m-%d")
                        delta = app.store.export_node_delta(node, since=since, day=day)
                        self.send_json(delta)
                    except ValueError as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    except Exception:
                        logging.exception("sync pull failed for node %s", node)
                        self.send_json({"error": "internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def handle_sync_post(self, path: str) -> None:
                """Handle node-authenticated POST /api/sync/* ingestion endpoints."""
                node = self.check_node_token()
                if not node:
                    self.send_json({"error": "auth"}, HTTPStatus.UNAUTHORIZED)
                    return
                if path == "/api/sync/events":
                    try:
                        body = self.read_json()
                    except ValueError as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                        return
                    if not isinstance(body, dict):
                        self.send_json({"error": "body must be a JSON object"}, HTTPStatus.BAD_REQUEST)
                        return
                    events = body.get("events")
                    if not isinstance(events, list):
                        self.send_json({"error": "events must be a list"}, HTTPStatus.BAD_REQUEST)
                        return
                    try:
                        res = app.store.apply_sync_events(node, events)
                        if panel_authority() != "single_db":
                            self._checkpoint_replica_wal()
                        if app.dispatch is not None:
                            getattr(app.dispatch.node_sites_provider, "invalidate", lambda: None)()
                        self.send_json({"ok": True, "node": node, **res})
                    except ValueError as exc:
                        self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    except Exception:
                        logging.exception("sync events ingest failed for node %s", node)
                        self.send_json({"error": "internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def _echo_remote_write(self, job_id: int, node: str) -> None:
                """Replay a fast config write locally the moment a node reports done.

                The panel replica would otherwise stay stale until the node's
                scp DB sync lands (~2-10s), which is the whole wait behind a
                manual completion click. Replaying the same write here is
                idempotent — the later scp carries identical state.
                """
                try:
                    job = app.dispatch.get_job(job_id)
                except Exception:
                    job = None
                if not job:
                    return
                kind = job.get("kind")
                payload = job.get("payload") or {}
                try:
                    if kind in ("manual", "delete_site"):
                        # 2026-11-30 (D4): both kinds are propagation-only since
                        # the direct-write contract (2026-11-29). Every "manual"
                        # job enqueued by the panel carries an explicit "action"
                        # (/api/tasks/complete) and the agent's _run_manual
                        # reconciles the authoritative DB toward that already-
                        # recorded decision — replaying here would be a no-op at
                        # best and a toggle race at worst. Same for delete_site:
                        # the replica already holds the tombstone (replay would
                        # raise on the missing row). Nothing to echo.
                        site = str(payload.get("site") or "").strip()
                        if site:
                            logging.info(
                                "%s job #%s reported done for %s; panel applied it directly",
                                kind, job_id, site,
                            )
                    elif kind == "update_site":
                        site = str(payload.get("site") or "").strip()
                        if not site:
                            return
                        updates = {
                            k: payload[k]
                            for k in ("checkin_mode", "tags", "enabled", "url", "provider")
                            if k in payload
                        }
                        if updates:
                            app.store.update_site_config(site, **updates)
                            self._checkpoint_replica_wal()
                except Exception:
                    # Echo is an optimization; the scp sync is the source of truth.
                    logging.exception(
                        "echo replay of job #%s from node %s failed", job_id, node
                    )

            def _checkpoint_replica_wal(self) -> None:
                """Flush the replica WAL after an echo write.

                The per-node sync dance (sync-db-to-panel-mac.sh) atomically mv's a
                whole new system.db over the replica while deliberately leaving
                any system.db-wal in place — safe only while the panel never
                writes. Echo writes break that premise: an un-checkpointed WAL
                would replay stale echo-era pages over the freshly synced DB.
                """
                try:
                    app.store.checkpoint_wal()
                except Exception:
                    logging.exception("replica WAL checkpoint after echo failed")

            def do_HEAD(self):
                if not self.allowed_host():
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                path = urlparse(self.path).path
                if path.startswith("/api/") and not self.check_auth():
                    self._send_auth_rejected()
                    return
                if path == "/api/state":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    include_cors_headers(self)
                    self.end_headers()
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def do_GET(self):
                if not self.allowed_host():
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                path = urlparse(self.path).path
                if path.startswith("/api/sync/") and path != "/api/sync/obsidian":
                    self.handle_sync_get(path)
                    return
                if path.startswith("/api/") and not self.check_auth():
                    self._send_auth_rejected()
                    return
                if path == "/api/state":
                    day = datetime.now().strftime("%Y-%m-%d")
                    if app.dispatch_mode == "remote":
                        default_node = app.dispatch.default_node()
                        site_nodes = app.dispatch.site_node_map()
                        if panel_authority() == "single_db":
                            # Single authoritative DB holds all nodes' rows directly.
                            data = app.store.snapshot(day, materialize=False)
                            data["jobs"] = app.dispatch.jobs(30)
                            rows = []
                            for t in data["tasks"]:
                                row = dict(t)
                                row["node"] = (
                                    str(row.get("node") or row.get("site_node") or "").strip()
                                    or site_nodes.get(str(row.get("name") or ""))
                                    or default_node
                                )
                                rows.append(row)
                            data["tasks"] = _dedupe_tasks_by_owner(rows, site_nodes)
                            data["dispatch"] = {
                                "mode": "remote",
                                "authority": "single_db",
                                "default_node": default_node,
                                "nodes": app.dispatch.nodes(),
                            }
                        else:
                            # Panel host: read-only replica + dispatch queue view.
                            data = app.store.snapshot(day, materialize=False)
                            data["jobs"] = app.dispatch.jobs(30)
                            # Unified multi-node task list: default node's rows
                            # from the primary replica, other nodes' rows merged
                            # from their own read-only replicas; each row carries
                            # its execution channel in "node".
                            for t in data["tasks"]:
                                t["node"] = default_node
                            rows = list(data["tasks"])
                            for node, replica_path in node_replicas().items():
                                for t in read_only_tasks(replica_path, day):
                                    t["node"] = node
                                    rows.append(t)
                            # Collapse duplicated names: a site has exactly ONE
                            # owner (the site_nodes pin), otherwise the same
                            # enabled site renders twice (hiyo/relayfor were
                            # enabled on both mac and win on 2026-11-09).
                            deduped = _dedupe_tasks_by_owner(rows, site_nodes)
                            overrides = app.dispatch.get_panel_overrides(day)
                            if overrides:
                                merged_tasks = []
                                for t in deduped:
                                    ov = overrides.get(str(t.get("name") or ""))
                                    if ov:
                                        ov_ts = str(ov.get("updated_at") or "")
                                        row_ts = str(t.get("updated_at") or "")
                                        if ov.get("action") == "delete_site":
                                            continue
                                        if ov_ts >= row_ts:
                                            t = dict(t)
                                            if ov.get("action") == "mark_done":
                                                t["status"] = "done"
                                                t["last_reason"] = "manual_confirmed"
                                            elif ov.get("action") == "revert":
                                                t["status"] = "pending"
                                                t["last_reason"] = "manual_reverted"
                                            t["updated_at"] = ov_ts
                                    merged_tasks.append(t)
                                deduped = merged_tasks
                            data["tasks"] = deduped
                            data["dispatch"] = {
                                "mode": "remote",
                                "authority": "replica",
                                "default_node": default_node,
                                "nodes": app.dispatch.nodes(),
                            }
                    else:
                        data = app.store.snapshot(day)
                    data["csrf"] = app.csrf
                    self.send_json(data)
                    return
                if path == "/api/config":
                    configs = app.store.get_all_configs()
                    self.send_json({"ok": True, "configs": mask_config_secrets(configs)})
                    return
                if path == "/api/ai/latest":
                    parsed = urlparse(self.path)
                    params = parse_qs(parsed.query)
                    day = (params.get("day") or [None])[0] or datetime.now().strftime("%Y-%m-%d")
                    inspection = app.store.get_latest_ai_inspection(day)
                    self.send_json({"ok": True, "inspection": inspection})
                    return
                if path == "/api/sites/balance/history":
                    parsed = urlparse(self.path)
                    params = parse_qs(parsed.query)
                    site_name_raw = (params.get("site") or [None])[0]
                    if not site_name_raw:
                        self.send_json({"error": "site parameter required"}, HTTPStatus.BAD_REQUEST)
                        return
                    site_name = unquote(site_name_raw).strip()
                    limit_raw = (params.get("limit") or [None])[0]
                    limit = 30
                    if limit_raw:
                        try:
                            limit = max(1, min(int(limit_raw), 100))
                        except (ValueError, TypeError):
                            limit = 30
                    history = app.store.get_site_balance_history(site_name, limit=limit)
                    if not history and app.dispatch_mode == "remote":
                        for replica_path in node_replicas().values():
                            history = read_only_balance_history(replica_path, site_name, limit=limit)
                            if history:
                                break
                    self.send_json({"ok": True, "site": site_name, "history": history})
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def do_OPTIONS(self):
                if not self.allowed_host():
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                origin = self.headers.get("Origin", "").strip().rstrip("/")
                if origin not in allowed_cors_origins():
                    self.send_json({"error": "origin"}, HTTPStatus.FORBIDDEN)
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                include_cors_headers(self)
                self.send_header("Access-Control-Allow-Methods", CORS_ALLOW_METHODS)
                self.send_header("Access-Control-Allow-Headers", CORS_ALLOW_HEADERS)
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Access-Control-Request-Method, Access-Control-Request-Headers")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                if not self.allowed_host():
                    print(f"web [rejected:host] {self.path} host={self.headers.get('Host')}", flush=True)
                    self.send_json({"error": "host"}, HTTPStatus.FORBIDDEN)
                    return
                path = urlparse(self.path).path
                # Executor-node callbacks (result/heartbeat) authenticate with
                # the per-node token, not the web password/CSRF pair.
                if path.startswith("/api/dispatch/"):
                    self.handle_dispatch_api(path)
                    return
                if path.startswith("/api/sync/") and path != "/api/sync/obsidian":
                    self.handle_sync_post(path)
                    return
                if not self.check_auth():
                    print(f"web [rejected:auth] {self.path}", flush=True)
                    self._send_auth_rejected()
                    return
                if not self.check_csrf():
                    print(f"web [rejected:csrf] {self.path}", flush=True)
                    self.send_json({"error": "csrf"}, HTTPStatus.FORBIDDEN)
                    return
                try:
                    body = self.read_json()
                    if app.dispatch_mode == "remote" and path in app.REMOTE_BLOCKED_WRITE_PATHS:
                        self.send_json({"error": app.REMOTE_BLOCKED_MESSAGE}, HTTPStatus.BAD_REQUEST)
                        return
                    if path == "/api/run":
                        raw_names = body.get("sites") or []
                        if not isinstance(raw_names, list):
                            raise ValueError("sites must be a list")
                        names = [_clean_site_name(n) for n in raw_names]
                        names = [n for n in names if n]
                        for n in names:
                            if "," in n:
                                raise ValueError("site name cannot contain commas")
                        if app.dispatch_mode == "remote":
                            if not names:
                                # Full-batch run fans out to EVERY registered
                                # node: each agent executes its own enabled
                                # catalog against its own authoritative DB in
                                # parallel — one click, all platforms together.
                                jobs = []
                                for node in app.dispatch.registered_nodes():
                                    job_id = app.dispatch.enqueue("all", node=node)
                                    jobs.append({"job_id": job_id, "node": node, "sites": []})
                                payload = {"mode": "remote", "jobs": jobs}
                                if len(jobs) == 1:
                                    payload["job_id"] = jobs[0]["job_id"]
                                    payload["node"] = jobs[0]["node"]
                                # 2026-11-17: this branch was the only enqueue
                                # path that never nudged the delivery sweeper,
                                # so a fresh "run all" job waited up to a full
                                # sweep interval (30s) — and with the node
                                # tunnel down it just sat queued with no
                                # feedback. Wake immediately like every other
                                # enqueue site does.
                                app._wake_delivery()
                                self.send_json(payload, HTTPStatus.ACCEPTED)
                                return
                            # Multi-node routing: group the requested sites by
                            # their pinned executor node (site_nodes map, else
                            # the default node) and enqueue one job per node,
                            # so a mixed Mac/Windows selection fans out into
                            # per-node jobs that run against each node's own
                            # authoritative DB.
                            groups = app.dispatch.resolve_nodes_for_sites(names)
                            jobs = []
                            for node, node_names in groups.items():
                                job_id = app.dispatch.enqueue(
                                    "site", site_names=node_names, node=node
                                )
                                jobs.append({"job_id": job_id, "node": node, "sites": node_names})
                            payload = {"mode": "remote", "jobs": jobs}
                            if len(jobs) == 1:
                                # Back-compat single-job shape for the frontend.
                                payload["job_id"] = jobs[0]["job_id"]
                                payload["node"] = jobs[0]["node"]
                            app._wake_delivery()
                            self.send_json(payload, HTTPStatus.ACCEPTED)
                            return
                        self.send_json({"job_id": app.executor.submit(names)}, HTTPStatus.ACCEPTED)
                        return
                    if path == "/api/tasks":
                        name = _clean_site_name(body.get("name"))
                        url = str(body.get("url") or "").strip()
                        provider = str(body.get("provider") or "legacy_browser").strip()
                        checkin_mode = str(body.get("checkin_mode") or "auto").strip().lower()
                        tags = str(body.get("tags") or "").strip()
                        day = str(body.get("day") or datetime.now().strftime("%Y-%m-%d")).strip()
                        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
                            raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day}")
                        if not name:
                            raise ValueError("name required")
                        if name.startswith("雅思"):
                            raise ValueError("name reserved: 雅思")
                        if checkin_mode not in ("auto", "manual"):
                            raise ValueError("checkin_mode must be 'auto' or 'manual'")
                        if app.dispatch_mode == "remote":
                            node_hint = app.dispatch.node_for_site_with_evidence(name)
                            if panel_authority() == "single_db":
                                owner_node = node_hint or app.dispatch.default_node()
                                app.store.upsert_task(
                                    day, name, url, provider=provider,
                                    checkin_mode=checkin_mode, tags=tags,
                                    status="pending", source="system", node=owner_node,
                                )
                                getattr(app.dispatch.node_sites_provider, "invalidate", lambda: None)()
                            # Also dispatch to the executor node so its local DB/catalog converges.
                            self.send_json(
                                app._dispatch_write(
                                    "add_site",
                                    {
                                        "site": name, "url": url, "provider": provider,
                                        "checkin_mode": checkin_mode, "tags": tags, "day": day,
                                    },
                                    node_hint=node_hint,
                                ),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        app.store.upsert_task(
                            day, name, url, provider=provider,
                            checkin_mode=checkin_mode, tags=tags,
                            status="pending", source="system",
                        )
                        self.send_json({"ok": True})
                        return
                    if path == "/api/tasks/complete":
                        name = _clean_site_name(body.get("name"))
                        day = str(body.get("day") or datetime.now().strftime("%Y-%m-%d")).strip()
                        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
                            raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day}")
                        if app.dispatch_mode == "remote":
                            node = (
                                app.dispatch.node_for_site_with_evidence(name)
                                or app.dispatch.default_node()
                            )
                            if panel_authority() == "single_db":
                                res = app.store.complete_task_manually(day, name, project_obsidian=False)
                                res["node"] = node
                            else:
                                default_node = app.dispatch.default_node()
                                with app.store.connect() as db:
                                    has_local = db.execute(
                                        "SELECT 1 FROM sites WHERE name=?", (name,)
                                    ).fetchone() is not None
                                if node == default_node or has_local:
                                    res = app.store.complete_task_manually(day, name, project_obsidian=False)
                                    self._checkpoint_replica_wal()
                                    if node != default_node:
                                        app.dispatch.set_panel_override(
                                            name, day, node, str(res.get("action") or "mark_done")
                                        )
                                else:
                                    # Non-default node (e.g. win): never insert ghost rows
                                    # into the primary (mac) replica. Read current state from
                                    # panel_overrides / node replica and persist in panel_overrides.
                                    ov = app.dispatch.get_panel_overrides(day).get(name)
                                    current_status = ""
                                    if ov and ov.get("action") in ("mark_done", "revert"):
                                        current_status = "done" if ov["action"] == "mark_done" else "pending"
                                    else:
                                        rpath = node_replicas().get(node)
                                        if rpath:
                                            for row in read_only_tasks(rpath, day):
                                                if row.get("name") == name:
                                                    current_status = str(row.get("status") or "")
                                                    break
                                    already_done = current_status in ("done", "OK", "ALREADY")
                                    next_action = "revert" if already_done else "mark_done"
                                    next_status = "pending" if already_done else "done"
                                    app.dispatch.set_panel_override(name, day, node, next_action)
                                    res = {
                                        "ok": True,
                                        "site": name,
                                        "day": day,
                                        "status": next_status,
                                        "action": next_action,
                                        "obsidian_projected": False,
                                    }
                            res["propagated"] = True
                            try:
                                job_id = app.dispatch.enqueue(
                                    "manual",
                                    payload={
                                        "site": name, "day": day,
                                        "action": str(res.get("action") or "mark_done"),
                                    },
                                    node=node,
                                )
                                app.dispatch.supersede_stale_propagation_jobs(job_id)
                                app._wake_delivery()
                            except Exception:
                                res["propagated"] = False
                                logging.exception("manual completion propagation enqueue failed for %s", name)
                            self.send_json(res)
                            return
                        res = app.store.complete_task_manually(day, name, project_obsidian=False)
                        res["propagated"] = True
                        self.send_json(res)
                        return
                    if path == "/api/sync/obsidian":
                        day = str(body.get("day") or datetime.now().strftime("%Y-%m-%d")).strip()
                        if not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
                            raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day}")
                        count = 0
                        vault_path = obsidian_daily_task_path(day)
                        if vault_path.is_file():
                            text = vault_path.read_text(encoding="utf-8")
                            from stealth_checkin_runner import parse_all_daily_tasks
                            rows = parse_all_daily_tasks(text)
                            count = app.store.import_obsidian_tasks(day, rows, str(vault_path))
                        app.store.materialize_day(day)
                        self.send_json({"ok": True, "count": count, "day": day})
                        return
                    if path == "/api/sites/update":
                        name = _clean_site_name(body.get("name"))
                        if not name:
                            raise ValueError("name required")
                        updates = {}
                        if "checkin_mode" in body:
                            mode = str(body["checkin_mode"]).strip().lower()
                            if mode not in ("auto", "manual"):
                                raise ValueError("checkin_mode must be 'auto' or 'manual'")
                            updates["checkin_mode"] = mode
                        if "tags" in body:
                            updates["tags"] = str(body["tags"]).strip()
                        if "enabled" in body:
                            updates["enabled"] = 1 if body["enabled"] else 0
                        if "url" in body:
                            updates["url"] = str(body["url"]).strip()
                        if "provider" in body:
                            updates["provider"] = str(body["provider"]).strip()
                        if app.dispatch_mode == "remote":
                            if not updates:
                                raise ValueError("no valid fields to update")
                            node_hint = app.dispatch.node_for_site_with_evidence(name)
                            if panel_authority() == "single_db":
                                try:
                                    app.store.update_site_config(name, **updates)
                                    getattr(app.dispatch.node_sites_provider, "invalidate", lambda: None)()
                                except KeyError:
                                    pass
                            self.send_json(
                                app._dispatch_write(
                                    "update_site", {"site": name, **updates},
                                    node_hint=node_hint,
                                ),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        res = app.store.update_site_config(name, **updates)
                        self.send_json({"ok": True, "site": res})
                        return
                    if path == "/api/sites/balance":
                        name = _clean_site_name(body.get("name"))
                        if not name:
                            raise ValueError("name required")
                        amount_raw = body.get("amount")
                        amount = None
                        if amount_raw is not None and str(amount_raw).strip() != "":
                            try:
                                amount = float(amount_raw)
                                if not math.isfinite(amount):
                                    raise ValueError("amount must be a finite number")
                            except (ValueError, TypeError):
                                raise ValueError("amount must be a valid finite number")
                        currency = str(body.get("currency") or "USD").strip().upper()
                        raw_text = str(body.get("raw_text") or "").strip()
                        day = str(body.get("day") or "").strip()
                        if day and not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", day):
                            raise ValueError(f"invalid day format (expected YYYY-MM-DD): {day}")
                        if app.dispatch_mode == "remote":
                            node_hint = app.dispatch.node_for_site_with_evidence(name)
                            if panel_authority() == "single_db":
                                try:
                                    app.store.update_site_balance_manual(
                                        name,
                                        amount=amount,
                                        currency=currency,
                                        raw_text=raw_text,
                                        day=day,
                                        source="manual",
                                    )
                                except KeyError:
                                    pass
                            # Balance ledger lives in the authoritative DB or syncs to node.
                            self.send_json(
                                app._dispatch_write(
                                    "update_balance",
                                    {
                                        "site": name, "amount": amount_raw,
                                        "currency": currency, "raw_text": raw_text, "day": day,
                                    },
                                    node_hint=node_hint,
                                ),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        res = app.store.update_site_balance_manual(
                            name,
                            amount=amount,
                            currency=currency,
                            raw_text=raw_text,
                            day=day,
                            source="manual",
                        )
                        self.send_json({"ok": True, "name": name, "balance": res})
                        return
                    if path == "/api/sites/delete":
                        name = _clean_site_name(body.get("name"))
                        if not name:
                            raise ValueError("name required")
                        ignore_missing = bool(body.get("ignore_missing", True))
                        resolved_node = None
                        if app.dispatch_mode == "remote":
                            try:
                                resolved_node = (
                                    app.dispatch.node_for_site_with_evidence(name)
                                    or app.dispatch.default_node()
                                )
                            except Exception:
                                resolved_node = None
                        res = app.store.delete_site(name, ignore_missing=ignore_missing)
                        if app.dispatch_mode == "remote":
                            getattr(app.dispatch.node_sites_provider, "invalidate", lambda: None)()
                            if panel_authority() != "single_db":
                                self._checkpoint_replica_wal()
                        res["propagated"] = True
                        cred_refs = res.get("credential_refs") or ([res.get("credential_ref")] if res.get("credential_ref") else [])
                        for c_ref in cred_refs:
                            if c_ref:
                                try:
                                    app.credentials.delete(c_ref)
                                except Exception as exc:
                                    logging.warning("failed to delete keychain ref %s for site %s: %s", c_ref, name, exc)
                        if app.dispatch_mode == "remote":
                            try:
                                node = resolved_node or app.dispatch.default_node()
                                if panel_authority() != "single_db" and node != app.dispatch.default_node():
                                    app.dispatch.set_panel_override(name, "", node, "delete_site")
                                job_id = app.dispatch.enqueue(
                                    "delete_site",
                                    payload={"site": name, "ignore_missing": ignore_missing},
                                    node=node,
                                )
                                app.dispatch.supersede_stale_propagation_jobs(job_id)
                                app._wake_delivery()
                            except Exception:
                                res["propagated"] = False
                                logging.exception("site deletion propagation enqueue failed for %s", name)
                        res["ok"] = True
                        res.setdefault("deleted_tasks", 0)
                        self.send_json(res)
                        return
                    if path == "/api/credentials":
                        site = _clean_site_name(body.get("site"))
                        kind = str(body.get("kind") or "token").strip().lower()
                        secret = str(body.get("secret") or "")
                        label = str(body.get("label") or "").strip()
                        if not site or not secret:
                            raise ValueError("site and secret required")
                        if kind not in ALLOWED_CRED_KINDS:
                            raise ValueError(f"invalid credential kind: {kind}")
                        if app.dispatch_mode == "remote":
                            node_hint = app.dispatch.node_for_site_with_evidence(site)
                            if panel_authority() == "single_db":
                                try:
                                    ref = make_ref(site, kind)
                                    app.store.set_credential_ref(site, ref, kind, label)
                                except Exception:
                                    logging.warning("single_db credential ref update skipped for %s", site, exc_info=True)
                            # Secrets live in the executor node's keychain.
                            self.send_json(
                                app._dispatch_write(
                                    "set_credential",
                                    {"site": site, "kind": kind, "secret": secret, "label": label},
                                    node_hint=node_hint,
                                ),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        ref = make_ref(site, kind)
                        app.credentials.put(ref, secret)
                        app.store.set_credential_ref(site, ref, kind, label)
                        self.send_json({"ok": True, "ref": ref})
                        return
                    if path == "/api/credentials/delete":
                        ref = str(body.get("ref") or "").strip()
                        if not ref:
                            raise ValueError("ref required")
                        if app.dispatch_mode == "remote":
                            node_hint = None
                            try:
                                with app.store.connect() as db:
                                    row = db.execute(
                                        """SELECT s.name, COALESCE(s.node,'') AS snode
                                           FROM credentials c
                                           LEFT JOIN sites s ON s.id = c.site_id
                                           WHERE c.ref=?""",
                                        (ref,),
                                    ).fetchone()
                                if row:
                                    owner_name = str(row["name"] or "").strip()
                                    owner_node = str(row["snode"] or "").strip()
                                    node_hint = owner_node or (
                                        app.dispatch.node_for_site_with_evidence(owner_name)
                                        if owner_name else None
                                    )
                            except Exception:
                                node_hint = None
                            if panel_authority() == "single_db":
                                try:
                                    app.store.delete_credential_ref(ref)
                                except Exception:
                                    logging.warning("single_db credential ref delete skipped for %s", ref, exc_info=True)
                            self.send_json(
                                app._dispatch_write(
                                    "delete_credential",
                                    {"ref": ref},
                                    node_hint=node_hint,
                                ),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        app.credentials.delete(ref)
                        app.store.delete_credential_ref(ref)
                        self.send_json({"ok": True})
                        return
                    if path == "/api/config/update":
                        mapping = body.get("configs") if isinstance(body.get("configs"), dict) else body
                        if not isinstance(mapping, dict):
                            raise ValueError("configs must be a dict")
                        # Validate integer/numeric bounds
                        num_keys = {
                            "batch_timeout_s": (60, 7200),
                            "site_timeout_s": (10, 600),
                            "sso_timeout_s": (5, 300),
                            "cf_wait_s": (5, 300),
                            "captcha_wait_s": (5, 300),
                            "connect_retries": (0, 10),
                            "ai_auto_retry_max": (1, 10),
                        }
                        for k, (min_v, max_v) in num_keys.items():
                            if k in mapping:
                                try:
                                    val = int(mapping[k])
                                    if not (min_v <= val <= max_v):
                                        raise ValueError(f"{k} must be between {min_v} and {max_v}")
                                except (ValueError, TypeError):
                                    raise ValueError(f"{k} must be an integer between {min_v} and {max_v}")
                        existing_cfg = (
                            app.store.get_all_configs()
                            if hasattr(app.store, "get_all_configs")
                            else None
                        )
                        clean_mapping = unmask_incoming_config_secrets(mapping, existing_cfg)
                        if app.dispatch_mode == "remote":
                            if panel_authority() == "single_db" and clean_mapping:
                                app.store.set_configs(clean_mapping)
                            # Batch/runtime configs are consumed by runner processes across
                            # all executor nodes — fan out update_config so every node stays synced.
                            nodes = [
                                str(n["name"])
                                for n in (app.dispatch.nodes() if app.dispatch else [])
                                if n.get("name")
                            ]
                            if len(nodes) > 1:
                                jobs_info = [
                                    app._dispatch_write(
                                        "update_config",
                                        {"configs": clean_mapping},
                                        node_hint=target_node,
                                    )
                                    for target_node in nodes
                                ]
                                self.send_json(
                                    {**jobs_info[0], "jobs": jobs_info},
                                    HTTPStatus.ACCEPTED,
                                )
                                return
                            self.send_json(
                                app._dispatch_write("update_config", {"configs": clean_mapping}),
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        updated = app.store.set_configs(clean_mapping)
                        self.send_json({"ok": True, "configs": mask_config_secrets(updated)})
                        return
                    if path == "/api/ai/test":
                        channel_name = str(body.get("channel_name") or body.get("name") or "Primary").strip()
                        is_fallback = "fallback" in channel_name.lower() or "备用" in channel_name
                        url_key = "ai_inspector_fallback_base_url" if is_fallback else "ai_inspector_base_url"
                        key_key = "ai_inspector_fallback_api_key" if is_fallback else "ai_inspector_api_key"
                        model_key = "ai_inspector_fallback_model" if is_fallback else "ai_inspector_model"

                        stored_url = str(app.store.get_config(url_key) or "").strip().rstrip("/")
                        req_base_url = str(body.get("base_url") or body.get(url_key) or "").strip().rstrip("/")
                        base_url = (req_base_url or stored_url).strip().rstrip("/")
                        req_api_key = str(body.get("api_key") or body.get(key_key) or "").strip()
                        if req_api_key == SECRET_MASK:
                            req_api_key = ""
                        if req_base_url and stored_url and req_base_url != stored_url and not req_api_key:
                            raise ValueError(f"[{channel_name}] 更换自定义 Base URL 时必须显式提供 API Key")
                        if req_base_url and not stored_url and not req_api_key:
                            raise ValueError(f"[{channel_name}] 自定义 Base URL 测试必须提供 API Key")
                        api_key = (
                            req_api_key
                            or str(app.store.get_config(key_key) or "").strip()
                        )
                        model = str(
                            body.get("model")
                            or body.get(model_key)
                            or app.store.get_config(model_key)
                            or "gpt-4o-mini"
                        ).strip()
                        if not base_url:
                            raise ValueError(f"[{channel_name}] API Base URL 不能为空")
                        if not api_key:
                            raise ValueError(f"[{channel_name}] API Key 不能为空")
                        _validate_ai_test_url(base_url, stored_url=stored_url)

                        import urllib.error
                        from checkin_core.ai_inspector import create_ssl_context
                        test_url = f"{base_url}/chat/completions"
                        test_payload = {
                            "model": model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_tokens": 8,
                        }
                        req = urllib.request.Request(
                            test_url,
                            data=json.dumps(test_payload).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {api_key}",
                                "User-Agent": "HermesCheckinInspector/1.0",
                            },
                            method="POST",
                        )
                        ctx = create_ssl_context()
                        t0 = time.monotonic()
                        try:
                            with _open_ai_test_request(req, timeout=12.0, context=ctx) as resp:
                                resp_data = json.loads(resp.read().decode("utf-8"))
                                latency_ms = int((time.monotonic() - t0) * 1000)
                                choices = resp_data.get("choices", [])
                                reply_text = choices[0].get("message", {}).get("content", "").strip() if choices else "OK"
                                self.send_json({
                                    "ok": True,
                                    "channel_name": channel_name,
                                    "model": model,
                                    "latency_ms": latency_ms,
                                    "reply": reply_text[:80],
                                    "sample_reply": reply_text[:80],
                                })
                                return
                        except urllib.error.HTTPError as http_err:
                            body_snippet = http_err.read().decode("utf-8", errors="replace")[:200]
                            raise ValueError(f"[{channel_name}] HTTP {http_err.code}: {body_snippet}")
                        except urllib.error.URLError as url_err:
                            raise ValueError(f"[{channel_name}] 网络连接失败: {url_err.reason}")
                        except Exception as test_exc:
                            raise ValueError(f"[{channel_name}] 模型调用失败: {test_exc}")
                    if path == "/api/notify/test":
                        req_tg_token = str(body.get("tg_bot_token") or "").strip()
                        if req_tg_token == SECRET_MASK:
                            req_tg_token = ""
                        token = req_tg_token or str(app.store.get_config("tg_bot_token") or "").strip()
                        chat_id = str(body.get("tg_chat_id") or app.store.get_config("tg_chat_id") or "").strip()
                        if not token or not chat_id:
                            raise ValueError("TG Bot Token and Chat ID are required for test")
                        text = str(body.get("text") or "").strip()
                        if not text:
                            text = (
                                f"🔔 【公益站签到系统】TG 通知通道测试\n"
                                f"──────────────────\n"
                                f"• 测试时间: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
                                f"• 通道状态: 正常连通 (Connected)\n"
                                f"• 消息来源: Web 控制台调度配置面板"
                            )
                        ok = _send_telegram_raw(token, chat_id, text)
                        if not ok:
                            raise ValueError("TG 消息发送失败，请检查 Bot Token 与 Chat ID 是否有效")
                        self.send_json({"ok": True})
                        return
                    self.send_error(HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    logging.exception("api error %s", path)
                    self.send_json({"error": type(exc).__name__}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return Handler


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    store: SystemStore | None = None,
    require_auth: bool = True,
):
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("daily-checkin UI may bind only to loopback")
    app = CheckinWebApp(store=store, require_auth=require_auth)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), app.handler())
    print(f"Daily Check-in UI: http://{host}:{server.server_port}", flush=True)
    # Print the bearer token to stderr exactly once, only when this startup
    # created the token file (so the secret never lands in normal logs on
    # subsequent restarts).
    if app.token_created:
        print(f"web bearer token: {app.auth_token}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-auth", action="store_true", help="Disable auth check")
    args = parser.parse_args()
    serve(args.host, args.port, require_auth=not args.no_auth)
