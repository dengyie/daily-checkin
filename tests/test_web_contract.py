"""Backend <-> Frontend API contract tests using real SystemStore + CheckinWebApp.

Validates that live JSON responses serialized by Python match every field name,
status enumeration, evidence schema, and numeric config bound expected by the
TypeScript frontend (`frontend/src/types/checkin.ts` & `views/BatchConfigView.tsx`).
"""
import http.client
import json
import os
import threading
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from checkin_core.store import SystemStore
from checkin_core.web import CheckinWebApp


def _send_json_req(conn: http.client.HTTPConnection, auth_token: str, method: str, path: str, body=None, csrf: str | None = None):
    headers = {"Authorization": f"Bearer {auth_token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if csrf:
        headers["X-CSRF-Token"] = csrf
    conn.request(
        method,
        path,
        json.dumps(body).encode() if body is not None else None,
        headers,
    )
    resp = conn.getresponse()
    return resp.status, json.loads(resp.read())


class _MemCreds:
    def __init__(self):
        self.values = {}

    def put(self, ref, secret):
        self.values[ref] = secret

    def delete(self, ref):
        self.values.pop(ref, None)


class WebBackendFrontendContractTests(unittest.TestCase):
    def setUp(self):
        self._orig_pwd = os.environ.pop("DAILY_CHECKIN_WEB_PASSWORD", None)
        self._orig_dispatch = os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)
        self.td = TemporaryDirectory()
        self.day = datetime.now().strftime("%Y-%m-%d")
        self.store = SystemStore(Path(self.td.name) / "system.db")
        self._seed_store(self.store)
        self.creds = _MemCreds()
        self.app = CheckinWebApp(self.store, self.creds)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.app.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)

    def tearDown(self):
        if getattr(self.app, "delivery", None) is not None:
            self.app.delivery.stop()
        self.conn.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.td.cleanup()
        if self._orig_pwd is not None:
            os.environ["DAILY_CHECKIN_WEB_PASSWORD"] = self._orig_pwd
        if self._orig_dispatch is not None:
            os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = self._orig_dispatch
        else:
            os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)

    def _seed_store(self, store: SystemStore):
        store.upsert_site(
            "contract-auto",
            url="https://auto.example.com",
            provider="newapi",
        )
        store.update_site_config("contract-auto", checkin_mode="auto", tags="api")
        store.upsert_site(
            "contract-manual",
            url="https://manual.example.com",
            provider="browser",
        )
        store.update_site_config("contract-manual", checkin_mode="manual", tags="manual,turnstile")
        store.materialize_day(self.day)
        store.update_site_balance_manual(
            "contract-auto",
            amount=18.5,
            currency="USD",
            raw_text="$18.50",
            day=self.day,
            source="manual",
        )
        run_id = store.create_run(self.day, "contract_test")
        store.add_run_item(
            run_id,
            {
                "site": "contract-auto",
                "status": "OK",
                "reason": "",
                "latency_ms": 123,
                "provider": "newapi",
                "identity": {"user": "tester"},
                "pre_state": "pending",
                "action": "POST /api/user/checkin",
                "transition": "pending -> done",
                "post_state": {"balance": "$18.50"},
                "confirmation": {"matched": "OK"},
                "projection_status": "projected",
                "attribution": "api_200",
            },
        )
        store.finish_run(run_id, 0, "ok")

    def _req(self, method: str, path: str, body=None, csrf: str | None = None):
        return _send_json_req(self.conn, self.app.auth_token, method, path, body=body, csrf=csrf)

    def test_state_and_evidence_schema_matches_frontend_types(self):
        status, state = self._req("GET", "/api/state")
        self.assertEqual(status, 200)
        for key in ("schema_version", "day", "tasks", "credentials", "runs", "jobs", "history", "csrf"):
            self.assertIn(key, state)

        tasks_by_name = {t["name"]: t for t in state["tasks"]}
        self.assertIn("contract-auto", tasks_by_name)
        auto_task = tasks_by_name["contract-auto"]
        for key in ("status", "checkin_mode", "last_balance", "last_balance_text", "site_health_failures"):
            self.assertIn(key, auto_task)
        self.assertIn("site_health_reason", auto_task)

        # EvidenceV1 payload from store.add_run_item matches EvidenceDrawer fields
        item = state["runs"][0]["items"][0]
        ev = json.loads(item["evidence_json"])
        for ev_key in ("identity", "pre_state", "action", "transition", "post_state", "confirmation"):
            self.assertIn(ev_key, ev)

    def test_config_bounds_and_balance_history_contract(self):
        status, cfg_res = self._req("GET", "/api/config")
        self.assertEqual(status, 200)
        cfgs = cfg_res["configs"]
        for expected_key in (
            "schedule_cron_time",
            "batch_timeout_s",
            "site_timeout_s",
            "sso_timeout_s",
            "cf_wait_s",
            "captcha_wait_s",
            "connect_retries",
            "ai_auto_retry_enabled",
            "ai_auto_retry_max",
            "tg_notify_enabled",
        ):
            self.assertIn(expected_key, cfgs)

        _, state = self._req("GET", "/api/state")
        csrf = state["csrf"]

        # ai_auto_retry_max = 0 must reject with 400 (matching frontend min={1})
        st_bad, _ = self._req("POST", "/api/config/update", {"configs": {"ai_auto_retry_max": "0"}}, csrf=csrf)
        self.assertEqual(st_bad, 400)

        st_ok, _ = self._req("POST", "/api/config/update", {"configs": {"ai_auto_retry_max": "1"}}, csrf=csrf)
        self.assertEqual(st_ok, 200)

        st_bal, bal_res = self._req("GET", "/api/sites/balance/history?site=contract-auto")
        self.assertEqual(st_bal, 200)
        self.assertEqual(len(bal_res["history"]), 1)
        self.assertEqual(bal_res["history"][0]["raw_text"], "$18.50")


