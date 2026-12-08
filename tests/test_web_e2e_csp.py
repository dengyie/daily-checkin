"""Headless browser E2E + strict CSP + CORS smoke test against real web/ + CheckinWebApp."""
import os
import threading
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from checkin_core.frontend import FrontendHandler
from checkin_core.store import SystemStore
from checkin_core.web import CheckinWebApp

pytestmark = [pytest.mark.e2e]

REPO = Path(__file__).resolve().parents[1]


def _launch_browser(playwright):
    for channel in (None, "msedge", "chrome"):
        try:
            if channel is None:
                return playwright.chromium.launch(headless=True)
            return playwright.chromium.launch(headless=True, channel=channel)
        except Exception:
            continue
    return None


class _MemCreds:
    def put(self, ref, secret):
        pass

    def delete(self, ref):
        pass


class WebE2ECspTests(unittest.TestCase):
    def setUp(self):
        self._orig_pwd = os.environ.get("DAILY_CHECKIN_WEB_PASSWORD")
        self._orig_origins = os.environ.get("DAILY_CHECKIN_WEB_ORIGINS")
        self._orig_dispatch = os.environ.get("DAILY_CHECKIN_DISPATCH_MODE")
        os.environ["DAILY_CHECKIN_WEB_PASSWORD"] = "e2e-pass-123"
        os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)

        self.td = TemporaryDirectory()
        day = datetime.now().strftime("%Y-%m-%d")
        self.store = SystemStore(Path(self.td.name) / "system.db")
        self.store.upsert_site(
            "e2e-site",
            url="https://e2e.example.com",
            provider="newapi",
        )
        self.store.update_site_config("e2e-site", checkin_mode="auto", tags="api")
        self.store.upsert_site(
            "e2e-manual",
            url="https://manual.example.com",
            provider="manual",
        )
        self.store.update_site_config("e2e-manual", checkin_mode="manual", tags="manual")
        self.store.upsert_site(
            "e2e-failed",
            url="https://failed.example.com",
            provider="newapi",
        )
        self.store.update_site_config("e2e-failed", checkin_mode="auto", tags="api")
        self.store.materialize_day(day)
        self.store.set_task_result(day, "e2e-failed", "failed", reason="captcha timeout")
        run_id = self.store.create_run(day, "e2e")
        self.store.add_run_item(
            run_id,
            {
                "site": "e2e-site",
                "status": "OK",
                "latency_ms": 111,
                "provider": "newapi",
                "identity": {"user": "e2e"},
                "pre_state": "pending",
                "action": "checkin",
                "transition": "pending -> done",
                "post_state": "done",
                "confirmation": "ok",
            },
        )
        self.store.finish_run(run_id, 0, "ok")

        self.api_app = CheckinWebApp(self.store, _MemCreds())
        self.api_srv = ThreadingHTTPServer(("127.0.0.1", 0), self.api_app.handler())

        self.fe_srv = ThreadingHTTPServer(("127.0.0.1", 0), FrontendHandler)
        self.fe_srv.frontend_dir = (REPO / "web").resolve()
        self.api_origin = f"http://127.0.0.1:{self.api_srv.server_port}"
        self.fe_origin = f"http://127.0.0.1:{self.fe_srv.server_port}"
        self.fe_srv.extra_connect_src = self.api_origin
        os.environ["DAILY_CHECKIN_WEB_ORIGINS"] = self.fe_origin

        self.api_thread = threading.Thread(target=self.api_srv.serve_forever, daemon=True)
        self.fe_thread = threading.Thread(target=self.fe_srv.serve_forever, daemon=True)
        self.api_thread.start()
        self.fe_thread.start()

    def tearDown(self):
        self.api_srv.shutdown()
        self.api_srv.server_close()
        self.fe_srv.shutdown()
        self.fe_srv.server_close()
        self.td.cleanup()

        if self._orig_pwd is None:
            os.environ.pop("DAILY_CHECKIN_WEB_PASSWORD", None)
        else:
            os.environ["DAILY_CHECKIN_WEB_PASSWORD"] = self._orig_pwd

        if self._orig_origins is None:
            os.environ.pop("DAILY_CHECKIN_WEB_ORIGINS", None)
        else:
            os.environ["DAILY_CHECKIN_WEB_ORIGINS"] = self._orig_origins

        if self._orig_dispatch is None:
            os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)
        else:
            os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = self._orig_dispatch

    def test_real_browser_unlocks_and_walks_views_with_zero_csp_errors(self):
        is_ci = str(os.environ.get("CI") or "").strip().lower() in ("1", "true", "yes")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            if is_ci:
                self.fail("playwright not installed under CI=true")
            self.skipTest("playwright not installed")

        with sync_playwright() as p:
            browser = _launch_browser(p)
            if browser is None:
                if is_ci:
                    self.fail("No Chromium/Edge/Chrome browser binary available under CI=true")
                self.skipTest("No Chromium/Edge/Chrome browser binary available locally")

            page = browser.new_page(viewport={"width": 1440, "height": 900})
            csp_violations = []
            page_errors = []
            console_errors = []
            unexpected_http_errors = []

            page.add_init_script(f"""
              window.API_BASE = {self.api_origin!r};
              window.__cspViolations = [];
              document.addEventListener('securitypolicyviolation', (e) => {{
                window.__cspViolations.push({{
                  blockedURI: e.blockedURI,
                  violatedDirective: e.violatedDirective,
                  effectiveDirective: e.effectiveDirective,
                }});
              }});
            """)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "401" not in msg.text
                else None,
            )
            page.on(
                "response",
                lambda resp: unexpected_http_errors.append((resp.url, resp.status))
                if resp.status >= 400 and not (resp.url.endswith("/api/state") and resp.status == 401)
                else None,
            )

            try:
                page.goto(f"{self.fe_origin}/", wait_until="domcontentloaded", timeout=15000)
                page.locator("#auth-password-input").wait_for(timeout=10000)
                page.fill("#auth-password-input", "e2e-pass-123")
                page.get_by_role("button", name="解锁控制台").click()

                page.get_by_text("自动化签到中控总览").wait_for(timeout=10000)
                # Sticky unlock toast is visible; verify dismissal after 800ms click-guard
                page.get_by_text("控制台已解锁").wait_for(timeout=5000)
                page.wait_for_timeout(850)
                page.get_by_role("button", name="Dismiss").first.click()

                # Walk views & verify drawers cleanly against REAL Python backend
                for nav_id in ("tasks", "history", "manual", "queue", "health", "site-manage", "credentials", "batch-config"):
                    page.locator(f'[data-nav-id="{nav_id}"]').first.click()
                    page.wait_for_timeout(120)
                    if nav_id == "tasks":
                        page.get_by_text("e2e-site").first.click()
                        page.get_by_role("tab", name="健康诊断").click()
                        page.wait_for_timeout(120)
                        page.keyboard.press("Escape")
                    elif nav_id == "history":
                        row = page.locator("tbody tr").first
                        row.scroll_into_view_if_needed()
                        row.hover()
                        page.get_by_role("button", name="查看证据").first.click()
                        page.get_by_text("账号身份识别").wait_for(timeout=5000)
                        page.keyboard.press("Escape")
                    elif nav_id == "manual":
                        page.get_by_text("e2e-manual").first.wait_for(timeout=5000)
                        page.get_by_role("button", name="标记完成").first.click()
                        page.get_by_text("已打卡").first.wait_for(timeout=5000)
                    elif nav_id == "health":
                        page.get_by_text("e2e-failed").first.wait_for(timeout=5000)

                page.keyboard.press("Control+k")
                page.get_by_placeholder("搜索站点名称、视图或快捷命令...").wait_for(timeout=5000)
                page.keyboard.press("Escape")

                csp_violations = page.evaluate("window.__cspViolations")
            finally:
                browser.close()

            self.assertEqual(csp_violations, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
            self.assertEqual(unexpected_http_errors, [])


if __name__ == "__main__":
    unittest.main()
