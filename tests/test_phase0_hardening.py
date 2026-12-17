"""Phase 0 behavioral regression tests across security, dispatch, notify, CDP, and runner."""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import cdp_launch
from checkin_core import ai_sanitizer, notify
from checkin_core.ai_inspector import AIInspector
from checkin_core.dispatch import (
    DeliveryWorker,
    DispatchStore,
    _NoRedirectHandler,
    _redact_payload,
)
from checkin_core.dispatch_agent import DispatchAgent, _SyncTimeout
from checkin_core.frontend import serve as serve_frontend
from checkin_core.models import BalanceEvidence
from checkin_core.remediation_engine import RemediationEngine
from checkin_core.store import SystemStore
from checkin_core.web import _AuthRateLimiter, _validate_ai_test_url


class DispatchHardeningTests(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectory()
        self.store = DispatchStore(Path(self.td.name) / "dispatch.db")

    def tearDown(self):
        self.td.cleanup()

    def test_jobs_redacts_secrets_and_finish_scrubs_payload(self):
        self.store.add_node("mac", "http://127.0.0.1:19777")
        job_id = self.store.enqueue(
            "set_credential",
            payload={
                "site": "demo",
                "secret": "super-secret-value",
                "tg_bot_token": "123456:ABC-DEF",
                "ai_inspector_api_key": "sk-test-key",
                "keep_field": "visible",
            },
            node="mac",
        )
        listed = self.store.jobs(10)
        self.assertEqual(len(listed), 1)
        payload = listed[0]["payload"]
        self.assertEqual(payload["secret"], "[REDACTED]")
        self.assertEqual(payload["tg_bot_token"], "[REDACTED]")
        self.assertEqual(payload["ai_inspector_api_key"], "[REDACTED]")
        self.assertEqual(payload["keep_field"], "visible")

        self.store.mark_delivered(job_id)
        self.store.finish(job_id, "mac", "done", 0, "ok")
        raw_job = self.store.get_job(job_id)
        self.assertIsNotNone(raw_job)
        self.assertEqual(raw_job["payload"]["secret"], "[REDACTED]")

    def test_redact_payload_helper(self):
        out = _redact_payload("update_config", {
            "password": "pw",
            "configs": {"ai_inspector_channels": [{"api_key": "sk-1"}]},
            "normal": 42,
        })
        self.assertEqual(out["password"], "[REDACTED]")
        self.assertEqual(out["configs"]["ai_inspector_channels"], "[REDACTED]")
        self.assertEqual(out["normal"], 42)

    def test_add_node_and_deliver_http_reject_non_http_schemes(self):
        with self.assertRaises(ValueError):
            self.store.add_node("bad", "file:///etc/passwd")
        with self.assertRaises(ValueError):
            self.store.add_node("bad2", "ftp://10.0.0.1:21")

        worker = DeliveryWorker(self.store, start_worker=False)
        ok, reason = worker._deliver_http(
            {"id": 1, "kind": "site", "sites": ["x"], "payload": {}, "node": "mac"},
            {"base_url": "file:///tmp/x", "token": "t"},
            timeout_s=1.0,
        )
        self.assertFalse(ok)
        self.assertIn("invalid node base_url", reason)

    def test_no_redirect_handler_blocks_30x(self):
        handler = _NoRedirectHandler()
        import urllib.request

        req = urllib.request.Request("http://127.0.0.1:9/dispatch")
        self.assertIsNone(
            handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "http://evil.example/steal")
        )

    def test_panel_overrides_roundtrip_and_node_evidence_precedence(self):
        self.store.add_node("mac", "http://127.0.0.1:19777")
        self.store.add_node("win", "http://127.0.0.1:19778")
        self.store.node_sites_provider = lambda: {"mac": {"yunzhi_win"}, "win": set()}
        self.assertEqual(self.store.node_for_site_with_evidence("yunzhi_win"), "mac")

        self.store.set_site_node("yunzhi_win", "win")
        self.assertEqual(self.store.node_for_site_with_evidence("yunzhi_win"), "win")

        self.store.set_panel_override("hiyo", "2026-12-07", "win", "mark_done")
        ovs = self.store.get_panel_overrides("2026-12-07")
        self.assertEqual(ovs["hiyo"]["action"], "mark_done")
        self.assertEqual(ovs["hiyo"]["node"], "win")

    def test_superseded_cross_kind_delete_beats_older_manual(self):
        self.store.add_node("mac", "http://127.0.0.1:19777")
        manual_id = self.store.enqueue("manual", payload={"site": "foo", "day": "2026-12-07", "action": "mark_done"}, node="mac")
        delete_id = self.store.enqueue("delete_site", payload={"site": "foo"}, node="mac")
        self.assertNotEqual(manual_id, delete_id)
        manual_job = self.store.get_job(manual_id)
        self.assertTrue(self.store.superseded_before_delivery(manual_job))
        finished = self.store.get_job(manual_id)
        self.assertEqual(finished["status"], "failed")
        self.assertIn("superseded", str(finished["message"]).lower())