class WebRemoteSingleDbContractTests(unittest.TestCase):
    def setUp(self):
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                "DAILY_CHECKIN_WEB_PASSWORD",
                "DAILY_CHECKIN_DISPATCH_MODE",
                "DAILY_CHECKIN_PANEL_AUTHORITY",
                "DAILY_CHECKIN_DATA_DIR",
                "DAILY_CHECKIN_DISPATCH_DB",
                "DAILY_CHECKIN_DISPATCH_SWEEP_INTERVAL",
                "DAILY_CHECKIN_DISPATCH_AUTO_WAKE",
            )
        }
        self.td = TemporaryDirectory()
        self.day = datetime.now().strftime("%Y-%m-%d")
        os.environ.pop("DAILY_CHECKIN_WEB_PASSWORD", None)
        os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = "remote"
        os.environ["DAILY_CHECKIN_PANEL_AUTHORITY"] = "single_db"
        os.environ["DAILY_CHECKIN_DATA_DIR"] = self.td.name
        os.environ["DAILY_CHECKIN_DISPATCH_DB"] = str(Path(self.td.name) / "dispatch.db")
        # Park the background delivery worker (same contract as
        # DispatchRemoteWebTests): an auto-wake sweeper pushes jobs to the fake
        # node base_urls from a daemon thread and can outlive tearDown's
        # stop() join(2.0) still holding an open dispatch.db handle, which
        # makes td.cleanup() fail with WinError 32 on Windows. Sweeper behavior
        # is exercised directly in tests/test_dispatch.py.
        os.environ["DAILY_CHECKIN_DISPATCH_SWEEP_INTERVAL"] = "3600"
        os.environ["DAILY_CHECKIN_DISPATCH_AUTO_WAKE"] = "0"

        self.store = SystemStore(Path(self.td.name) / "system.db")
        self.store.upsert_site("mac_site", url="https://mac.example.com", provider="newapi", node="mac")
        self.store.upsert_site("win_site", url="https://win.example.com", provider="browser", node="win")
        self.store.materialize_day(self.day)
        self.store.set_credential_ref("win_site", "win-cred-ref", "token", "win-key")

        self.creds = _MemCreds()
        self.app = CheckinWebApp(self.store, self.creds)
        self.app.dispatch.add_node("mac", "http://127.0.0.1:18766")
        self.app.dispatch.add_node("win", "http://127.0.0.1:18767")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.app.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)

    def tearDown(self):
        if getattr(self.app, "delivery", None) is not None:
            self.app.delivery.stop()
        self.conn.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.td.cleanup()
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _req(self, method: str, path: str, body=None, csrf: str | None = None):
        return _send_json_req(self.conn, self.app.auth_token, method, path, body=body, csrf=csrf)

    def test_remote_single_db_state_and_owner_routed_mutations(self):
        st, state = self._req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertEqual(state["dispatch"]["mode"], "remote")
        self.assertEqual(state["dispatch"]["authority"], "single_db")
        csrf = state["csrf"]

        st_upd, upd_res = self._req(
            "POST",
            "/api/sites/update",
            {"name": "win_site", "tags": "win_only"},
            csrf=csrf,
        )
        self.assertEqual(st_upd, 202)
        self.assertEqual(upd_res["node"], "win")
        with self.store.connect() as db:
            win_row = db.execute("SELECT tags FROM sites WHERE name='win_site'").fetchone()
        self.assertEqual(win_row["tags"], "win_only")

        st_cdel, cdel_res = self._req(
            "POST",
            "/api/credentials/delete",
            {"ref": "win-cred-ref"},
            csrf=csrf,
        )
        self.assertEqual(st_cdel, 202)
        self.assertEqual(cdel_res["node"], "win")
        self.assertFalse(any(c["ref"] == "win-cred-ref" for c in self.store.credential_refs()))

        st_sdel, sdel_res = self._req(
            "POST",
            "/api/sites/delete",
            {"name": "win_site"},
            csrf=csrf,
        )
        self.assertEqual(st_sdel, 200)
        self.assertTrue(sdel_res["ok"])
        with self.store.connect() as db:
            gone = db.execute("SELECT 1 FROM sites WHERE name='win_site'").fetchone()
        self.assertIsNone(gone)
        self.assertIn("win_site", self.store.get_deleted_site_names())
        delete_jobs = [j for j in self.app.dispatch.jobs() if j["kind"] == "delete_site"]
        self.assertEqual(len(delete_jobs), 1)
        self.assertEqual(delete_jobs[0]["node"], "win")

    def test_delivery_worker_parked_so_temp_dir_cleanup_is_deterministic(self):
        """Regression for windows-smoke WinError 32 on dispatch.db (run 51358543941).

        With default DAILY_CHECKIN_DISPATCH_AUTO_WAKE the app's DeliveryWorker
        is wired as on_enqueue and sweeps dispatch.db (per-call sqlite handles
        plus HTTP pushes to fake node base_urls) in a background thread every
        time a job is queued. tearDown's delivery.stop() only joins for 2s, so
        a mid-sweep worker survives tearDown still holding an open dispatch.db
        handle and TemporaryDirectory.cleanup() then fails on Windows (open
        file). Like DispatchRemoteWebTests, this class must park the worker so
        stop() is deterministic before td.cleanup(); sweeper behavior itself is
        exercised directly in tests/test_dispatch.py.
        """
        self.assertIsNotNone(self.app.delivery)
        self.assertFalse(
            self.app.delivery.auto_wake,
            "AUTO_WAKE must be parked (0) so enqueues never wake the background sweeper",
        )
        self.assertIsNone(
            self.app.dispatch.on_enqueue,
            "parked worker must not be wired as on_enqueue",
        )
        self.assertGreaterEqual(self.app.delivery.interval_s, 3600)
        worker = self.app.delivery
        worker.stop()
        worker._thread.join(5)
        self.assertFalse(
            worker._thread.is_alive(),
            "stop() must fully join the parked worker before td.cleanup()",
        )

    def test_remote_update_config_fans_out_to_all_registered_nodes(self):
        _, state = self._req("GET", "/api/state")
        csrf = state["csrf"]
        status, res = self._req(
            "POST",
            "/api/config/update",
            {"configs": {"site_timeout_s": "95"}},
            csrf=csrf,
        )
        self.assertEqual(status, 202)
        self.assertTrue(res["queued"])
        self.assertEqual(self.store.get_config("site_timeout_s"), "95")
        cfg_jobs = [j for j in self.app.dispatch.jobs() if j["kind"] == "update_config"]
        self.assertEqual({j["node"] for j in cfg_jobs}, {"mac", "win"})


if __name__ == "__main__":
    unittest.main()
