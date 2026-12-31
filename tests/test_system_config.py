"""Tests for system_config schema, dynamic configuration, and web API / notify."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from checkin_core.keychain import credential_store_from_env
from checkin_core.notify import notify_daily_summary, build_daily_summary_text
from checkin_core.store import SystemStore, DEFAULT_SYSTEM_CONFIGS
from checkin_core.web import CheckinWebApp
from http.server import ThreadingHTTPServer


class TestSystemConfigStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = SystemStore(self.tmp.name)

    def tearDown(self):
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_default_configs_loaded(self):
        configs = self.store.get_all_configs()
        self.assertEqual(configs["schedule_cron_time"], "08:10")
        self.assertEqual(configs["batch_timeout_s"], "7200")
        self.assertEqual(configs["site_timeout_s"], "60")
        self.assertEqual(configs["tg_notify_policy"], "all")

    def test_set_and_get_config(self):
        self.store.set_config("site_timeout_s", "90")
        self.assertEqual(self.store.get_config("site_timeout_s"), "90")

        all_cfgs = self.store.get_all_configs()
        self.assertEqual(all_cfgs["site_timeout_s"], "90")

    def test_set_configs_batch(self):
        res = self.store.set_configs({
            "batch_timeout_s": "3600",
            "tg_notify_enabled": "false",
            "tg_chat_id": "12345678",
        })
        self.assertEqual(res["batch_timeout_s"], "3600")
        self.assertEqual(res["tg_notify_enabled"], "false")
        self.assertEqual(res["tg_chat_id"], "12345678")

    def test_get_explicit_configs_and_aligned_runner_defaults(self):
        self.assertEqual(self.store.get_explicit_configs(), {})
        configs = self.store.get_all_configs()
        self.assertEqual(configs["sso_timeout_s"], "45")
        self.assertEqual(configs["cf_wait_s"], "80")
        self.assertEqual(configs["captcha_wait_s"], "40")
        self.assertEqual(configs["connect_retries"], "3")
        self.store.set_config("cf_wait_s", "95")
        self.assertEqual(self.store.get_explicit_configs(), {"cf_wait_s": "95"})


class TestNotifyWithDynamicConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = SystemStore(self.tmp.name)

    def tearDown(self):
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def _res(self, status, site="站A", reason=""):
        return mock.Mock(status=status, site=site, reason=reason)

    def test_notify_disabled_by_config(self):
        self.store.set_configs({
            "tg_notify_enabled": "false",
            "tg_bot_token": "token123",
            "tg_chat_id": "chat123",
        })
        with mock.patch("checkin_core.notify._send_telegram_raw") as raw:
            sent = notify_daily_summary(
                [self._res("OK")], "2026-09-02", run_scope="full", store=self.store
            )
            self.assertFalse(sent)
            raw.assert_not_called()

    def test_notify_fail_only_policy_skips_when_all_success(self):
        self.store.set_configs({
            "tg_notify_enabled": "true",
            "tg_bot_token": "token123",
            "tg_chat_id": "chat123",
            "tg_notify_policy": "fail_only",
        })
        with mock.patch("checkin_core.notify._send_telegram_raw") as raw:
            # All OK -> should skip
            sent = notify_daily_summary(
                [self._res("OK"), self._res("ALREADY")], "2026-09-02", run_scope="full", store=self.store
            )
            self.assertFalse(sent)
            raw.assert_not_called()

            # Has FAIL -> should send
            raw.return_value = True
            sent2 = notify_daily_summary(
                [self._res("OK"), self._res("FAIL", reason="timeout")],
                "2026-09-02", run_scope="full", store=self.store
            )
            self.assertTrue(sent2)
            raw.assert_called_once()

    def test_notify_skips_when_notify_on_success_false(self):
        self.store.set_configs({
            "tg_notify_enabled": "true",
            "tg_bot_token": "token123",
            "tg_chat_id": "chat123",
            "tg_notify_policy": "all",
        })
        with mock.patch.dict(os.environ, {"NOTIFY_ON_SUCCESS": "false"}), \
                mock.patch("checkin_core.notify._send_telegram_raw") as raw:
            sent = notify_daily_summary(
                [self._res("OK"), self._res("ALREADY")], "2026-09-02", run_scope="full", store=self.store
            )
            self.assertFalse(sent)
            raw.assert_not_called()

    def test_notify_delegates_failures_to_agent_and_suppresses_tg(self):
        self.store.set_configs({
            "tg_notify_enabled": "true",
            "tg_bot_token": "token123",
            "tg_chat_id": "chat123",
        })
        with mock.patch("checkin_core.notify.delegate_failures_to_agent", return_value=True) as mock_agent, \
                mock.patch("checkin_core.notify._send_telegram_raw") as raw:
            sent = notify_daily_summary(
                [self._res("OK"), self._res("FAIL", reason="timeout", site="yunzhi")],
                "2026-09-02", run_scope="full", store=self.store
            )
            self.assertTrue(sent)
            mock_agent.assert_called_once()
            raw.assert_not_called()

    def test_delegate_failures_to_agent_payload(self):
        from checkin_core.notify import delegate_failures_to_agent
        import json
        with mock.patch.dict(os.environ, {
            "AUTONEXUS_AGENT_ENABLED": "true",
            "AUTONEXUS_ALERT_TOKEN": "test-alert-token",
            "AUTONEXUS_ALERT_URL": "https://monitor.mangoqwq.com/api/v1/alerts/ingest",
        }), mock.patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = mock.MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps({"success": True}).encode()
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            results = [
                self._res("OK", site="siteA"),
                self._res("FAIL", site="yunzhi", reason="WAF 503"),
            ]
            ok = delegate_failures_to_agent(results, "2026-09-02")
            self.assertTrue(ok)
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args[0][0]
            self.assertEqual(req.headers["Authorization"], "Bearer test-alert-token")
            self.assertEqual(req.headers["X-alert-source"], "daily-checkin")
            self.assertEqual(req.headers["User-agent"], "daily-checkin-notifier/1.0")
            payload = json.loads(req.data.decode("utf-8"))
            self.assertEqual(payload["source"], "daily-checkin")
            self.assertEqual(payload["rule"], "checkin_site_failed")
            self.assertIn("yunzhi", payload["target"])
            self.assertEqual(payload["details"]["failed_count"], 1)


class TestConfigWebApi(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "system.db")
        self.cred_dir = os.path.join(self.tmp_dir.name, "cred")
        self.env_patch = mock.patch.dict(os.environ, {
            "DAILY_CHECKIN_DB": self.db_path,
            "DAILY_CHECKIN_CREDENTIAL_BACKEND": "file",
            "DAILY_CHECKIN_CREDENTIALS_DIR": self.cred_dir,
            "DAILY_CHECKIN_WEB_PASSWORD": "testpassword",
            "DAILY_CHECKIN_WEB_ORIGINS": "http://127.0.0.1:8766",
        })
        self.env_patch.start()
        self.app = CheckinWebApp(
            store=SystemStore(self.db_path),
            credentials=credential_store_from_env(),
            require_auth=False,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.app.handler())
        self.server.csrf = self.app.csrf
        self.port = self.server.server_address[1]
        import threading
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.env_patch.stop()
        self.tmp_dir.cleanup()

    def _get(self, path: str):
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post(self, path: str, payload: dict):
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": self.server.csrf},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_get_and_update_config_api(self):
        status, data = self._get("/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("batch_timeout_s", data["configs"])

        # Update configs
        status, update_res = self._post("/api/config/update", {
            "configs": {
                "schedule_cron_time": "09:30",
                "site_timeout_s": "75",
                "tg_notify_enabled": "true",
            }
        })
        self.assertEqual(status, 200)
        self.assertTrue(update_res["ok"])
        self.assertEqual(update_res["configs"]["schedule_cron_time"], "09:30")
        self.assertEqual(update_res["configs"]["site_timeout_s"], "75")

    def test_notify_test_api(self):
        with mock.patch("checkin_core.web._send_telegram_raw", return_value=True) as raw:
            status, res = self._post("/api/notify/test", {
                "tg_bot_token": "fake_token",
                "tg_chat_id": "fake_chat_id",
            })
            self.assertEqual(status, 200)
            self.assertTrue(res["ok"])
            raw.assert_called_once()

    def test_config_api_masks_secrets_and_preserves_masked_updates(self):
        import urllib.error
        self.app.store.set_configs({
            "tg_bot_token": "bot123:secret",
            "tg_chat_id": "998877",
            "ai_inspector_base_url": "https://api.example.com/v1",
            "ai_inspector_api_key": "sk-primary-real",
            "ai_inspector_fallback_api_key": "sk-fb-real",
            "ai_inspector_channels": json.dumps([
                {"name": "Primary", "base_url": "https://api.example.com/v1", "api_key": "sk-ch-1", "model": "m1"}
            ]),
        })

        status, data = self._get("/api/config")
        self.assertEqual(status, 200)
        cfgs = data["configs"]
        self.assertNotIn("bot123:secret", json.dumps(data))
        self.assertNotIn("sk-primary-real", json.dumps(data))
        self.assertNotIn("sk-fb-real", json.dumps(data))
        self.assertNotIn("sk-ch-1", json.dumps(data))
        self.assertEqual(cfgs["tg_bot_token"], "********")
        self.assertEqual(cfgs["ai_inspector_api_key"], "********")

        # Updating a non-secret field while submitting masked sentinels keeps secrets intact
        status, upd = self._post("/api/config/update", {
            "configs": {
                "site_timeout_s": "85",
                "tg_bot_token": "********",
                "ai_inspector_api_key": "********",
                "ai_inspector_fallback_api_key": "********",
                "ai_inspector_channels": json.dumps([
                    {"name": "Primary", "base_url": "https://api.example.com/v1", "api_key": "********", "model": "m1"}
                ]),
            }
        })
        self.assertEqual(status, 200)
        self.assertEqual(upd["configs"]["site_timeout_s"], "85")
        self.assertEqual(upd["configs"]["tg_bot_token"], "********")
        raw_db = self.app.store.get_all_configs()
        self.assertEqual(raw_db["tg_bot_token"], "bot123:secret")
        self.assertEqual(raw_db["ai_inspector_api_key"], "sk-primary-real")
        self.assertEqual(raw_db["ai_inspector_fallback_api_key"], "sk-fb-real")
        self.assertEqual(json.loads(raw_db["ai_inspector_channels"])[0]["api_key"], "sk-ch-1")

        # /api/notify/test with masked token resolves stored tg_bot_token
        with mock.patch("checkin_core.web._send_telegram_raw", return_value=True) as raw:
            status, res = self._post("/api/notify/test", {
                "tg_bot_token": "********",
                "tg_chat_id": "998877",
            })
            self.assertEqual(status, 200)
            self.assertTrue(res["ok"])
            self.assertEqual(raw.call_args[0][0], "bot123:secret")

        # /api/ai/test rejects changing base_url when only masked key sentinel is provided
        with self.assertRaises(urllib.error.HTTPError) as exc:
            self._post("/api/ai/test", {
                "base_url": "https://attacker.example/v1",
                "api_key": "********",
                "model": "gpt-4o-mini",
            })
        self.assertEqual(exc.exception.code, 400)