class FrontendAndSanitizerHardeningTests(unittest.TestCase):
    def test_frontend_rejects_non_loopback_bind(self):
        with TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                serve_frontend(host="0.0.0.0", port=0, directory=Path(td))

    def test_sanitizer_redacts_secrets_and_url_queries_without_double_match(self):
        raw = (
            "Authorization: Bearer abc+/= token=xyz sk-1234567890abcdef "
            "ghp_abcdefghijklmnopqrstuvwxyz "
            "https://example.com/auth?token=secret&code=1234 "
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val "
            "mobile 13812345678 bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        )
        cleaned = ai_sanitizer.EvidenceSanitizer.sanitize_text(raw)
        self.assertNotIn("sk-1234567890abcdef", cleaned)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz", cleaned)
        self.assertNotIn("secret", cleaned)
        self.assertNotIn("13812345678", cleaned)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", cleaned)
        self.assertIn("[JWT_REDACTED]", cleaned)
        self.assertNotIn("[REDACTED]_REDACTED", cleaned)

        url_cleaned = ai_sanitizer.EvidenceSanitizer.sanitize_url("https://user:pass@site.example/path?key=abc#frag")
        self.assertEqual(url_cleaned, "https://site.example/path")

    def test_ai_inspector_allowlist_and_empty_dict_triggers_fallback(self):
        with TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "sys.db")
            inspector = AIInspector(
                store=store,
                channels=[
                    {"name": "primary", "base_url": "https://p.example/v1", "api_key": "k1", "model": "m1"},
                    {"name": "backup", "base_url": "https://b.example/v1", "api_key": "k2", "model": "m2"},
                ],
            )
            parsed = inspector._parse_and_validate(
                {
                    "summary": "bad",
                    "inspections": [
                        {"site": "valid_site", "category": "transient_flake", "confidence": 0.95, "can_auto_retry": True},
                        {"site": "rogue_site", "category": "transient_flake", "confidence": 0.95, "can_auto_retry": True},
                        {"site": "bad,comma", "category": "transient_flake", "confidence": 0.95, "can_auto_retry": True},
                    ],
                },
                allowed_sites={"valid_site"},
            )
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.auto_retry_targets, ["valid_site"])

            calls = []

            def fake_call(payload, channel):
                calls.append(channel.model)
                if channel.model == "m1":
                    return {}, 1, 1
                return {
                    "summary": "from backup",
                    "inspections": [{
                        "site": "s1",
                        "category": "transient_flake",
                        "confidence": 0.95,
                        "root_cause": "timeout",
                        "suggested_action": "retry",
                        "can_auto_retry": True,
                    }],
                }, 10, 10

            with mock.patch.object(AIInspector, "_invoke_llm_api", side_effect=fake_call):
                report = asyncio.run(
                    inspector.inspect_failures("2026-12-07", [{"site": "s1", "reason": "timeout"}])
                )
            self.assertEqual(calls, ["m1", "m2"])
            self.assertIsNotNone(report)
            self.assertEqual(report.summary, "from backup")
            self.assertEqual(report.auto_retry_targets, ["s1"])

    def test_remediation_skips_count_when_popen_fails_and_caps_max_targets(self):
        with TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "sys.db")
            with mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed")):
                scheduled = RemediationEngine.schedule_retries(["s1", "s2", "s3"], "2026-12-07", store, max_targets=1)
            self.assertEqual(scheduled, [])
            self.assertEqual(store.get_today_retry_count("s1", "2026-12-07"), 0)

            with mock.patch.object(subprocess, "Popen") as popen:
                scheduled = RemediationEngine.schedule_retries(
                    ["s1,injected", "s1", "s2"], "2026-12-07", store, max_targets=1
                )
            self.assertEqual(scheduled, ["s1"])
            popen.assert_called_once()
            self.assertEqual(store.get_today_retry_count("s1", "2026-12-07"), 1)


