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
        headers = {"Authorization": f"Bearer {self.app.auth_token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-CSRF-Token"] = csrf
        self.conn.request(
            method,
            path,
            json.dumps(body).encode() if body is not None else None,
            headers,
        )
        resp = self.conn.getresponse()
        return resp.status, json.loads(resp.read())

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


if __name__ == "__main__":
    unittest.main()
