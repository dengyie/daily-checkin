from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from typing import Any
from tests._support import runner_source

ROOT = Path(__file__).resolve().parents[1]


def load_runner(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "stealth_checkin_runner.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeLocator:
    def __init__(self):
        self.first = self

    async def click(self, **kwargs):
        return None

    async def evaluate(self, expression):
        return None

    async def count(self):
        return 0

    async def is_visible(self, **kwargs):
        return False


class FakePage:
    async def goto(self, *args, **kwargs): return None
    async def evaluate(self, *args, **kwargs): return "ready"


class FakeFrame:
    def __init__(self, url: str):
        self._url = url
        self._loc = FakeLocator()

    @property
    def url(self) -> str:
        return self._url

    def locator(self, sel):
        return self._loc


class FakePageWithFrames:
    def __init__(self, frames: list):
        self.frames = frames
        self._ctx = None

    @property
    def url(self):
        return self.frames[0].url if self.frames else ""

    @property
    def context(self):
        if self._ctx is None:
            class Ctx:
                async def cookies(self, urls=None):
                    return [{"name": "cf_clearance", "value": "x"*43}]
            self._ctx = Ctx()
        return self._ctx

    async def evaluate(self, *a, **k):
        return "ready"

    def locator(self, sel):
        return FakeLocator()


class ReviewFixTests(unittest.TestCase):
    def test_only_linuxdo_hosts_are_authorization_pages(self):
        m = load_runner("review_linuxdo_oauth_host")
        self.assertTrue(
            m.is_linuxdo_authorize_url(
                "https://connect.linux.do/oauth2/authorize?client_id=x"
            )
        )
        self.assertTrue(
            m.is_linuxdo_authorize_url(
                "https://linux.do/oauth/authorize?client_id=x"
            )
        )
        self.assertFalse(
            m.is_linuxdo_authorize_url(
                "https://free.vipclaude.codes/oauth/linuxdo"
            )
        )

    def test_sso_callback_upstream_failure_is_terminal(self):
        m = load_runner("review_sso_callback_upstream")
        self.assertEqual(
            m.sso_terminal_page_status(
                "Bad gateway Error code 502\nHost Error",
                "https://free.vipclaude.codes/oauth/linuxdo",
            ),
            "UPSTREAM_UNAVAILABLE",
        )
        self.assertEqual(
            m.sso_terminal_page_status(
                "LINUX DO Connect\nAzureKilnAPI\n最低 3 级\n你的信任等级 2，不满足该应用的要求",
                "https://connect.linux.do/oauth2/authorize?client_id=abc",
            ),
            "BUSINESS_INELIGIBLE",
        )
        res = m.result_from_sso_failure("BUSINESS_INELIGIBLE", "newapi_profile")
        self.assertEqual(res.reason, "business_ineligible")
        self.assertTrue(m.is_terminal_sso_failure("BUSINESS_INELIGIBLE"))
        self.assertIsNone(
            m.sso_terminal_page_status(
                "授权应用访问您的 LinuxDO 账户",
                "https://connect.linux.do/oauth2/authorize",
            )
        )

    def test_settle_loading_state_waits_for_tianji_account_hydration(self):
        """Static pages like api.tianji.cc.cd/games/ render `检测登录状态中`
        immediately before async fetch updates #gLoginTip / #gCheckin.
        Must wait briefly until the loading banner clears before judging auth/CTA.
        """
        import asyncio
        from unittest.mock import AsyncMock, patch
        m = load_runner("review_settle_loading")
        pages = iter([
            "账户 mango (ID 1)\n今日已签到\n今日奖励 +$0.26",
        ])

        async def fake_text(_page, _limit=900):
            return next(pages, "账户 mango\n今日已签到")

        with patch.object(m, "page_text", fake_text), \
             patch.object(m.asyncio, "sleep", AsyncMock()):
            settled = asyncio.run(
                m._settle_loading_state(
                    object(),
                    "当前真实余额 — 检测登录状态中… 立即签到",
                    max_s=4.0,
                    limit=900,
                )
            )
            unchanged = asyncio.run(
                m._settle_loading_state(object(), "normal page body", max_s=4.0, limit=900)
            )
        self.assertIn("今日已签到", settled)
        self.assertEqual(unchanged, "normal page body")

    def test_connection_closed_navigation_is_upstream_unavailable(self):
        m = load_runner("review_connection_closed")
        self.assertEqual(
            m.classify_navigation_error(
                "Page.goto: net::ERR_CONNECTION_CLOSED at "
                "https://welfare.0xpsyche.me/profile"
            ),
            "upstream_unavailable",
        )

    def test_goto_commit_timeout_is_upstream_unavailable(self):
        m = load_runner("review_navigation_timeout")
        message = "Page.goto: Timeout 30000ms exceeded."
        self.assertEqual(
            m.classify_navigation_error(
                message, "chrome-error://chromewebdata/"
            ),
            "upstream_unavailable",
        )
        self.assertEqual(
            m.classify_navigation_error(
                message, "https://slow.example/profile"
            ),
            "upstream_unavailable",
        )
        self.assertEqual(
            m.classify_navigation_error(
                "Locator.click: Timeout 3000ms exceeded.",
                "https://slow.example/profile",
            ),
            "error",
        )

    def test_explicit_prefer_port_outranks_environment(self):
        m = load_runner("review_prefer")
        old_probe = m._probe_cdp
        old_http = os.environ.get("CDP_HTTP")
        os.environ["CDP_HTTP"] = "http://127.0.0.1:9999"
        m._probe_cdp = lambda port: {"port": port, "http": f"http://127.0.0.1:{port}", "headless": False}
        try:
            result = m.discover_cdp_endpoint(prefer_port=9333, strict_prefer=True)
            self.assertEqual(result["port"], 9333)
            self.assertEqual(result["reason"], "prefer_port")
        finally:
            m._probe_cdp = old_probe
            if old_http is None: os.environ.pop("CDP_HTTP", None)
            else: os.environ["CDP_HTTP"] = old_http

    def test_checkin_profile_is_hard_preferred_over_newer_regular_chrome(self):
        m = load_runner("review_profile")
        old_ps, old_probe = m._ps_chrome_debug_candidates, m._probe_cdp
        m._ps_chrome_debug_candidates = lambda: [
            {"pid": 1, "port": 9222, "headless": False, "user_data_dir": "/Users/x/chrome-checkin-profile", "started": 100, "score": 600},
            {"pid": 2, "port": 9333, "headless": False, "user_data_dir": "/Users/x/Default", "started": 999, "score": 100},
        ]
        m._probe_cdp = lambda port: {"port": port, "http": f"http://127.0.0.1:{port}", "headless": False, "pages": 1}
        try:
            result = m.discover_cdp_endpoint()
            self.assertEqual(result["port"], 9222)
        finally:
            m._ps_chrome_debug_candidates, m._probe_cdp = old_ps, old_probe

    def test_find_temp_page_never_binds_unproven_blank(self):
        m = load_runner("review_target")
        page = type("Page", (), {"url": "about:blank"})()
        browser = type("Browser", (), {"contexts": [type("Context", (), {"pages": [page]})()]})()
        old_id = m.page_cdp_target_id
        async def no_id(_): return None
        m.page_cdp_target_id = no_id
        async def run():
            old_sleep = m.asyncio.sleep
            async def fast_sleep(_): return None
            m.asyncio.sleep = fast_sleep
            try: return await m.find_temp_page(browser, "ours", set())
            finally: m.asyncio.sleep = old_sleep
        try:
            self.assertIsNone(asyncio.run(run()))
        finally:
            m.page_cdp_target_id = old_id

    def test_live_click_evidence_and_post_click_done_is_ok(self):
        m = load_runner("review_action")
        adapter = m.SiteAdapter("A", "https://a.example", sign_selectors=["button"], already_selectors=["done"])
        page = FakePage()
        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "already_done", "wait_out_captcha", "wait_for_any_visible", "is_valid_checkin_confirm",
        )}
        calls = {"already": 0}
        async def none(*a, **k): return None
        async def text(*a, **k): return "ready"
        async def already(*a, **k):
            calls["already"] += 1
            return "btn:今日已签到" if calls["already"] >= 2 else None
        async def any_visible(*a, **k): return FakeLocator(), "button:has-text(立即签到)"
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.already_done = already
        m.wait_out_captcha = none
        m.wait_for_any_visible = any_visible
        m.is_valid_checkin_confirm = lambda _: False
        try:
            result = asyncio.run(m.legacy_checkin_on_page(page, adapter))
            self.assertEqual(result.status, "OK")
            self.assertEqual(result.action.kind, "dom_click")
            self.assertIn("立即签到", result.action.target)
            self.assertEqual(result.confirmation.kind, "dom_done_state")
            self.assertEqual(result.pre_state, "PENDING")
            self.assertEqual(result.post_state, "DONE")
            self.assertEqual(result.transition, "PENDING_TO_DONE")
            self.assertEqual(result.attribution, "runner")
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_provider_engine_has_runtime_legacy_rollback(self):
        m = load_runner("review_rollback")
        old_engine = m.PROVIDER_ENGINE
        old_legacy = m.legacy_checkin_on_page
        async def legacy(*args, **kwargs):
            return m.ok_result("ALREADY", detail="already")
        m.PROVIDER_ENGINE = "legacy"
        m.legacy_checkin_on_page = legacy
        try:
            result = asyncio.run(m.checkin_on_page(object(), m.SiteAdapter("A", "https://a.example")))
            self.assertEqual(result.provider, "legacy_browser")
            self.assertEqual(result.status, "FAIL")
            self.assertEqual(result.reason, "unattributed_success")
            self.assertIsNone(result.confirmation)
        finally:
            m.PROVIDER_ENGINE = old_engine
            m.legacy_checkin_on_page = old_legacy

    def test_native_click_records_native_action_and_disables_overlay(self):
        m = load_runner("review_native_action")
        adapter = m.resolve_site("wxiai", "https://api.wxiai.com/workspace")
        self.assertTrue(adapter.use_native_click)
        self.assertFalse(adapter.use_overlay_zapper)
        src = runner_source()
        self.assertIn('kind="native_click" if adapter.use_native_click else "dom_click"', src)

    def test_native_click_uses_element_evaluate_not_locator_click(self):
        m = load_runner("review_native_behavior")
        adapter = m.SiteAdapter(
            "wxiai", "https://api.wxiai.com/workspace",
            sign_selectors=["button"], already_selectors=["done"],
            use_native_click=True, use_overlay_zapper=False,
        )
        calls = []

        class Locator:
            async def click(self, **kwargs):
                calls.append("locator.click")
                raise AssertionError("native path used locator click")
            async def evaluate(self, expression):
                calls.append(expression)

        class Page(FakePage):
            pass

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "already_done", "wait_out_captcha", "wait_for_any_visible", "is_valid_checkin_confirm",
        )}
        async def none(*a, **k): return None
        async def text(*a, **k): return "ready"
        async def any_visible(*a, **k): return Locator(), "button:has-text(立即签到)"
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.already_done = none
        m.wait_out_captcha = none
        m.wait_for_any_visible = any_visible
        m.is_valid_checkin_confirm = lambda _: True
        try:
            result = asyncio.run(m.legacy_checkin_on_page(Page(), adapter))
            self.assertEqual(result.action.kind, "native_click")
            self.assertIn("(el) => el.click()", calls)
            self.assertNotIn("locator.click", calls)
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_action_is_preserved_when_post_click_path_raises(self):
        m = load_runner("review_action_exception")
        adapter = m.SiteAdapter("A", "https://a.example", sign_selectors=["button"])

        class RaisingLocator(FakeLocator):
            async def click(self, **kwargs):
                raise RuntimeError("click failed")

        class RaisingPage(FakePage):
            async def evaluate(self, *args, **kwargs):
                return None

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "already_done", "wait_out_captcha", "wait_for_any_visible", "is_valid_checkin_confirm",
        )}
        async def none(*a, **k): return None
        async def text(*a, **k): return "ready"
        async def any_visible(*a, **k): return RaisingLocator(), "button"
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.already_done = none
        m.wait_out_captcha = none
        m.wait_for_any_visible = any_visible
        m.is_valid_checkin_confirm = lambda _: False
        try:
            result = asyncio.run(m.legacy_checkin_on_page(RaisingPage(), adapter))
            self.assertEqual(result.status, "FAIL")
            self.assertIsNotNone(result.action)
            self.assertEqual(result.action.kind, "dom_click")
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_prefer_cta_pre_scan_includes_already_selectors(self):
        """yeelo v2 2026-11-19: prefer_cta_before_auth 的 pre-scan 必须把
        already 选择器一起纳入。已签态(签到按钮仅变 disabled、无「今日已签到」
        文本)下 sign selector 全带 :not(:disabled) 会漏命中,pre-scan 若认不
        出 done 态,SPA 水合瞬态先渲染的登录视图带着 LinuxDO CTA 会抢进 SSO
        (2026-11-19 04:16 实证:点未绑定 handler 的按钮 → TIMEOUT)。
        pre-scan 命中 already 时必须 cta_preferred=True,即完全跳过 SSO。"""
        m = load_runner("prefer_cta_prescan")
        adapter = m.SiteAdapter(
            "yeelo", "https://demo.yeelo.fun/admin/user-info",
            sign_selectors=['button:has-text("今日签到"):not(:disabled)'],
            already_selectors=['button:has-text("今日签到"):disabled'],
            prefer_cta_before_auth=True,
        )
        seen_selector_lists = []

        class Page(FakePage):
            pass

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "page_url", "already_done", "wait_out_captcha", "wait_for_any_visible",
            "is_valid_checkin_confirm", "classify_page_block",
        )}
        state = {"pre_used": 'button:has-text("今日签到"):disabled'}
        async def none(*a, **k): return None
        async def text(*a, **k): return "ready"
        async def url(*a, **k): return "https://demo.yeelo.fun/admin/user-info"
        async def any_visible(page, selectors, *a, **k):
            seen_selector_lists.append(list(selectors))
            if state["pre_used"]:
                used, state["pre_used"] = state["pre_used"], ""
                return FakeLocator(), used
            return FakeLocator(), 'button:has-text("今日签到"):not(:disabled)'
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.page_url = url
        m.already_done = none
        m.wait_out_captcha = none
        m.wait_for_any_visible = any_visible
        m.is_valid_checkin_confirm = lambda _: True
        m.classify_page_block = lambda *a, **k: None
        try:
            result = asyncio.run(m.legacy_checkin_on_page(Page(), adapter))
            # pre-scan 的选择器列表必须包含 already 选择器
            self.assertTrue(seen_selector_lists)
            self.assertIn(
                'button:has-text("今日签到"):disabled', seen_selector_lists[0],
                "pre-scan 选择器必须包含 already(已签态 disabled 按钮也要算 CTA 命中)",
            )
            # maybe_sso_if_needed 全程未被调用(cta_preferred 跳过 SSO)——上面
            # maybe_sso_if_needed=none 返回 None 与真 SSO 无异,但断言 seen 中
            # pre-scan 首查即命中已签态说明跳过了 SSO 分支;再断言结果非 SSO 失败
            self.assertNotEqual(result.reason, "timeout")
            self.assertNotIn("not logged in", (result.detail or "").lower())
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_prefer_cta_pre_scan_done_signal_skips_sso(self):
        """pre-scan 命中 already 选择器返回 DONE: 前缀信号时(cta 未找到但已签
        DOM 可见),不得进 SSO,应按已签处理或至少不报 not logged in。"""
        m = load_runner("prefer_cta_done_sig")
        adapter = m.SiteAdapter(
            "yeelo", "https://demo.yeelo.fun/admin/user-info",
            sign_selectors=['button:has-text("今日签到"):not(:disabled)'],
            already_selectors=['button:has-text("今日签到"):disabled'],
            prefer_cta_before_auth=True,
        )
        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "page_url", "already_done", "wait_out_captcha", "wait_for_any_visible",
            "is_valid_checkin_confirm", "classify_page_block",
        )}
        async def none(*a, **k): return None
        async def text(*a, **k): return "ready"
        async def url(*a, **k): return "https://demo.yeelo.fun/admin/user-info"
        async def any_visible(*a, **k): return None, "DONE:btn:disabled:今日签到"
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.page_url = url
        m.already_done = none
        m.wait_out_captcha = none
        m.wait_for_any_visible = any_visible
        m.is_valid_checkin_confirm = lambda _: True
        m.classify_page_block = lambda *a, **k: None
        try:
            result = asyncio.run(m.legacy_checkin_on_page(FakePage(), adapter))
            # CTA 主扫描收到 DONE: 信号 → confirmed_done_result,绝不报 SSO 失败
            self.assertNotIn("not logged in", (result.detail or "").lower())
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_post_click_business_restriction_is_not_no_confirm(self):
        m = load_runner("review_post_click_block")
        adapter = m.SiteAdapter(
            "A", "https://a.example/profile", kind="newapi_profile",
            sign_selectors=["button"], already_selectors=["done"],
        )
        state = {"clicked": False}

        class Locator(FakeLocator):
            async def click(self, **kwargs):
                state["clicked"] = True

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "page_url", "already_done", "wait_out_captcha", "wait_for_any_visible",
            "is_valid_checkin_confirm", "classify_page_block",
        )}
        async def none(*a, **k): return None
        async def text(*a, **k): return "今日还差 ¥5.00 当天需消耗 ¥5.00 永久余额"
        async def url(*a, **k): return "https://a.example/profile"
        async def visible(*a, **k): return Locator(), "button:has-text(立即签到)"
        original_classifier = m.classify_page_block
        def classify(body, page_url=""):
            return original_classifier(body, page_url) if state["clicked"] else None
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = text
        m.page_url = url
        m.already_done = none
        m.wait_out_captcha = none
        m.wait_for_any_visible = visible
        m.is_valid_checkin_confirm = lambda _: False
        m.classify_page_block = classify
        try:
            result = asyncio.run(m.legacy_checkin_on_page(FakePage(), adapter))
            self.assertEqual(result.status, "FAIL")
            self.assertEqual(result.reason, "business_ineligible")
            self.assertIsNotNone(result.action)
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_post_click_captcha_wait_runs_once_per_action(self):
        m = load_runner("review_single_captcha_wait")
        adapter = m.SiteAdapter(
            "A", "https://a.example/profile", kind="newapi_profile",
            already_selectors=["done"],
        )
        calls = {"wait": 0}

        async def blocking(*args, **kwargs):
            return True

        async def cleared(*args, **kwargs):
            calls["wait"] += 1
            return None

        async def text(*args, **kwargs):
            return "dashboard without confirmation"

        async def no_already(*args, **kwargs):
            return ""

        async def fast_sleep(*args, **kwargs):
            return None

        old = {name: getattr(m, name) for name in (
            "captcha_blocking", "wait_out_captcha", "page_text", "already_done",
        )}
        old_sleep = m.asyncio.sleep
        m.captcha_blocking = blocking
        m.wait_out_captcha = cleared
        m.page_text = text
        m.already_done = no_already
        m.asyncio.sleep = fast_sleep
        try:
            action = m.ActionEvidence(kind="dom_click", target="button")
            result = asyncio.run(
                m._click_cta_and_confirm(
                    FakePage(), FakeLocator(), "button", adapter, action
                )
            )
            self.assertEqual(result.reason, "interactive")
            self.assertEqual(calls["wait"], 1)
        finally:
            for name, value in old.items(): setattr(m, name, value)
            m.asyncio.sleep = old_sleep

    def test_turnstile_timeout_never_clicks_business_cta(self):
        m = load_runner("review_turnstile_no_blind_click")
        adapter = m.SiteAdapter("A", "https://a.example/checkin")
        calls = {"click": 0}

        class Locator(FakeLocator):
            async def click(self, **kwargs):
                calls["click"] += 1

        async def token_timeout(*args, **kwargs):
            return False

        old_wait = m.wait_turnstile_token
        m.wait_turnstile_token = token_timeout
        try:
            action = m.ActionEvidence(kind="dom_click", target="button")
            result = asyncio.run(
                m._click_cta_and_confirm(
                    FakePage(), Locator(), "button", adapter, action
                )
            )
            self.assertEqual(result.reason, "interactive")
            self.assertEqual(result.stage, "protection")
            self.assertEqual(calls["click"], 0)
        finally:
            m.wait_turnstile_token = old_wait

    def test_604020_catalog_marks_missing_checkin_capability(self):
        m = load_runner("review_604020_capability")
        adapter = m.resolve_site("604020", "https://search.604020.xyz/")
        self.assertTrue(adapter.feature_unavailable_reason)

        class Page(FakePage):
            url = "https://search.604020.xyz/"

        async def none(*args, **kwargs):
            return None

        async def false(*args, **kwargs):
            return False

        async def no_already(*args, **kwargs):
            return ""

        async def no_visible(*args, **kwargs):
            return None, None

        async def dashboard(*args, **kwargs):
            return (
                "Searchix 控制台 令牌 使用日志 充值中心 个人设置 "
                "接入指南 USERNAME 永久 $2.08 今日 $2.05"
            )

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed",
            "page_text", "already_done", "wait_out_captcha", "captcha_blocking",
            "wait_for_any_visible", "first_visible",
        )}
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = none
        m.page_text = dashboard
        m.already_done = no_already
        m.wait_out_captcha = none
        m.captcha_blocking = false
        m.wait_for_any_visible = no_visible
        m.first_visible = no_visible
        try:
            result = asyncio.run(m.legacy_checkin_on_page(Page(), adapter))
            self.assertEqual(result.reason, "feature_unavailable")
            self.assertEqual(result.detail, adapter.feature_unavailable_reason)
        finally:
            for name, value in old.items(): setattr(m, name, value)

    def test_health_metadata_failure_never_demotes_business_result(self):
        m = load_runner("review_health_best_effort")
        result = m.ok_result("OK", site="A", detail="签到成功")

        class BrokenStore:
            def record_site_health(self, *args):
                raise RuntimeError("database is locked")

        self.assertFalse(m.record_site_health_best_effort(BrokenStore(), "A", result))
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.detail, "签到成功")

    def test_custom_log_dir_owns_jsonl_last_run_and_lock(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("DAILY_CHECKIN_LOG_DIR")
            os.environ["DAILY_CHECKIN_LOG_DIR"] = td
            try:
                m = load_runner("review_custom_log_dir")
                root = Path(td)
                self.assertEqual(m.CHECKIN_LOG_DIR, root)
                self.assertEqual(m.LAST_RUN_STATUS, root / "last-run.json")
                self.assertEqual(m.RUN_LOCK_PATH, root / "daily-checkin.lock")
                m.append_checkin_log(m.fail_result("fixture", site="A"), "2099-01-01")
                m.write_last_run_status(
                    exit_code=0, cdp=None, results=[], reason="dry_run"
                )
                self.assertTrue((root / "2099-01-01.jsonl").is_file())
                payload = json.loads((root / "last-run.json").read_text())
                self.assertEqual(payload["reason"], "dry_run")
            finally:
                if old is None:
                    os.environ.pop("DAILY_CHECKIN_LOG_DIR", None)
                else:
                    os.environ["DAILY_CHECKIN_LOG_DIR"] = old

    def test_append_checkin_log_uses_field_allowlist_and_trims(self):
        """Log payload is allowlist-only (no asdict), latency_ms is int, long fields trim."""
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("DAILY_CHECKIN_LOG_DIR")
            os.environ["DAILY_CHECKIN_LOG_DIR"] = td
            try:
                m = load_runner("review_log_allowlist")
                result = m.ok_result(
                    "OK", site="A", detail="x" * 500, latency_ms=123,
                    provider="wisart",
                )
                m.append_checkin_log(result, "2099-01-02")
                line = (Path(td) / "2099-01-02.jsonl").read_text().strip()
                payload = json.loads(line)
                # HARD-CODED expected key set (NOT derived from
                # _LOG_SCALAR_FIELDS): if someone adds a junk field to the
                # allowlist OR reverts to asdict(), this comparison fails.
                # (Set-equality against set(m._LOG_SCALAR_FIELDS) would be
                # self-oracle — allowlist is a mirror of the dataclass.)
                self.assertEqual(
                    set(payload),
                    {
                        "status", "reason", "detail", "site", "adapter",
                        "marked", "provider", "stage", "pre_state", "post_state",
                        "transition", "attribution", "business_status",
                        "business_reason", "projection_status",
                        "projection_reason", "latency_ms", "action",
                        "confirmation", "identity", "balance", "ts",
                    },
                )
                self.assertEqual(payload["latency_ms"], 123)
                self.assertEqual(payload["provider"], "wisart")
                self.assertEqual(len(payload["detail"]), m._LOG_MAX_FIELD_LEN)
                # Type guard: allowlist scalars are str/None; evidence is dict/None.
                for key in set(payload) - {"action", "confirmation", "identity", "balance", "ts"}:
                    self.assertNotIsInstance(payload[key], (dict, list),
                                             f"{key} is a nested object in the log (leak?)")
                for key in ("action", "confirmation", "identity", "balance"):
                    self.assertTrue(payload[key] is None or isinstance(payload[key], dict))
            finally:
                if old is None:
                    os.environ.pop("DAILY_CHECKIN_LOG_DIR", None)
                else:
                    os.environ["DAILY_CHECKIN_LOG_DIR"] = old

    def test_append_checkin_log_evidence_goes_through_evidence_dict(self):
        """Nested action/confirmation/identity are type-guarded evidence_dict output."""
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("DAILY_CHECKIN_LOG_DIR")
            os.environ["DAILY_CHECKIN_LOG_DIR"] = td
            try:
                m = load_runner("review_log_evidence")
                from checkin_core.models import ActionEvidence
                result = m.ok_result(
                    "OK", site="A",
                    action=ActionEvidence(kind="dom_click", target="btn", attempted_at="t"),
                )
                m.append_checkin_log(result, "2099-01-03")
                payload = json.loads((Path(td) / "2099-01-03.jsonl").read_text().strip())
                self.assertEqual(payload["action"]["kind"], "dom_click")
                self.assertEqual(payload["action"]["target"], "btn")
                self.assertIsNone(payload["confirmation"])
                self.assertIsNone(payload["identity"])
                self.assertIsNone(payload["balance"])
            finally:
                if old is None:
                    os.environ.pop("DAILY_CHECKIN_LOG_DIR", None)
                else:
                    os.environ["DAILY_CHECKIN_LOG_DIR"] = old

    def test_retry_auto_fail_falls_back_to_db_failed_rows(self):
        """Without Obsidian projection, --retry-auto-fail retries today's DB failed rows."""
        from checkin_core.store import SystemStore
        with tempfile.TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "system.db")
            store.upsert_task("2026-08-19", "A", "https://a.example")
            store.upsert_task("2026-08-19", "B", "https://b.example")
            store.upsert_task("2026-08-19", "C", "https://c.example")
            store.set_task_result("2026-08-19", "A", "failed", "no_confirm")
            store.set_task_result("2026-08-19", "B", "done")
            # C stays pending.
            m = load_runner("review_db_failed_rows")
            system_rows = m.select_db_failed_rows(
                store.tasks("2026-08-19", pending_only=False)
            )
            self.assertEqual([r["name"] for r in system_rows], ["A"])

    def test_dry_run_writes_attempt_without_business_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            m = load_runner("review_attempt_split")
            m.LAST_RUN_STATUS = Path(td) / "last-run.json"
            m.LAST_ATTEMPT_STATUS = Path(td) / "last-attempt.json"
            m.write_last_run_status(
                exit_code=0, cdp=None, results=[], reason="dry_run",
                source="cron", mode="dry_run", update_business_run=False,
            )
            self.assertFalse(m.LAST_RUN_STATUS.exists())
            self.assertEqual(
                json.loads(m.LAST_ATTEMPT_STATUS.read_text())["mode"], "dry_run"
            )

    def test_dry_run_early_exit_writes_custom_last_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks = root / "tasks"
            logs = root / "logs"
            tasks.mkdir()
            day = datetime.now().strftime("%Y-%m-%d")
            (tasks / f"{day} 每日任务.md").write_text(
                "- [ ] #task #日常 [fixture](https://fixture.example/profile)\n",
                encoding="utf-8",
            )
            env = dict(os.environ)
            env.update({
                "DAILY_CHECKIN_TASKS_DIR": str(tasks),
                "DAILY_CHECKIN_DB": str(root / "system.db"),
                "DAILY_CHECKIN_LOG_DIR": str(logs),
            })
            result = subprocess.run(
                [sys.executable, str(ROOT / "stealth_checkin_runner.py"), "--dry-run"],
                cwd=ROOT,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            payload = json.loads((logs / "last-attempt.json").read_text())
            self.assertEqual(payload["reason"], "dry_run")
            self.assertEqual(payload["exit"], 0)
            self.assertEqual(payload["total"], 0)
            self.assertFalse((logs / "last-run.json").exists())

    def test_dry_run_with_no_pending_tasks_does_not_replace_business_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks = root / "tasks"
            logs = root / "logs"
            tasks.mkdir()
            logs.mkdir()
            day = datetime.now().strftime("%Y-%m-%d")
            (tasks / f"{day} 每日任务.md").write_text(
                "- [x] #task #日常 [fixture](https://fixture.example/profile)\n",
                encoding="utf-8",
            )
            business = b'{"reason":"done","total":75}\n'
            (logs / "last-run.json").write_bytes(business)
            env = dict(os.environ)
            env.update({
                "DAILY_CHECKIN_TASKS_DIR": str(tasks),
                "DAILY_CHECKIN_DB": str(root / "system.db"),
                "DAILY_CHECKIN_LOG_DIR": str(logs),
            })
            result = subprocess.run(
                [sys.executable, str(ROOT / "stealth_checkin_runner.py"), "--dry-run"],
                cwd=ROOT, env=env, text=True,
                encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            attempt = json.loads((logs / "last-attempt.json").read_text())
            self.assertEqual((attempt["reason"], attempt["mode"]), ("dry_run", "dry_run"))
            self.assertEqual((logs / "last-run.json").read_bytes(), business)

    def test_dry_run_uses_sqlite_tasks_when_obsidian_file_is_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            logs = root / "logs"
            db_path = root / "system.db"
            day = datetime.now().strftime("%Y-%m-%d")
            from checkin_core.store import SystemStore

            SystemStore(db_path).upsert_task(
                day, "fixture", "https://fixture.example/profile", status="pending"
            )
            env = dict(os.environ)
            env.update({
                "DAILY_CHECKIN_TASKS_DIR": str(root / "missing-tasks"),
                "DAILY_CHECKIN_DB": str(db_path),
                "DAILY_CHECKIN_LOG_DIR": str(logs),
            })
            result = subprocess.run(
                [sys.executable, str(ROOT / "stealth_checkin_runner.py"), "--dry-run"],
                cwd=ROOT, env=env, text=True,
                encoding="utf-8", errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("Obsidian projection unavailable; continuing with SQLite", result.stdout)
            self.assertIn("Pending sites: 1", result.stdout)
            self.assertIn("fixture [newapi_profile]", result.stdout)

    def test_targeted_scope_never_replaces_full_run_summary(self):
        m = load_runner("review_targeted_scope")
        full_args = m.parse_cli_args([])
        only_args = m.parse_cli_args(["--only", "A,B"])
        retry_args = m.parse_cli_args(["--retry-auto-fail"])
        task_args = m.parse_cli_args(["--task-file", "/tmp/probe.md"])
        self.assertEqual(m.classify_run_scope(full_args, set()), ("full", []))
        self.assertEqual(
            m.classify_run_scope(only_args, {"A", "B"}),
            ("targeted", ["A", "B"]),
        )
        self.assertEqual(m.classify_run_scope(retry_args, set())[0], "targeted")
        self.assertEqual(m.classify_run_scope(task_args, set())[0], "targeted")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m.LAST_ATTEMPT_STATUS = root / "last-attempt.json"
            m.LAST_RUN_STATUS = root / "last-run.json"
            full = b'{"scope":"full","total":75}\n'
            m.LAST_RUN_STATUS.write_bytes(full)
            result = m.ok_result("OK", site="A", detail="领取成功")
            m.write_last_run_status(
                exit_code=0, cdp=None, results=[result],
                reason="done", source="cli", scope="targeted",
                target_sites=["A"], update_business_run=False,
            )
            attempt = json.loads(m.LAST_ATTEMPT_STATUS.read_text())
            self.assertEqual(attempt["scope"], "targeted")
            self.assertEqual(attempt["target_sites"], ["A"])
            self.assertEqual(m.LAST_RUN_STATUS.read_bytes(), full)

    def test_web_full_run_never_replaces_cron_summary(self):
        """A web-triggered full batch is a manual rerun and must not mask the
        daily cron summary in last-run.json, even though its scope is 'full'."""
        m = load_runner("review_web_full")
        self.assertTrue(m.should_update_business_run("full", "cron"))
        self.assertTrue(m.should_update_business_run("full", "cli"))
        self.assertFalse(m.should_update_business_run("full", "web"))
        self.assertFalse(m.should_update_business_run("targeted", "web"))
        self.assertFalse(m.should_update_business_run("targeted", "cron"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m.LAST_ATTEMPT_STATUS = root / "last-attempt.json"
            m.LAST_RUN_STATUS = root / "last-run.json"
            cron_summary = b'{"scope":"full","source":"cron","total":75}\n'
            m.LAST_RUN_STATUS.write_bytes(cron_summary)
            result = m.ok_result("OK", site="A", detail="领取成功")
            web_scope = "full"
            m.write_last_run_status(
                exit_code=0, cdp=None, results=[result],
                reason="done", source="web", scope=web_scope,
                target_sites=[],
                update_business_run=m.should_update_business_run(web_scope, "web"),
            )
            self.assertEqual(m.LAST_RUN_STATUS.read_bytes(), cron_summary)
            attempt = json.loads(m.LAST_ATTEMPT_STATUS.read_text())
            self.assertEqual(attempt["scope"], "full")

    def test_projection_unavailable_counts_include_failed_business_runs(self):
        """projection_failure_counts must remain symmetric: a FAIL where the
        durable sink is unavailable is also a failed projection (previously only
        successful business runs were counted, hiding 56 of 79 rows)."""
        m = load_runner("review_proj_sym")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m.LAST_ATTEMPT_STATUS = root / "last-attempt.json"
            m.LAST_RUN_STATUS = root / "last-run.json"
            fail_ok = m.ok_result("OK", site="x", detail="ok")
            fail_ok.projection_status = "failed"
            fail_ok.projection_reason = "task_projection_unavailable:/no/tasks"
            failed = m.fail_result("no_button", site="y")
            failed.projection_status = "failed"
            failed.projection_reason = "task_projection_unavailable:/no/tasks"
            m.write_last_run_status(
                exit_code=1, cdp=None, results=[fail_ok, failed],
                reason="fail", source="cron", scope="full",
            )
            payload = json.loads(m.LAST_RUN_STATUS.read_text())
            self.assertEqual(
                payload["projection_failure_counts"]["task_projection_unavailable"], 2
            )

    def test_hard_cdp_failure_overrides_prior_success(self):
        m = load_runner("review_hard_error")
        results = [m.ok_result("OK", site="first", detail="confirmed")]
        exit_code, reason = m.finalize_batch_status(
            results, (2, "cdp_lost:websocket reset")
        )
        self.assertEqual(exit_code, 2)
        self.assertTrue(reason.startswith("cdp_lost:"))

    def test_run_set_excludes_catalog_sites_missing_from_task_file(self):
        """materialize_day adds every enabled catalog site as pending, but the
        projection sink (task file) has no row for them — running them would
        trip task_projection_missing and abort the batch. The run set must be
        restricted to names present in the file."""
        m = load_runner("review_sink_align")
        src = runner_source()
        run_body = src.split("async def run(", 1)[1]
        # filter applied to the pending system_rows before building adapters
        self.assertIn("file_task_names", run_body)
        self.assertIn(
            'system_rows = [r for r in system_rows if r.get("name") in file_task_names]',
            run_body,
        )
        # behavior: parse_open_tasks drives the allowed set
        content = (
            "- [ ] #task #日常 [A](https://a)\n"
            "- [x] #task #日常 [B](https://b)\n"
        )
        names = {n for n, _ in m.parse_open_tasks(content)}
        self.assertEqual(names, {"A"})  # B done → not open → not eligible

    def test_explicit_cdp_probes_once_without_rediscovery(self):
        """An explicit --cdp must probe that exact endpoint, not re-rank all
        Chrome instances (which could select a different one after cron's
        preflight already fixed the endpoint)."""
        src = runner_source()
        run_body = src.split("async def run(", 1)[1]
        cdp_branch = run_body.split("if args.cdp:", 1)[1].split("else:", 1)[0]
        self.assertIn("_probe_cdp_http(http)", cdp_branch)
        self.assertNotIn("discover_cdp_endpoint(", cdp_branch)

    def test_passive_turnstile_frame_does_not_block_enabled_cta(self):
        """Turnstile challenge frames load their URL internally; the iframe's
        DOM src does not contain 'turnstile'. The frame must be detected, but a
        passive token widget must not enter the 40s human captcha gate before
        wait_turnstile_token gets a chance to poll it."""
        m = load_runner("review_turnstile")
        page = FakePageWithFrames([
            FakeFrame("https://check.verydio.com/"),
            FakeFrame(
                "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/"
                "h/b/turnstile/f/av0/0x4AAAAAA"
            ),
        ])
        self.assertTrue(asyncio.run(m.captcha_dom_present(page)))
        self.assertFalse(asyncio.run(m.captcha_blocking(page)))

    def test_hcaptcha_frame_remains_blocking(self):
        m = load_runner("review_hcaptcha")
        page = FakePageWithFrames([
            FakeFrame("https://checkin.new-api.abrdns.com/checkin"),
            FakeFrame("https://newassets.hcaptcha.com/captcha/v1/fixture/static/hcaptcha.html"),
        ])
        self.assertTrue(asyncio.run(m.captcha_dom_present(page)))
        self.assertTrue(asyncio.run(m.captcha_blocking(page)))

    def test_image_captcha_modal_is_interactive(self):
        m = load_runner("review_image_captcha_modal")
        text = "每日签到\n立即签到\n安全验证\n刷新验证码\n取消\n确认"
        self.assertTrue(m.has_interactive_captcha(text))

    def test_image_captcha_modal_dom_blocks_when_body_preview_is_truncated(self):
        m = load_runner("review_image_captcha_dom")

        class Locator(FakeLocator):
            def __init__(self, present=False):
                self.present = present
                self.first = self

            async def count(self):
                return 1 if self.present else 0

        class Page(FakePageWithFrames):
            def __init__(self):
                super().__init__([])

            async def evaluate(self, *args, **kwargs):
                return "dashboard preview without modal text"

            def locator(self, selector):
                return Locator(
                    "安全验证" in selector and "刷新验证码" in selector
                )

        self.assertTrue(asyncio.run(m.captcha_blocking(Page())))

    def test_turnstile_retry_start_button_detection_and_click(self):
        m = load_runner("review_turnstile_start_btn")
        clicked = []

        class Locator(FakeLocator):
            def __init__(self, selector):
                self.selector = selector
                self.first = self

            async def count(self):
                if "data-relay-turnstile-start" in self.selector:
                    return 1
                return 0

            async def is_visible(self, **kwargs):
                return "data-relay-turnstile-start" in self.selector

            async def click(self, **kwargs):
                clicked.append(self.selector)

        class Page(FakePageWithFrames):
            def __init__(self):
                super().__init__([])

            async def evaluate(self, *args, **kwargs):
                return "profile preview without modal text"

            def locator(self, selector):
                return Locator(selector)

        page = Page()
        self.assertTrue(asyncio.run(m.captcha_dom_present(page)))
        self.assertTrue(asyncio.run(m.interactive_captcha_dom_present(page)))
        self.assertTrue(asyncio.run(m.captcha_blocking(page)))
        self.assertTrue(asyncio.run(m.try_click_challenge_widgets(page)))
        self.assertEqual(
            clicked,
            ["button[data-relay-turnstile-start]:not([hidden]):not([disabled])"],
        )

    def test_bare_start_auth_button_without_dialog_does_not_false_positive_block(self):
        m = load_runner("review_bare_auth_btn")

        class Locator(FakeLocator):
            def __init__(self, selector):
                self.selector = selector
                self.first = self

            async def count(self):
                # 仅当选择器未限定在验证弹窗内直接匹配「开始认证」时才算命中，验证绝不误判普通资料按钮
                parts = [p.strip() for p in self.selector.split(",")]
                if any(p.startswith("button:has-text('开始认证')") for p in parts):
                    return 1
                return 0

        class Page(FakePageWithFrames):
            def __init__(self):
                super().__init__([])

            async def evaluate(self, *args, **kwargs):
                return "个人资料 实名认证 开始认证"

            def locator(self, selector):
                return Locator(selector)

        self.assertFalse(asyncio.run(m.captcha_blocking(Page())))

    def test_shield_pow_challenge_is_clicked(self):
        m = load_runner("review_shield_pow")
        calls = []

        class Locator(FakeLocator):
            def __init__(self, selector):
                self.selector = selector
                self.first = self

            async def is_visible(self, **kwargs):
                return self.selector == ".pow-icon"

            async def click(self, **kwargs):
                calls.append(self.selector)

        class Page:
            frames = []

            def locator(self, selector):
                return Locator(selector)

        self.assertTrue(asyncio.run(m.try_click_challenge_widgets(Page())))
        self.assertEqual(calls, [".pow-icon"])

    def test_shield_pow_dom_is_blocking_until_solved(self):
        m = load_runner("review_shield_pow_blocking")

        class Locator(FakeLocator):
            def __init__(self, selector):
                self.selector = selector
                self.first = self

            async def count(self):
                return 1 if ".pow-captcha" in self.selector else 0

        class Page(FakePageWithFrames):
            def __init__(self):
                super().__init__([])

            async def evaluate(self, *args, **kwargs):
                return "dashboard preview without challenge text"

            def locator(self, selector):
                return Locator(selector)

        self.assertTrue(asyncio.run(m.captcha_blocking(Page())))

    def test_cf_clearance_cookie_detected(self):
        m = load_runner("review_clearance")
        page = FakePageWithFrames([FakeFrame("http://fapi.leileihog.top/profile")])
        self.assertTrue(asyncio.run(m.has_cf_clearance(page)))

    def test_cf_clearance_cookie_is_scoped_to_current_site(self):
        m = load_runner("review_clearance_scope")
        requested = []

        class Ctx:
            async def cookies(self, urls=None):
                requested.extend(urls or [])
                return []

        class Page(FakePageWithFrames):
            url = "https://current.example/profile"

        page = Page([FakeFrame("https://current.example/profile")])
        page._ctx = Ctx()
        self.assertFalse(asyncio.run(m.has_cf_clearance(page)))
        self.assertEqual(requested, ["https://current.example/profile"])

    def test_no_turnstile_frame_not_blocking(self):
        m = load_runner("review_noturnstile")
        page = FakePageWithFrames([FakeFrame("http://fapi.leileihog.top/profile")])
        # no challenge frame, no cf cookie in this variant
        class NoCookieCtx:
            async def cookies(self, urls=None):
                return [{"name": "session", "value": "abc"}]
        page._ctx = NoCookieCtx()
        self.assertFalse(asyncio.run(m.captcha_dom_present(page)))


class PersistenceContractTests(unittest.TestCase):
    """Real fake-store behavior: each site persisted exactly once with the
    correct projection_status / projection_reason, independent of the
    business outcome."""

    def _harness(self):
        m = load_runner("review_persist")
        calls = {"log": [], "item": [], "results": [], "task": []}

        def fake_log(result, day=None):
            calls["log"].append(result)
        def fake_item(run_id, result):
            calls["item"].append(result)
        def fake_task(day, name, status, reason=""):
            calls["task"].append((name, status, reason))

        old_log, old_item = m.append_checkin_log, None
        m.append_checkin_log = fake_log
        return m, calls, fake_item, fake_task, old_log

    def _simulate(self, m, calls, fake_item, fake_task, result, apply_ret):
        """Mirror the batch tail: apply projection then persist exactly once."""
        run_id = 1
        today = "2026-08-10"
        name = result.site
        if result.ok:
            content, changed = apply_ret
            if changed:
                result.marked = True
                result.projection_status = "succeeded"
                result.projection_reason = ""
                fake_task(today, name, "done")
            else:
                result.projection_status = "failed"
                result.projection_reason = f"task_projection_missing:{name}"
                result.business_status = result.status
                result.business_reason = result.reason
                fake_task(today, name, "done")
        else:
            fch = apply_ret[1]
            if fch:
                result.projection_status = "succeeded"
                result.projection_reason = ""
            else:
                result.projection_status = "failed"
                result.projection_reason = f"task_projection_missing:{name}"
            fake_task(today, name, "failed", result.reason or "fail")
        m.append_checkin_log(result, today)
        fake_item(run_id, result)
        calls["results"].append(result)
        return result

    def test_success_projection_success_writes_once_done(self):
        m, calls, fake_item, fake_task, _ = self._harness()
        r = m.ok_result("OK", site="A", detail="confirmed")
        self._simulate(m, calls, fake_item, fake_task, r, ("content", True))
        self.assertEqual(len(calls["log"]), 1)
        self.assertEqual(len(calls["item"]), 1)
        self.assertEqual(len(calls["results"]), 1)
        self.assertEqual(r.projection_status, "succeeded")
        self.assertEqual(r.projection_reason, "")
        self.assertEqual(calls["task"], [("A", "done", "")])

    def test_success_projection_failure_preserves_business_success(self):
        m, calls, fake_item, fake_task, _ = self._harness()
        r = m.ok_result("OK", site="A", detail="confirmed")
        out = self._simulate(m, calls, fake_item, fake_task, r, ("content", False))
        self.assertEqual(len(calls["log"]), 1)
        self.assertEqual(len(calls["item"]), 1)
        self.assertEqual(len(calls["results"]), 1)
        self.assertEqual(out.status, "OK")
        self.assertEqual(out.projection_status, "failed")
        self.assertEqual(out.projection_reason, "task_projection_missing:A")
        self.assertEqual(calls["task"], [("A", "done", "")])

    def test_failure_projection_success_marks_succeeded(self):
        m, calls, fake_item, fake_task, _ = self._harness()
        r = m.fail_result("no_confirm", site="B", detail="no confirm")
        out = self._simulate(m, calls, fake_item, fake_task, r, ("content", True))
        self.assertEqual(out.projection_status, "succeeded")
        self.assertEqual(out.projection_reason, "")
        self.assertEqual(len(calls["log"]), 1)
        self.assertEqual(len(calls["item"]), 1)
        self.assertEqual(calls["task"], [("B", "failed", "no_confirm")])

    def test_failure_projection_failure_marks_failed(self):
        m, calls, fake_item, fake_task, _ = self._harness()
        r = m.fail_result("no_confirm", site="B", detail="no confirm")
        out = self._simulate(m, calls, fake_item, fake_task, r, ("content", False))
        self.assertEqual(out.projection_status, "failed")
        self.assertEqual(out.projection_reason, "task_projection_missing:B")
        self.assertEqual(len(calls["log"]), 1)
        self.assertEqual(len(calls["item"]), 1)

    def test_crash_projection_success_marks_succeeded(self):
        m, calls, fake_item, fake_task, _ = self._harness()
        r = m.fail_result("crash", site="C", detail="boom")
        out = self._simulate(m, calls, fake_item, fake_task, r, ("content", True))
        self.assertEqual(out.projection_status, "succeeded")
        self.assertEqual(len(calls["log"]), 1)
        self.assertEqual(len(calls["item"]), 1)


class AuthGateTests(unittest.TestCase):
    """Coverage for is_auth_gated_empty + the legacy no_button auth-gate
    SSO retry dispatch (commit 1cad285 / 57c9e84).  The gate fires only when
    the SPA renders a 404 shell while the URL stays on the target route."""

    SHELL = "404 糟糕！页面未找到！ 返回 返回主页"   # 404 shell, no chrome
    DASH = "跳到主内容 Toggle Sidebar 控制台 概览 数据看板 个人资料"  # signed-in chrome
    LOGIN = "请先登录 用户名 密码 登录"              # looks_logged_out True

    def test_is_auth_gated_empty_branches(self):
        m = load_runner("gate_is_empty")
        self.assertTrue(m.is_auth_gated_empty(""))                 # empty body
        self.assertTrue(m.is_auth_gated_empty(self.SHELL))         # 404 shell, no chrome
        self.assertFalse(m.is_auth_gated_empty(self.DASH))         # dashboard chrome
        self.assertFalse(m.is_auth_gated_empty(self.LOGIN))        # login form → not empty
        # 404 token but with dashboard chrome → not gated (already logged in)
        self.assertFalse(m.is_auth_gated_empty(self.SHELL + " " + self.DASH))

    class _GatePage(FakePage):
        def __init__(self, url):
            self._url = url

        @property
        def url(self):
            return self._url

    def _run_gate(self, label, sso_force_status, page_text_factory,
                  expect_status, expect_reason):
        m = load_runner("gate_" + label.replace(" ", "_").replace("*", "x"))
        adapter = m.SiteAdapter("A", "https://a.example/console/personal",
                                kind="newapi_profile")

        async def none(*a, **k): return None
        async def false(*a, **k): return False
        async def no_captcha(*a, **k): return None
        async def any_visible_none(*a, **k): return (None, None)

        async def sso(page, force=False, browser=None, allow_linuxdo=True):
            # 与生产签名对齐:站点级禁用 LinuxDO 时由账密兜底(NO_BUTTON)
            if not allow_linuxdo:
                return "NO_BUTTON"
            return sso_force_status if force else None

        old = {name: getattr(m, name) for name in (
            "wait_text_ready", "wait_out_cloudflare", "maybe_sso_if_needed", "page_text",
            "already_done", "wait_out_captcha", "wait_for_any_visible", "captcha_blocking",
            "first_visible",
        )}
        m.wait_text_ready = none
        m.wait_out_cloudflare = none
        m.maybe_sso_if_needed = sso
        m.page_text = page_text_factory
        m.already_done = none
        m.wait_out_captcha = no_captcha
        m.wait_for_any_visible = any_visible_none
        m.captcha_blocking = false
        m.first_visible = any_visible_none
        try:
            page = self._GatePage("https://a.example/console/personal")
            result = asyncio.run(m.legacy_checkin_on_page(page, adapter))
            self.assertEqual(result.status, expect_status,
                             f"{label}: status {result.status}")
            self.assertEqual(result.reason, expect_reason,
                             f"{label}: reason {result.reason}")
        finally:
            for name, value in old.items():
                setattr(m, name, value)

    def _shell_text(self, page, n=1200):
        return self.SHELL

    def _login_text(self, page, n=1200):
        return self.LOGIN

    def test_gate_cloudflare_maps_to_cloudflare(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("cf", "CLOUDFLARE", shell, "FAIL", "cloudflare")

    def test_gate_timeout_maps_to_timeout(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("to", "TIMEOUT", shell, "FAIL", "timeout")

    def test_gate_fail_string_maps_to_auth_required(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("fail", "FAIL:oauth", shell, "FAIL", "auth_required")

    def test_gate_no_button_dead_page_classifies_after_sso_attempt(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("nobtn_dead", "NO_BUTTON", shell, "FAIL", "dead_url")

    def test_gate_none_dead_page_classifies_after_sso_attempt(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("none_dead", None, shell, "FAIL", "dead_url")

    def test_gate_sso_ok_but_route_still_404_is_dead_url(self):
        async def shell(page, n=1200): return self.SHELL
        self._run_gate("ok_dead", "OK", shell, "FAIL", "dead_url")

    def test_gate_no_button_with_login_surface_is_auth_required(self):
        # page shows a real login surface throughout → is_auth_page intercepts
        # at the early 2882 check, still auth_required.
        async def login(page, n=1200): return self.LOGIN
        self._run_gate("nobtn_login", "NO_BUTTON", login, "FAIL", "auth_required")


class CloudflareDetectionTests(unittest.TestCase):
    """is_cloudflare must only fire on real CF/Turnstile challenges, not on a
    benign page-footer mention of Turnstile (verydio's BadAppleAPI page)."""

    def _lc(self, url, text):
        m = load_runner("review_cloudflare")
        return m.is_cloudflare(url, text)

    def test_turnstile_footer_mention_not_blocked(self):
        """verydio home footer 'Turnstile 已启用' contains 'turnstile' but is a
        fully-checked-in page — must NOT be treated as CF-blocked."""
        url = "https://check.verydio.com/"
        text = (
            "深色\nBADAPPLEAPI\nBadAppleAPI 每日签到3-10+\nmango\nLINUX DO 登录"
            " · your_qq_email@example.com\n退出\n当前额度\n196.24\n签到累计获得\n229.00\n"
            "连续签到\n5 天\n今日状态\n未签到\n上次签到：2026-08-11 · +11.00\n"
            "立即签到 刷新额度\n时区 Asia/Shanghai · Cloudflare Workers · Turnstile 已启用"
        )
        self.assertFalse(self._lc(url, text))

    def test_cloudflare_hosted_url_blocked(self):
        self.assertTrue(self._lc("https://challenges.cloudflare.com/cdn-cgi/cf-challenge", ""))

    def test_site_hostname_containing_cloudflare_not_blocked(self):
        """cloudflare.pigeonw.com is the site's own host, not an interstitial."""
        self.assertFalse(self._lc(
            "https://cloudflare.pigeonw.com/#/dashboard",
            "Cloudflare solver\n每日签到\n签到领取\n今日已签到 · 每日 00:00 重置",
        ))

    def test_cf_challenge_platform_path_blocked(self):
        self.assertTrue(self._lc(
            "https://cloudflare.pigeonw.com/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1",
            "",
        ))

    def test_cf_challenge_text_blocked(self):
        self.assertTrue(self._lc("https://a.example/", "cf-challenge"))

    def test_checking_browser_blocked(self):
        self.assertTrue(self._lc("https://a.example/", "Checking your browser before accessing"))

    def test_just_a_moment_blocked(self):
        self.assertTrue(self._lc("https://a.example/", "Verifying you are human. This may take a few seconds. Just a moment…"))

    def test_verify_you_are_human_blocked(self):
        self.assertTrue(self._lc("https://a.example/", "Verify you are human"))

    def test_cn_challenge_text_blocked(self):
        self.assertTrue(self._lc("https://a.example/", "请完成安全验证"))

    def test_turnstile_with_challenge_text_blocked(self):
        # real Turnstile interstitial text: challenge phrase + turnstile
        self.assertTrue(self._lc("https://a.example/", "请完成安全验证 turnstile"))


class TurnstileTokenWaitTests(unittest.TestCase):
    """wait_turnstile_token must block only until [[name=cf-turnstile-response]]
    carries a visible token, and never block sites with no Turnstile widget."""

    def _page_returns(self, seq: list):
        """FakePage whose evaluate returns 'none' first (probe) then walks seq."""
        calls = {"n": 0}

        class P(FakePage):
            async def evaluate(self, expr, *a, **k):
                i = calls["n"]
                calls["n"] += 1
                if i == 0:
                    return "none" if seq[0] == "none" else "pending"
                # real wait loop consumes the rest of seq
                j = calls["n"] - 1
                return seq[j] if j < len(seq) else seq[-1]
        return P, calls

    def test_no_turnstile_returns_true_immediately(self):
        m = load_runner("review_tsw_no")
        P, calls = self._page_returns(["none"])
        self.assertTrue(asyncio.run(m.wait_turnstile_token(P())))
        self.assertLessEqual(calls["n"], 1)

    def test_token_ready_polls_until_value(self):
        m = load_runner("review_tsw_ready")
        # probe → pending, then pending, then ready
        P, _ = self._page_returns(["pending", "pending", "ready"])
        self.assertTrue(asyncio.run(m.wait_turnstile_token(P(), max_s=5)))

    def test_token_never_ready_times_out_false(self):
        m = load_runner("review_tsw_timeout")
        P, _ = self._page_returns(["pending"])
        self.assertFalse(asyncio.run(m.wait_turnstile_token(P(), max_s=0.5)))

    def test_evaluate_raises_returns_true(self):
        """Probe crash (e.g. mid-SPA-redirect) must not block the click —
        callers prefer a wrong-but-fast click over a 12s stall."""
        m = load_runner("review_tsw_throw")

        class P(FakePage):
            async def evaluate(self, expr, *a, **k):
                raise RuntimeError("context destroyed")
        self.assertTrue(asyncio.run(m.wait_turnstile_token(P())))

    def test_probe_checks_layout_not_only_offsetparent(self):
        """Turnstile renders offscreen (offsetParent null) while the hidden input
        still carries a valid token. The probe must also consult element size —
        pinned against a regression to offsetParent-only visibility."""
        m = load_runner("review_tsw_layout")
        probe = m._TURNSTILE_TOKEN_PROBE
        self.assertIn("getBoundingClientRect", probe)
        self.assertIn("offsetParent", probe)
        self.assertIn("r.width > 0 || r.height > 0", probe)


class _CtaLocator:
    """One matched element: visibility, href, text, and click recording so a
    test can prove the runner did NOT force-click a link."""

    def __init__(self, visible=True, href=None, sink=None, sel="", text=""):
        self.first = self
        self._visible = visible
        self._href = href
        self._sink = sink
        self._sel = sel
        self._text = text

    async def is_visible(self, **kwargs):
        return self._visible

    async def get_attribute(self, name):
        return self._href if name == "href" else None

    async def inner_text(self):
        return self._text

    async def click(self, **kwargs):
        if self._sink is not None:
            self._sink.append(self._sel)
        return None

    async def evaluate(self, *a, **k):
        return None

    async def count(self):
        return 1

    def nth(self, index):
        return self if index == 0 else _CtaLocator(False, None, self._sink, self._sel)


class _CtaMatches:
    """Playwright-like query result exposing count()/nth()."""

    def __init__(self, items):
        self._items = list(items)
        self.first = self._items[0] if self._items else _CtaLocator(False)

    async def count(self):
        return len(self._items)

    def nth(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return _CtaLocator(False)


class _CtaPage:
    """Fake page: `matches` maps selector -> [(visible, href, text), ...]."""

    def __init__(self, url, matches=None):
        self.url = url
        self.clicks: list[str] = []
        self._matches = matches or {}

    async def evaluate(self, *a, **k):
        return ""

    def locator(self, sel):
        items = [
            _CtaLocator(vis, href, self.clicks, sel, text)
            for (vis, href, text) in self._matches.get(sel, [])
        ]
        return _CtaMatches(items)


class LinuxdoCtaSelectionTests(unittest.TestCase):
    """2026-10-22 regression: LINUXDO_SELECTORS' bare link matchers
    (a:has-text("Linux DO"/"LinuxDO"/"Linux.do")) also matched LINUX DO's own
    chrome — the authorize page nav brand (href="/") and footer (href to
    linux.do) — plus account dashboard links. force-clicking those navigated
    away from the OAuth confirm onto https://connect.linux.do/ (the account
    detail/stats page), so 「允许」 was never clicked. Logs held 22 such
    nav-brand hits and 14 tabs stranded on connect.linux.do/."""

    def test_destination_rules(self):
        m = load_runner("cta_dest_rules")
        ok = m._linuxdo_cta_destination_ok
        auth_base = "https://connect.linux.do/oauth2/authorize?client_id=x"
        # LINUX DO's own chrome / account pages are never a CTA target
        self.assertFalse(ok("/", auth_base))
        self.assertFalse(ok("https://linux.do", auth_base))
        self.assertFalse(ok("https://connect.linux.do/", "https://site.example/login"))
        self.assertFalse(ok("https://connect.linux.do/dash/email", "https://site.example/login"))
        self.assertFalse(ok("https://linux.do/u/mangoqwq", "https://site.example/login"))
        # real OAuth initiators (site-relative or the authorize endpoint) are fine
        self.assertTrue(ok("/api/oauth/linuxdo", "https://site.example/login"))
        self.assertTrue(ok("https://connect.linux.do/oauth2/authorize?client_id=x",
                           "https://site.example/login"))
        # handler-only anchors cannot be resolved and stay clickable
        self.assertTrue(ok("#", "https://site.example/login"))
        self.assertTrue(ok("", "https://site.example/login"))
        self.assertTrue(ok("javascript:void(0)", "https://site.example/login"))

    def test_skips_linuxdo_chrome_and_dashboard_links(self):
        m = load_runner("cta_skip_chrome")
        auth = "https://connect.linux.do/oauth2/authorize?client_id=x"
        cases = [
            (auth, "/"),                                  # nav brand on authorize page
            (auth, "https://linux.do"),                   # footer on authorize page
            (auth, "https://connect.linux.do/"),          # dashboard (absolute)
            ("https://site.example/login", "https://connect.linux.do/"),  # dashboard from site
            ("https://site.example/login", "https://linux.do/u/mangoqwq"),  # profile
        ]
        for url, href in cases:
            page = _CtaPage(url, {'a:has-text("Linux DO")': [(True, href, "LINUX DO")]})
            used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
            self.assertIsNone(used, (url, href))
            self.assertEqual(page.clicks, [], (url, href))

    def test_clicks_origin_oauth_link(self):
        m = load_runner("cta_click_origin")
        page = _CtaPage(
            "https://site.example/login",
            {'a:has-text("Linux DO")': [(True, "/api/oauth/linuxdo", "Linux DO")]},
        )
        used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
        self.assertEqual(used, 'a:has-text("Linux DO")')
        self.assertEqual(page.clicks, ['a:has-text("Linux DO")'])

    def test_bare_cta_allowed_on_login_page_without_login_word(self):
        """On a login surface a bare-token anchor IS the SSO entry even when its
        destination names neither oauth nor login (e.g. /linuxdo). Gating on
        intent there would turn a working site into NO_BUTTON."""
        m = load_runner("cta_bare_login_page")
        page = _CtaPage(
            "https://site.example/login",
            {'a:has-text("LinuxDO")': [(True, "/linuxdo", "LinuxDO")]},
        )
        used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
        self.assertEqual(used, 'a:has-text("LinuxDO")')
        self.assertEqual(page.clicks, ['a:has-text("LinuxDO")'])

    def test_never_scans_cta_on_linuxdo_host(self):
        """Structural guard: even a handler-href bare-token anchor on a
        linux.do page is chrome, never an origin CTA — the login-page
        exemption must not be able to reopen the original misclick."""
        m = load_runner("cta_linuxdo_structural")
        for url in ("https://connect.linux.do/",
                    "https://connect.linux.do/oauth2/authorize?client_id=x",
                    "https://linux.do/u/someone"):
            page = _CtaPage(
                url,
                {'a:has-text("LinuxDO")': [(True, "#", "LinuxDO")],
                 'button:has-text("LinuxDO")': [(True, "", "LinuxDO")]},
            )
            self.assertFalse(asyncio.run(m.has_linuxdo_cta(page)), url)
            self.assertIsNone(
                asyncio.run(m.click_linuxdo_cta(page, timeout_each=10)), url)
            self.assertEqual(page.clicks, [], url)

    def test_aborts_cta_scan_if_page_navigates_to_linuxdo_mid_scan(self):
        """2026-12-23 mengmaai_win 实证: click_linuxdo_cta 入口检查时仍在 /login，
        扫描 selector 期间页面已跳到 connect.linux.do/oauth2/authorize，旧 base_url
        导致 <a href="/">LINUX DO Connect</a> 命中 "connect" 被误点跳回根路径 /。"""
        m = load_runner("cta_linuxdo_mid_scan_race")

        class _RacyCtaPage(_CtaPage):
            def __init__(self):
                super().__init__(
                    "https://mengmaai.pro/login",
                    {'a:has-text("Linux DO")': [(True, "/", "LINUX DO Connect")]},
                )
                self._locator_calls = 0

            def locator(self, sel):
                self._locator_calls += 1
                if self._locator_calls >= 2:
                    self.url = "https://connect.linux.do/oauth2/authorize?client_id=x"
                return super().locator(sel)

        page = _RacyCtaPage()
        used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
        self.assertIsNone(used)
        self.assertEqual(page.clicks, [])

    def test_login_page_exemption_excludes_site_root_logo(self):
        """The login-page exemption must not turn a brand logo into a CTA: an
        anchor pointing at the site root is chrome even on a login page, and a
        handler-only anchor carries no proof of intent."""
        m = load_runner("cta_login_root_logo")
        page = _CtaPage(
            "https://site.example/login",
            {'a:has-text("LinuxDO")': [
                (True, "/", "LinuxDO"),
                (True, "#", "LinuxDO"),
            ]},
        )
        self.assertFalse(asyncio.run(m.has_linuxdo_cta(page)))
        self.assertIsNone(asyncio.run(m.click_linuxdo_cta(page, timeout_each=10)))
        self.assertEqual(page.clicks, [])

    def test_allows_authorize_destination_link(self):
        m = load_runner("cta_authorize_dest")
        page = _CtaPage(
            "https://site.example/login",
            {'a:has-text("Linux DO")': [
                (True, "https://connect.linux.do/oauth2/authorize?client_id=x", "Linux DO"),
            ]},
        )
        used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
        self.assertEqual(used, 'a:has-text("Linux DO")')

    def test_has_cta_ignores_linuxdo_hosts(self):
        m = load_runner("cta_host_guard")
        # On LINUX DO's own pages the "Linux DO" chrome link must not read as a CTA.
        page = _CtaPage("https://connect.linux.do/",
                        {'a:has-text("Linux DO")': [(True, "/", "LINUX DO Connect")]})
        self.assertFalse(asyncio.run(m.has_linuxdo_cta(page)))
        page2 = _CtaPage("https://connect.linux.do/oauth2/authorize?client_id=x",
                         {'a:has-text("Linux DO")': [(True, "/", "LINUX DO Connect")]})
        self.assertFalse(asyncio.run(m.has_linuxdo_cta(page2)))
        # On the origin site a real login button is still detected.
        page3 = _CtaPage("https://site.example/login",
                         {'button:has-text("使用 LinuxDO 继续")': [
                             (True, None, "使用 LinuxDO 继续"),
                         ]})
        self.assertTrue(asyncio.run(m.has_linuxdo_cta(page3)))

    def test_skips_site_nav_link_with_bare_text(self):
        """jianzhile 2026-10-23 live probe: a site nav item "Linux.DO Credit
        兑换" -> /console/linuxdo-credit matched `a:has-text("Linux.do")`. It is
        site-relative, so the LINUX DO host guard alone lets it through; the
        bare-text intent gate must reject it."""
        m = load_runner("cta_nav_link")
        page = _CtaPage(
            "https://jianzhile.vip/console/personal",
            {'a:has-text("Linux.do")': [
                (True, "/console/linuxdo-credit", "Linux.DO Credit 兑换"),
            ]},
        )
        self.assertFalse(asyncio.run(m.has_linuxdo_cta(page)))
        self.assertIsNone(asyncio.run(m.click_linuxdo_cta(page, timeout_each=10)))
        self.assertEqual(page.clicks, [])

    def test_scans_past_chrome_match_to_real_cta(self):
        """A chrome link sorting first in the DOM must not hide a real CTA that
        shares the same bare selector."""
        m = load_runner("cta_multi_match")
        sel = 'a:has-text("Linux DO")'
        page = _CtaPage(
            "https://site.example/login",
            {sel: [
                (True, "https://connect.linux.do/", "LINUX DO"),   # chrome, first in DOM
                (True, "/api/oauth/linuxdo", "Linux DO"),          # real CTA
            ]},
        )
        used = asyncio.run(m.click_linuxdo_cta(page, timeout_each=10))
        self.assertEqual(used, sel)
        self.assertEqual(page.clicks, [sel])

    def test_try_linuxdo_sso_skips_origin_cta_on_authorize_page(self):
        """When a site hard-redirects to the authorize UI, try_linuxdo_sso must
        not hunt for (or click) an origin CTA — that is how the nav brand used
        to steal the flow."""
        m = load_runner("sso_authorize_guard")
        auth = "https://connect.linux.do/oauth2/authorize?client_id=x"

        class P:
            url = auth

            async def evaluate(self, *a, **k):
                return None

        async def fake_page_url(page):
            return auth

        async def _run():
            with mock.patch.object(m, "wait_out_cloudflare", mock.AsyncMock(return_value=None)), \
                 mock.patch.object(m, "page_url", fake_page_url), \
                 mock.patch.object(m, "page_cdp_target_id", mock.AsyncMock(return_value="t")), \
                 mock.patch.object(m, "sso_target_snapshot", lambda *a, **k: []), \
                 mock.patch.object(m, "register_sso_popup_tracker",
                                   lambda *a, **k: {"events": 0}), \
                 mock.patch.object(m, "click_linuxdo_cta", mock.AsyncMock()) as cta, \
                 mock.patch.object(m, "SSO_TIMEOUT_S", 0.0), \
                 mock.patch.object(m, "MIN_DWELL_AFTER_SSO_CLICK_S", 0.0):
                res = await m.try_linuxdo_sso(P(), origin_host="", browser=None)
                return res, cta

        res, cta = asyncio.run(_run())
        self.assertEqual(res, "TIMEOUT")
        cta.assert_not_called()

    def test_maybe_sso_approves_directly_on_authorize_page(self):
        """Landing on the authorize page means approve, never re-enter SSO."""
        m = load_runner("maybe_sso_authorize_guard")
        auth = "https://connect.linux.do/oauth2/authorize?client_id=x"

        class P:
            url = auth

            async def evaluate(self, *a, **k):
                return None

        async def _run():
            with mock.patch.object(m, "page_url", mock.AsyncMock(return_value=auth)), \
                 mock.patch.object(m, "_approve_linuxdo_authorize",
                                   mock.AsyncMock(return_value='a:has-text("允许")')), \
                 mock.patch.object(m, "has_linuxdo_cta", mock.AsyncMock()) as hc:
                res = await m.maybe_sso_if_needed(P())
                return res, hc

        res, hc = asyncio.run(_run())
        self.assertEqual(res, "OK")
        hc.assert_not_called()


class DailyCheckinRegressionTests(unittest.TestCase):
    """Regressions for cngov/huaibao/runanytime/supxh check-in fixes (2026-12-17)."""

    def test_wait_for_any_visible_dismisses_late_dialog_and_extends_on_loading_banner(self):
        from types import SimpleNamespace
        from checkin_runner import confirm, dom_helpers

        state = {"dismissed": False, "first_calls": 0}

        class FakeDlgLocator:
            def __init__(self, count_fn):
                self._count_fn = count_fn

            async def count(self):
                return self._count_fn()

        class FakePage:
            url = "https://cngov.cc.cd/profile"

            def __init__(self, count_fn):
                self._count_fn = count_fn

            def locator(self, sel):
                return FakeDlgLocator(self._count_fn)

        # Case 1: late [role="dialog"] appears, poll_cta dismisses it, button becomes visible.
        page1 = FakePage(lambda: 0 if state["dismissed"] else 1)

        async def fake_dismiss(page, stage=""):
            if stage == "poll_cta":
                state["dismissed"] = True
                return 1
            return 0

        async def fake_first_visible_1(page, selectors, **kw):
            return ("SIGN_BTN", "btn") if state["dismissed"] else (None, None)

        with mock.patch.object(dom_helpers, "dismiss_obstructing_dialogs", side_effect=fake_dismiss) as m_dis, \
             mock.patch.object(confirm, "first_visible", side_effect=fake_first_visible_1), \
             mock.patch.object(confirm, "generic_sign_cta", mock.AsyncMock(return_value=(None, None))), \
             mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="个人中心")), \
             mock.patch.object(confirm, "page_url", mock.AsyncMock(return_value="https://cngov.cc.cd/profile")), \
             mock.patch.object(confirm, "is_cloudflare", return_value=False), \
             mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            loc, sel = asyncio.run(
                confirm.wait_for_any_visible(page1, ["btn"], 2.0, allow_generic_sign_cta=True)
            )
        self.assertEqual((loc, sel), ("SIGN_BTN", "btn"))
        m_dis.assert_awaited_once()

        # Case 2: "正在加载签到状态" active at deadline grants one bounded extension.
        state["first_calls"] = 0
        page2 = FakePage(lambda: 0)

        async def fake_first_visible_2(page, selectors, **kw):
            state["first_calls"] += 1
            return ("READY_BTN", "btn") if state["first_calls"] >= 2 else (None, None)

        clock = SimpleNamespace(monotonic=mock.Mock(side_effect=[0.0, 2.5, 3.0]))
        with mock.patch.object(confirm, "first_visible", side_effect=fake_first_visible_2), \
             mock.patch.object(confirm, "generic_sign_cta", mock.AsyncMock(return_value=(None, None))), \
             mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="每日签到 正在加载签到状态...")), \
             mock.patch.object(confirm, "page_url", mock.AsyncMock(return_value="https://huaibao.top/console/personal")), \
             mock.patch.object(confirm, "is_cloudflare", return_value=False), \
             mock.patch.object(confirm, "time", clock), \
             mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            loc2, sel2 = asyncio.run(
                confirm.wait_for_any_visible(page2, ["btn"], 2.0, allow_generic_sign_cta=True)
            )
        self.assertEqual((loc2, sel2), ("READY_BTN", "btn"))

        # Case 3: stuck "正在加载签到状态" extends once and still exits boundedly.
        clock_stuck = SimpleNamespace(monotonic=mock.Mock(side_effect=[0.0, 2.5, 13.5, 20.0]))
        with mock.patch.object(confirm, "first_visible", mock.AsyncMock(return_value=(None, None))), \
             mock.patch.object(confirm, "generic_sign_cta", mock.AsyncMock(return_value=(None, None))), \
             mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="正在加载签到状态...")), \
             mock.patch.object(confirm, "page_url", mock.AsyncMock(return_value="https://huaibao.top/console/personal")), \
             mock.patch.object(confirm, "is_cloudflare", return_value=False), \
             mock.patch.object(confirm, "time", clock_stuck), \
             mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            loc3, sel3 = asyncio.run(
                confirm.wait_for_any_visible(page2, ["btn"], 2.0, allow_generic_sign_cta=True)
            )
        self.assertIsNone(loc3)
        self.assertIsNone(sel3)

    def test_legacy_checkin_signin_api_settles_transient_401_and_respects_logged_out(self):
        from checkin_runner import engine

        class SimplePage:
            url = "https://free.supxh.xin/dashboard"

            async def goto(self, *a, **kw):
                pass

        adapter = engine.resolve_site("supxh", "https://free.supxh.xin/dashboard")
        common_patches = dict(
            get_account_credential=mock.Mock(return_value=None),
            bypass_chrome_interstitial_if_needed=mock.AsyncMock(),
            wait_text_ready=mock.AsyncMock(return_value=True),
            dismiss_obstructing_dialogs=mock.AsyncMock(return_value=0),
            wait_out_cloudflare=mock.AsyncMock(return_value=None),
            page_text=mock.AsyncMock(return_value="控制台 余额"),
            page_url=mock.AsyncMock(return_value="https://free.supxh.xin/dashboard"),
            classify_page_block=mock.Mock(return_value=None),
            maybe_sso_if_needed=mock.AsyncMock(return_value=None),
            is_auth_page=mock.AsyncMock(return_value=False),
            signin_api_result=mock.Mock(
                return_value=engine.ok_result("OK", adapter="next_ssr", detail="+1000")
            ),
        )

        # Case 1: logged-in SSR shell gets 401 before /api/auth/me finishes -> settle -> OK.
        with mock.patch.multiple(engine, **common_patches), \
             mock.patch.object(engine, "looks_logged_out", return_value=False), \
             mock.patch.object(engine, "is_auth_page_url", return_value=False), \
             mock.patch.object(engine, "try_signin_api", mock.AsyncMock(side_effect=["AUTH", "OK"])) as m_api, \
             mock.patch.object(engine.asyncio, "sleep", mock.AsyncMock()) as m_sleep:
            res = asyncio.run(engine.legacy_checkin_on_page(SimplePage(), adapter))
        self.assertEqual(res.status, "OK")
        self.assertEqual(m_api.await_count, 2)
        m_sleep.assert_awaited_once()

        # Case 2: real logged-out page does NOT settle/retry and fails auth_required immediately.
        with mock.patch.multiple(engine, **common_patches), \
             mock.patch.object(engine, "looks_logged_out", side_effect=[False, True]), \
             mock.patch.object(engine, "is_auth_page_url", return_value=False), \
             mock.patch.object(engine, "try_signin_api", mock.AsyncMock(return_value="AUTH")) as m_api2, \
             mock.patch.object(engine.asyncio, "sleep", mock.AsyncMock()) as m_sleep2:
            res2 = asyncio.run(engine.legacy_checkin_on_page(SimplePage(), adapter))
        self.assertEqual(res2.status, "FAIL")
        self.assertEqual(res2.reason, "auth_required")
        self.assertEqual(m_api2.await_count, 1)
        m_sleep2.assert_not_awaited()

    def test_legacy_checkin_pre_auth_gate_dismisses_late_dialog_before_sso(self):
        from checkin_runner import engine

        class SimplePage:
            url = "https://cngov.cc.cd/profile"

            async def goto(self, *a, **kw):
                pass

        adapter = engine.resolve_site("cngov", "https://cngov.cc.cd/profile")
        state = {"pre_dismissed": False}

        async def fake_dismiss(page, stage=""):
            if stage == "pre_auth_gate":
                state["pre_dismissed"] = True
                return 1
            return 0

        async def fake_wait_vis(page, sels, wait_s, **kw):
            if state["pre_dismissed"]:
                return ("CTA_BTN", 'button:has-text("立即签到")')
            return (None, None)

        m_sso = mock.AsyncMock(return_value=None)
        m_click = mock.AsyncMock(
            return_value=engine.ok_result("OK", adapter=adapter.kind, detail="signed")
        )
        with mock.patch.object(engine, "get_account_credential", return_value=None), \
             mock.patch.object(engine, "bypass_chrome_interstitial_if_needed", mock.AsyncMock()), \
             mock.patch.object(engine, "wait_text_ready", mock.AsyncMock(return_value=True)), \
             mock.patch.object(engine, "dismiss_obstructing_dialogs", side_effect=fake_dismiss), \
             mock.patch.object(engine, "wait_out_cloudflare", mock.AsyncMock(return_value=None)), \
             mock.patch.object(engine, "page_text", mock.AsyncMock(return_value="")), \
             mock.patch.object(engine, "page_url", mock.AsyncMock(return_value="https://cngov.cc.cd/profile")), \
             mock.patch.object(engine, "classify_page_block", return_value=None), \
             mock.patch.object(engine, "maybe_sso_if_needed", m_sso), \
             mock.patch.object(engine, "is_auth_page", mock.AsyncMock(return_value=False)), \
             mock.patch.object(engine, "looks_logged_out", return_value=False), \
             mock.patch.object(engine, "wait_for_any_visible", side_effect=fake_wait_vis), \
             mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")), \
             mock.patch.object(engine, "wait_out_captcha", mock.AsyncMock(return_value=None)), \
             mock.patch.object(engine, "captcha_blocking", mock.AsyncMock(return_value=False)), \
             mock.patch.object(engine, "_click_cta_and_confirm", m_click), \
             mock.patch.object(engine.asyncio, "sleep", mock.AsyncMock()):
            res = asyncio.run(engine.legacy_checkin_on_page(SimplePage(), adapter))
        self.assertEqual(res.status, "OK")
        self.assertEqual(m_sso.await_count, 1)
        m_click.assert_awaited_once()

    def test_runtime_registers_slider_station_and_cron_skips_ai_retry(self):
        from checkin_runner import _runtime, engine
        self.assertIn("checkin_runner.slider_station", _runtime.SUBMODULE_NAMES)
        self.assertFalse(engine.should_run_ai_auto_retry_subprocess("cron", retry_auto_fail=False))
        self.assertFalse(engine.should_run_ai_auto_retry_subprocess("cron", retry_auto_fail=True))
        self.assertFalse(engine.should_run_ai_auto_retry_subprocess("cli", retry_auto_fail=True))
        self.assertTrue(engine.should_run_ai_auto_retry_subprocess("cli", retry_auto_fail=False))
        self.assertTrue(engine.should_run_ai_auto_retry_subprocess("web", retry_auto_fail=False))

    def test_db_runtime_config_overrides_precedence_and_restore(self):
        import inspect
        from checkin_core.store import SystemStore
        from checkin_runner import cdp, confirm, engine, sso

        # Dynamic default-arg checks so sync_symbol takes effect when max_s/timeout omitted
        self.assertIsNone(inspect.signature(sso.wait_out_cloudflare).parameters["max_s"].default)
        self.assertIsNone(inspect.signature(confirm.wait_out_captcha).parameters["max_s"].default)
        self.assertIsNone(inspect.signature(sso.try_github_oauth).parameters["timeout"].default)

        with tempfile.TemporaryDirectory() as td:
            store = SystemStore(Path(td) / "sys.db")
            # Implicit defaults do NOT override runner defaults (SITE_TIMEOUT_S=120)
            args_implicit = engine.parse_cli_args([])
            st, bt, restore = engine.apply_runtime_config_overrides(store, args_implicit)
            try:
                self.assertEqual(st, engine.SITE_TIMEOUT_S)
                self.assertEqual(bt, engine.BATCH_TIMEOUT_S)
            finally:
                restore()

            # Explicit DB values override implicit CLI defaults and sync submodules
            store.set_configs({
                "site_timeout_s": "140",
                "batch_timeout_s": "3600",
                "sso_timeout_s": "55",
                "cf_wait_s": "95",
                "captcha_wait_s": "65",
                "connect_retries": "5",
            })
            orig_cf = sso.CF_WAIT_S
            orig_retries = cdp.CONNECT_RETRIES
            args_implicit2 = engine.parse_cli_args([])
            st2, bt2, restore2 = engine.apply_runtime_config_overrides(store, args_implicit2)
            try:
                self.assertEqual(st2, 140.0)
                self.assertEqual(bt2, 3600.0)
                self.assertEqual(sso.CF_WAIT_S, 95.0)
                self.assertEqual(confirm.CAPTCHA_WAIT_S, 65.0)
                self.assertEqual(sso.SSO_TIMEOUT_S, 55.0)
                self.assertEqual(cdp.CONNECT_RETRIES, 5)

                # Explicit CLI flags beat DB values
                args_cli = engine.parse_cli_args(["--site-timeout", "200", "--batch-timeout", "1800"])
                st3, bt3, restore3 = engine.apply_runtime_config_overrides(store, args_cli)
                try:
                    self.assertEqual(st3, 200.0)
                    self.assertEqual(bt3, 1800.0)
                finally:
                    restore3()
            finally:
                restore2()
            self.assertEqual(sso.CF_WAIT_S, orig_cf)
            self.assertEqual(cdp.CONNECT_RETRIES, orig_retries)

    def test_daily_reward_pool_exhausted_never_triggers_today_weak_false_positive(self):
        from checkin_runner import confirm

        exhausted_samples = [
            "今日签到奖励已领取完，请第二天早上 8 点再来",
            "每日签到\n今日签到奖励已领取完，请第二天早上 8 点再来\n奖励已领完\n$500\n今日已发放（已领完）\n共 $500",
            "Today's check-in rewards have all been claimed. Please come back tomorrow at 08:00",
        ]
        for txt in exhausted_samples:
            self.assertFalse(confirm.is_valid_checkin_confirm(txt), txt)
            self.assertEqual(confirm.confirm_signal(txt), "", txt)
            blk = confirm.classify_page_block(txt, "https://gy.linuxdo.si/profile")
            self.assertIsNotNone(blk, txt)
            self.assertEqual(blk[0], "daily_quota_exhausted", txt)

        # Genuine personal check-in remains valid even if daily pool caption also appears later
        genuine_done = "每日签到\n已签到\n今天 +$2.85\n今日签到奖励已领取完，请第二天早上 8 点再来"
        self.assertTrue(confirm.is_valid_checkin_confirm(genuine_done))
        self.assertIsNone(confirm.classify_page_block(genuine_done, "https://gy.linuxdo.si/profile"))

    def test_qingniaocoding_calendar_legend_never_triggers_today_weak_false_positive(self):
        from checkin_runner import confirm

        qingniao_unsigned = (
            "每日签到\n立即签到\n2026 年 12 月\n日\n一\n二\n三\n四\n五\n六\n"
            "1\n+$0.9155\n15\n+$1.04\n16\n17\n18\n"
            "每日额度 $1 ~ $1.1\n已签到\n今天\n\n签到额度当天 24 点前有效\n\n累计签到\n28 天"
        )
        self.assertFalse(confirm.is_valid_checkin_confirm(qingniao_unsigned))
        self.assertEqual(confirm.confirm_signal(qingniao_unsigned), "")

        for variant in (
            "每日签到\n● 已签到\n● 今天\n点击日历日期",
            "每日签到\n已签到\n未签到\n今日\n说明",
            "每日签到\n今天\n已签到\n累计签到 3 天",
        ):
            self.assertFalse(confirm.is_valid_checkin_confirm(variant), variant)
            self.assertEqual(confirm.confirm_signal(variant), "", variant)

        # Genuine checked-in card (with reward on the 今天 line) and toast still confirm
        self.assertTrue(confirm.is_valid_checkin_confirm("每日签到\n已签到\n今天 +$2.85\n累计签到\n12 天"))
        self.assertTrue(confirm.is_valid_checkin_confirm("签到成功！获得 $1.04"))

    def test_strong_patterns_reject_daily_exhausted_variants(self):
        from checkin_runner import confirm

        for exhausted in (
            "今日已领取完",
            "今日已领取完毕，明日再来",
            "今日已领取上限",
            "今日已签到上限",
            "今日已签满",
        ):
            self.assertFalse(confirm.is_valid_checkin_confirm(exhausted), exhausted)
            self.assertEqual(confirm.confirm_signal(exhausted), "", exhausted)

        # Legitimate claimed copy still works (and fengwind bonus-exhausted + base claim toast works)
        self.assertTrue(confirm.is_valid_checkin_confirm("今日已领取 $1.00"))
        self.assertTrue(confirm.is_valid_checkin_confirm("今日加成额度已发完，仍可领取基础额度\n签到成功"))
        self.assertIsNone(confirm.classify_page_block("今日加成额度已发完，仍可领取基础额度", "https://api-welfalre.fengwind.com/"))

    def test_already_done_respects_site_sign_selectors_against_broad_already(self):
        import yaml
        from checkin_runner import confirm
        from checkin_runner.builtin_catalog import _BUILTIN_SITE_ADAPTERS
        from tests._support import make_fake_selector_page

        # arkengine 大转盘 catalog must not include permanent 'text=保底进度' in already_selectors
        data = yaml.safe_load((ROOT / "sites.yaml").read_text(encoding="utf-8"))
        wheel_yaml = next(e for e in data["sites"] if e.get("name") == "arkengine 大转盘")
        self.assertNotIn("text=保底进度", wheel_yaml.get("already") or [])
        wheel_builtin = next(a for a in _BUILTIN_SITE_ADAPTERS if a.name == "arkengine 大转盘")
        self.assertNotIn("text=保底进度", wheel_builtin.already_selectors)

        # Runtime guard: enabled site-specific sign CTA suppresses broad sel:... false ALREADY
        wheel_page = make_fake_selector_page(
            "幸运转盘\n1\n次机会\n转一次\n剩 1 次\n保底进度 · 再转 1 次必得大奖",
            {
                "text=0次机会": dict(count=1, visible=True, disabled=False, label="0次机会"),
                'button:has-text("转一次")': dict(count=1, visible=True, disabled=False, label="转一次\n剩 1 次"),
            },
        )
        self.assertEqual(
            asyncio.run(confirm.already_done(
                wheel_page, ["text=0次机会"], trusted_already=True,
                sign_selectors=['button:has-text("转一次")', 'button:has-text("次机会")'],
            )),
            "",
        )

        cloudstudio_page = make_fake_selector_page(
            "完成任务送机时\n每日签到\n+2\n领取奖励",
            {
                "text=已签到": dict(count=1, visible=True, disabled=False, label="已签到图例"),
                'button:has-text("领取奖励")': dict(count=1, visible=True, disabled=False, label="领取奖励"),
            },
        )
        self.assertEqual(
            asyncio.run(confirm.already_done(
                cloudstudio_page, ["text=已签到"], trusted_already=True,
                sign_selectors=['button:has-text("领取奖励")'],
            )),
            "",
        )

        # Nav/metadata tab labeled "每日签到" must NOT block genuine sel:text=已签到 when CTA is gone
        nav_only_done = make_fake_selector_page(
            "每日签到",
            {
                "text=已签到": dict(count=1, visible=True, disabled=False, label="已签到"),
                'button:has-text("签到")': dict(count=1, visible=True, disabled=False, label="每日签到"),
            },
        )
        self.assertEqual(
            asyncio.run(confirm.already_done(
                nav_only_done, ["text=已签到"], trusted_already=True,
                sign_selectors=['button:has-text("签到")'],
            )),
            "sel:text=已签到",
        )

    def test_abnt_precheck_ignores_calendar_legend_when_cta_present(self):
        from checkin_runner.adapters import oauth_newapi
        from checkin_runner.catalog import resolve_site

        adapter = resolve_site("abnt", "https://aeon.abnt.it/profile")
        fake_page = mock.AsyncMock()
        fake_page.url = "https://aeon.abnt.it/profile"
        fake_page.evaluate = mock.AsyncMock(return_value=None)
        texts = iter([
            "每日签到\n立即签到\n● 已签到\n累计签到 10 天",
            "签到成功 +Epoch 5.0",
        ])

        with mock.patch.object(oauth_newapi, "page_text", side_effect=lambda *a, **k: next(texts, "签到成功 +Epoch 5.0")), \
             mock.patch.object(oauth_newapi, "classify_page_block", return_value=None), \
             mock.patch.object(oauth_newapi, "wait_turnstile_token", new_callable=mock.AsyncMock), \
             mock.patch.object(oauth_newapi, "arm_checkin_response_watcher", new_callable=mock.AsyncMock, return_value=object()), \
             mock.patch.object(oauth_newapi, "disarm_checkin_response_watcher"), \
             mock.patch.object(oauth_newapi, "checkin_response_verdict", return_value=None), \
             mock.patch.object(oauth_newapi, "captcha_blocking", new_callable=mock.AsyncMock, return_value=False), \
             mock.patch.object(oauth_newapi.cf_solver, "awaiting_token", new_callable=mock.AsyncMock, return_value=""), \
             mock.patch.object(oauth_newapi.cf_solver, "note_cta_click", new_callable=mock.AsyncMock), \
             mock.patch.object(oauth_newapi.cf_solver, "settle_if_pending", new_callable=mock.AsyncMock), \
             mock.patch.object(oauth_newapi.asyncio, "sleep", new_callable=mock.AsyncMock), \
             mock.patch.object(oauth_newapi, "click_first_visible", new_callable=mock.AsyncMock, return_value='button:has-text("立即签到")') as mock_click:
            res = asyncio.run(oauth_newapi._abnt_sign_current(fake_page, adapter))
            mock_click.assert_awaited_once()
            self.assertEqual(res.status, "OK")

    def test_done_button_signal_rejects_negation_exhausted_stats_and_legend(self):
        from checkin_runner.confirm import done_button_signal

        for false_pos in (
            "今天还未签到\n已签到 4 天",
            "今天未签到 · 累计已签到 10 天",
            "haven't checked in today",
            "Not checked in today",
            "今日签到奖励已领取完",
            "已签到\n今天",
            "已签到 今天",
        ):
            self.assertEqual(done_button_signal(false_pos, disabled=False), "", false_pos)

        # Genuine done signals remain intact
        self.assertEqual(done_button_signal("每日签到\n已签到\n今天 +¥20", disabled=False), "btn:card:today")
        self.assertEqual(done_button_signal("已签到 今天 +Epoch 12.71", disabled=False), "btn:card:today")
        self.assertEqual(done_button_signal("已签到", disabled=True), "btn:disabled:已签到")
        self.assertEqual(done_button_signal("Checked in today", disabled=False), "btn:card:checkedin")

    def test_is_valid_checkin_confirm_money_today_respects_legend_and_exhausted(self):
        from checkin_runner.confirm import is_valid_checkin_confirm

        for bad in (
            "每日签到\n今日 +10 积分\n签到日历\n● 已签到",
            "每日签到\n今天 +5\n已签到\n今天\n累计签到 3 天",
            "每日签到\n今日 +10 积分\n尚未已签到，请点击",
            "每日签到\n今日 +50\n今日签到奖励已领取完",
            "每日签到\n今日 +10\n已签到 4 天",
        ):
            self.assertFalse(is_valid_checkin_confirm(bad), bad)

        for good in (
            "今天 +¥20 已签到",
            "每日签到\n已签到\n\n今天 +¥20",
            "今日 +$5 今日已签",
        ):
            self.assertTrue(is_valid_checkin_confirm(good), good)

    def test_already_done_suppresses_weak_text_and_exhausted_when_cta_enabled(self):
        from checkin_runner import confirm
        from tests._support import make_fake_selector_page

        # Enabled CTA present alongside unhandled weak text ("今日特惠" + "已签到") or
        # an enabled card/pill containing "今日 累计已签到": MUST NOT return ALREADY.
        page_with_cta = make_fake_selector_page(
            "每日签到\n立即签到\n已签到\n今日特惠",
            {
                'button:has-text("立即签到")': dict(count=1, visible=True, disabled=False, label="立即签到"),
                "text=已签到": dict(count=1, visible=True, disabled=False, label="已签到"),
            },
        )
        self.assertEqual(
            asyncio.run(confirm.already_done(
                page_with_cta, ["text=已签到"], trusted_already=True,
                sign_selectors=['button:has-text("立即签到")'],
            )),
            "",
        )

        # Even with NO CTA found, exhausted/negated matched label in trusted_already must be rejected
        exhausted_page = make_fake_selector_page(
            "今日已领完，明日再来",
            {"text=今日已领": dict(count=1, visible=True, disabled=False, label="今日已领完，明日再来")},
        )
        self.assertEqual(
            asyncio.run(confirm.already_done(
                exhausted_page, ["text=今日已领"], trusted_already=True,
                sign_selectors=['button:has-text("立即领取")'],
            )),
            "",
        )

    def test_postclick_delta_guard_rejects_preexisting_weak_confirm_when_cta_stays_enabled(self):
        from checkin_runner import engine
        from checkin_runner.catalog import resolve_site
        from checkin_core.models import ActionEvidence

        adapter = resolve_site("qingniaocoding", "https://qingniaocoding.space/wallet")
        fake_page = mock.AsyncMock()
        fake_page.url = adapter.url
        fake_btn = FakeLocator()
        static_weak = "每日签到\n立即签到\n已签到\n今日特惠"
        action = ActionEvidence(kind="dom_click", target='button:has-text("立即签到")')

        with mock.patch.object(engine, "wait_turnstile_token", new_callable=mock.AsyncMock, return_value=True), \
             mock.patch.object(engine.cf_solver, "note_cta_click", new_callable=mock.AsyncMock), \
             mock.patch.object(engine, "dismiss_obstructing_dialogs", new_callable=mock.AsyncMock), \
             mock.patch.object(engine, "maybe_select_fengwind_validity", new_callable=mock.AsyncMock), \
             mock.patch.object(engine, "wait_cta_ready_if_disabled", new_callable=mock.AsyncMock, return_value=""), \
             mock.patch.object(engine, "arm_checkin_response_watcher", new_callable=mock.AsyncMock, return_value=object()), \
             mock.patch.object(engine, "disarm_checkin_response_watcher"), \
             mock.patch.object(engine, "checkin_response_verdict", return_value=None), \
             mock.patch.object(engine, "handle_post_click_dialogs_if_needed", new_callable=mock.AsyncMock), \
             mock.patch.object(engine, "_postclick_blocked", new_callable=mock.AsyncMock, return_value=False), \
             mock.patch.object(engine, "captcha_blocking", new_callable=mock.AsyncMock, return_value=False), \
             mock.patch.object(engine, "classify_page_block", return_value=None), \
             mock.patch.object(engine, "_enabled_sign_cta_visible", new_callable=mock.AsyncMock, return_value=True), \
             mock.patch.object(engine, "already_done", new_callable=mock.AsyncMock, return_value=""), \
             mock.patch.object(engine, "wait_text_ready", new_callable=mock.AsyncMock), \
             mock.patch.object(engine, "wait_for_any_visible", new_callable=mock.AsyncMock, return_value=(None, None)), \
             mock.patch.object(engine, "page_text", new_callable=mock.AsyncMock, return_value=static_weak), \
             mock.patch.object(engine, "page_url", new_callable=mock.AsyncMock, return_value=adapter.url), \
             mock.patch.object(engine.asyncio, "sleep", new_callable=mock.AsyncMock):
            res = asyncio.run(engine._click_cta_and_confirm(
                fake_page, fake_btn, 'button:has-text("立即签到")', adapter, action, attempt=1,
            ))
            self.assertNotEqual(res.status, "OK")
            self.assertFalse(res.ok)

    def test_extract_reward_from_text_ignores_timezone_utc_gmt(self):
        from checkin_runner.confirm import _extract_reward_from_text

        self.assertEqual(
            _extract_reward_from_text("今日已签到\n5. 时区固定为北京时间（UTC+8）。"),
            "",
        )
        self.assertEqual(
            _extract_reward_from_text("今日已签到\nGMT+8 00:00 重置\n签到成功 +¥0.50"),
            "+¥0.50",
        )

    def test_adapters_uniform_done_guards(self):
        from checkin_runner.adapters import direct_api, oauth_newapi, slider_captcha, spin_and_web
        from checkin_runner.catalog import resolve_site

        # direct_api.try_signin_api must not treat '今日已签满' / '签名已过期' / '未签到' as ALREADY
        class ApiPage:
            def __init__(self, body_txt):
                self.body_txt = body_txt
            async def evaluate(self, js, cfg=None):
                return {"status": 400, "text": self.body_txt, "success": False}

        adp = resolve_site("anyrouter", "https://anyrouter.top")
        adp = type(adp)(**{**adp.__dict__, "signin_api": "/api/user/sign_in", "signin_api_uid_header": False})
        for msg in ("今日已签满，请明日再来", "请求签名已过期", "用户尚未签到"):
            self.assertEqual(asyncio.run(direct_api.try_signin_api(ApiPage(msg), adp)), "NO_GRANT", msg)
        self.assertEqual(asyncio.run(direct_api.try_signin_api(ApiPage("今日已签到"), adp)), "ALREADY")

        # oauth_newapi mzlone/ark717/abnt helper must reject bare '已签到' alongside live CTA or stats/exhausted copy
        self.assertFalse(oauth_newapi._has_done_indicator_with_cta_guard("每日签到\n立即签到\n● 已签到", ("今日已签到", "今日已签", "已经签到", "已签到")))
        self.assertFalse(oauth_newapi._has_done_indicator_with_cta_guard("签到+1\n已签到 4 天", ("今日已签到", "已签到", "签到成功"), cta_tokens=("立即签到", "签到+")))
        self.assertTrue(oauth_newapi._has_done_indicator_with_cta_guard("用户已签到", ("今日已签到", "今日已签", "已经签到", "已签到")))

        # slider_captcha.mulink helper must reject 今日已领完 / 今日已领取上限
        self.assertFalse(slider_captcha._mulink_done_text_matched("额度池\n今日已领完\n明天再来"))
        self.assertTrue(slider_captcha._mulink_done_text_matched("额度池\n今日已领取 1 次"))

        # spin_and_web.sub2api helper must reject exhausted badges/buttons
        self.assertFalse(spin_and_web._sub2api_done_state("今日已领取完", "签到领取", disabled=True))
        self.assertTrue(spin_and_web._sub2api_done_state("今日已签到", "已领取", disabled=True))





if __name__ == "__main__":
    unittest.main(verbosity=2)