class WebAgentNotifyStoreHardeningTests(unittest.TestCase):
    def test_rate_limiter_and_ssrf_guard(self):
        limiter = _AuthRateLimiter(window_s=60.0)
        for _ in range(15):
            limiter.record_failure("1.2.3.4")
        self.assertTrue(limiter.is_limited("1.2.3.4"))
        limiter.reset("1.2.3.4")
        self.assertFalse(limiter.is_limited("1.2.3.4"))

        for bad in ("file:///etc/passwd", "http://169.254.169.254/latest", "http://127.0.0.1:9222"):
            with self.assertRaises(ValueError):
                _validate_ai_test_url(bad)

        # Private / CG-NAT IPs must be rejected unless explicitly allowed or matching stored_url
        for priv in ("http://10.144.144.1:8077/v1", "http://192.168.1.20/v1", "http://100.64.0.1:8000/v1", "http://198.18.0.97/v1"):
            with self.assertRaises(ValueError):
                _validate_ai_test_url(priv)
        _validate_ai_test_url("http://10.144.144.5:8000/v1", stored_url="http://10.144.144.5:8000/v1")
        # TUN fake-IP resolved from a real hostname (Clash/Mihomo 198.18.0.0/15) must stay allowed
        with mock.patch("checkin_core.web_support.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("198.18.0.97", 443))]):
            _validate_ai_test_url("https://api.openai.com/v1")

        # Rate limiter must bound tracked IPs so spoofed flood headers cannot leak RAM
        flood_limiter = _AuthRateLimiter(window_s=60.0)
        for idx in range(2600):
            flood_limiter.record_failure(f"198.51.100.{idx}")
        self.assertLessEqual(len(flood_limiter._failures), 2048)

    def test_web_ai_test_refuses_redirects_executor_survives_error_and_client_ip_trust(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        import urllib.request
        from checkin_core.keychain import credential_store_from_env
        from checkin_core.web import CheckinWebApp
        from checkin_core.web_support.executor import JobExecutor

        # 1. JobExecutor worker survives transient exceptions in _run and continues processing
        with TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "exec.db")
            ex = JobExecutor(store, start_worker=False)
            seen: list[int] = []
            done_ev = threading.Event()

            def flaky_run(job_id: int, names: list[str]) -> None:
                seen.append(job_id)
                if job_id == 1:
                    raise sqlite3.OperationalError("simulated transient failure")
                done_ev.set()

            import sqlite3
            ex._run = flaky_run  # type: ignore[method-assign]
            ex._queue.put((1, []))
            ex._queue.put((2, ["a"]))
            t = threading.Thread(target=ex._work, daemon=True)
            t.start()
            self.assertTrue(done_ev.wait(timeout=2.0), f"worker thread died before second job; seen={seen}")
            ex._queue.join()
            self.assertEqual(seen, [1, 2])
            self.assertTrue(t.is_alive())

        # 2. _client_ip trusts forwarded headers from loopback peer only (or DAILY_CHECKIN_TRUST_PROXY=1)
        class _FakeHandler:
            def __init__(self, peer: str, headers: dict[str, str]):
                self.client_address = (peer, 12345)
                self.headers = headers

        with TemporaryDirectory() as td:
            app = CheckinWebApp(store=SystemStore(Path(td) / "web.db"), require_auth=False)
            handler_cls = app.handler()
            # Direct non-loopback peer cannot spoof CF-Connecting-IP
            fake_remote = SimpleNamespace(
                client_address=("10.144.144.8", 4444),
                headers={"CF-Connecting-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"},
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DAILY_CHECKIN_TRUST_PROXY", None)
                self.assertEqual(handler_cls._client_ip(fake_remote), "10.144.144.8")
            fake_loopback = SimpleNamespace(
                client_address=("127.0.0.1", 4444),
                headers={"CF-Connecting-IP": "203.0.113.9"},
            )
            self.assertEqual(handler_cls._client_ip(fake_loopback), "203.0.113.9")

        # 3. /api/ai/test blocks HTTP 302 redirects (e.g. to cloud metadata IP)
        redirect_hits = []

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                redirect_hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        rsrv = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        rthr = threading.Thread(target=rsrv.serve_forever, daemon=True)
        rthr.start()
        try:
            with TemporaryDirectory() as td, mock.patch.dict(os.environ, {"DAILY_CHECKIN_ALLOW_LOCAL_AI_TEST": "1"}):
                app = CheckinWebApp(store=SystemStore(Path(td) / "ssrf.db"), require_auth=False)
                wsrv = ThreadingHTTPServer(("127.0.0.1", 0), app.handler())
                wthr = threading.Thread(target=wsrv.serve_forever, daemon=True)
                wthr.start()
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{wsrv.server_port}/api/ai/test",
                        data=json.dumps({
                            "base_url": f"http://127.0.0.1:{rsrv.server_port}/v1",
                            "api_key": "sk-test",
                            "model": "gpt-4o-mini",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-CSRF-Token": app.csrf},
                        method="POST",
                    )
                    import urllib.error
                    with self.assertRaises(urllib.error.HTTPError) as exc:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(exc.exception.code, 400)
                    err_body = json.loads(exc.exception.read().decode("utf-8"))
                    self.assertIn("302", err_body["error"])
                    self.assertEqual(len(redirect_hits), 1)
                finally:
                    wsrv.shutdown()
                    wsrv.server_close()
                    wthr.join(2)
        finally:
            rsrv.shutdown()
            rsrv.server_close()
            rthr.join(2)

    def test_dispatch_agent_sync_checks_exit_code_and_timeout(self):
        with mock.patch.dict(os.environ, {"DAILY_CHECKIN_DISPATCH_TOKEN": "tok"}):
            agent = DispatchAgent()

        class FailProc:
            returncode = 1
            pid = 99999

            def communicate(self, timeout=None):
                return ("", "scp error")

            def poll(self):
                return 1

        with mock.patch("checkin_core.dispatch_agent.subprocess.Popen", return_value=FailProc()):
            with self.assertRaises(RuntimeError):
                agent._run_sync_command(["echo", "hi"], timeout_s=5)

        class HungProc:
            returncode = None
            pid = 99998

            def __init__(self):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("sync", timeout or 1)
                return ("", "")

            def poll(self):
                return None

        with mock.patch("checkin_core.dispatch_agent.subprocess.Popen", return_value=HungProc()), \
             mock.patch("checkin_core.dispatch_agent.time.monotonic", side_effect=[0, 10]), \
             mock.patch.object(agent, "_terminate_process_tree"):
            with self.assertRaises(_SyncTimeout):
                agent._run_sync_command(["echo", "hung"], timeout_s=5)

    def test_notify_delegation_runs_without_tg_and_hashes_sites_and_redacts_token(self):
        fails_a = [SimpleNamespace(site="s1", status="FAIL", reason="timeout", message="err")]
        fails_b = [SimpleNamespace(site="s2", status="FAIL", reason="timeout", message="err")]
        seen_keys = []

        def fake_urlopen(req, timeout=15, context=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_keys.append(body["dedup_key"])
            ctx = mock.MagicMock()
            ctx.__enter__ = mock.Mock(return_value=ctx)
            ctx.__exit__ = mock.Mock(return_value=False)
            ctx.status = 200
            ctx.read = mock.Mock(return_value=b'{"success": true}')
            return ctx

        env = {
            "AUTONEXUS_ALERT_TOKEN": "tok",
            "AUTONEXUS_ALERT_URL": "http://10.144.144.1:9230/api/v1/alerts/ingest",
            "AUTONEXUS_AGENT_ENABLED": "true",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(notify.urllib.request, "urlopen", side_effect=fake_urlopen):
            os.environ.pop("DAILY_CHECKIN_TG_BOT_TOKEN", None)
            os.environ.pop("DAILY_CHECKIN_TG_CHAT_ID", None)
            self.assertTrue(notify.notify_daily_summary(fails_a, "2026-12-07", run_scope="full"))
            self.assertTrue(notify.notify_daily_summary(fails_b, "2026-12-07", run_scope="full"))

        self.assertEqual(len(seen_keys), 2)
        self.assertNotEqual(seen_keys[0], seen_keys[1])

        # Strictly reject {} / ambiguous 200 payload
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(notify.urllib.request, "urlopen") as urlopen:
            ctx = mock.MagicMock()
            ctx.__enter__ = mock.Mock(return_value=ctx)
            ctx.__exit__ = mock.Mock(return_value=False)
            ctx.status = 200
            ctx.read = mock.Mock(return_value=b"{}")
            urlopen.return_value = ctx
            self.assertFalse(notify.delegate_failures_to_agent(fails_a, "2026-12-07"))

        # Redact bot token from error output
        buf = io.StringIO()
        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=RuntimeError("https://api.telegram.org/bot999:SECRET/sendMessage failed")), \
             mock.patch("sys.stdout", buf):
            ok = notify._send_telegram_raw("999:SECRET", "123", "hi")
        self.assertFalse(ok)
        self.assertNotIn("999:SECRET", buf.getvalue())
        self.assertIn("bot[REDACTED]", buf.getvalue())

    def test_cdp_launch_fail_closed_and_store_nan_guard(self):
        # 2026-12-09: probe switched from check_output to subprocess.run — a
        # non-zero rc with empty stdout (Windows PowerShell 5.1 Get-Process
        # "no matches" exits 1 even with -ErrorAction SilentlyContinue) is a
        # vacant state, NOT a probe error; only a dead subprocess is.
        with mock.patch.object(cdp_launch.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 10)):
            procs = cdp_launch.chrome_processes()
        self.assertEqual(procs, ["<probe-error>"])

        with TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "sys.db")
            store.upsert_task("2026-12-07", "nan-site", "https://example.com")
            store.record_site_balance(
                "nan-site", "2026-12-07",
                BalanceEvidence(amount=float("nan"), raw_text="NaN", reward_text="+1"),
            )
            with store.connect() as db:
                row = db.execute("SELECT last_balance FROM sites WHERE name='nan-site'").fetchone()
            self.assertIsNone(row["last_balance"])

    def test_runner_strong_success_patterns_reject_negation(self):
        from tests._support import ensure_runner_loaded
        m = ensure_runner_loaded()
        self.assertTrue(m.has_success_text("今日已签到"))
        self.assertFalse(m.has_success_text("尚未今日已签到，请点击签到"))
        self.assertFalse(m.has_success_text("未签到成功，请重试"))
        self.assertFalse(m.has_success_text("签到成功后才能抽奖"))


if __name__ == "__main__":
    unittest.main()
