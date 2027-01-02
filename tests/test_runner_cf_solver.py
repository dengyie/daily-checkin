"""Cloudflare / Turnstile 求解器（checkin_runner.cf_solver）及其流程接线。

零网络：打码站用 ``_http_json`` 桩，页面用可弱引用的 double。断言重点是对外
契约——主→备只在传输层故障转移、同出口 proxy 的透传、Turnstile token 经回调
喂入应用、cf_clearance 的「必须配 proxy」与 UA 对齐、以及配额闸 / 熔断。
JS 挂钩本身在真实浏览器里跑（e2e，无浏览器则跳过）。
自建流程（cross / darkforger）的接线与每轮生命周期（重置 / 汇总）也在这里。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import inspect
import itertools
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from unittest import mock

import pytest

from checkin_runner import cdp
from checkin_runner import cf_solver
from checkin_runner import config as cfg
from checkin_runner import confirm, dom_helpers, engine, sso
from checkin_runner.adapters import spin_and_web

_KEY = {"CAPTCHA_RUN_KEY": "sk-test-station"}
_SITEKEY = "0x4AAAAAAAexample"
_URL = "https://site.example/profile"
_PRIMARY = "http://10.144.144.9:8077/v1/solve"
_STANDBY = "http://10.144.144.1:8077/v1/solve"


@contextlib.contextmanager
def solver_env(**knobs):
    """启用白鸽通道（打码站 key + 旋钮），退出时还原并清空本轮状态。"""
    cf_solver.reset_run_state()
    attrs = {
        "CF_SOLVER_ENABLED": True,
        "CF_SOLVER_BASES": ("http://10.144.144.9:8077", "http://10.144.144.1:8077"),
        "CF_SOLVER_PROXY": "",
        "CF_SOLVER_TIMEOUT_S": 5.0,
        "CF_SOLVER_PASSIVE_WAIT_S": 6.0,
        "CF_SOLVER_MAX_CALLS": 40,
        "CF_SOLVER_REJECT_BREAKER": 3,
        # 自铸默认关：既有用例测的是付费站路径；自铸用例显式打开（TestSelfMint）。
        "CF_SELF_MINT_ENABLED": False,
        "CF_SELF_MINT_BUDGET_S": 1.0,
        "CF_SELF_MINT_SETTLE_S": 0.0,
        "CF_SELF_MINT_BREAKER": 3,
        "CF_SELF_MINT_MAX_CALLS": 12,
        # 自铸计划默认走内置默认、不回报：既有用例不能碰真打码站；线上 plan / 上报用例显式打开
        # （TestSelfMintPlan）并打桩 _http_get_json / _http_post_json。
        "CF_SELF_MINT_PLAN": "local",
        "CF_SELF_MINT_PLAN_TIMEOUT_S": 3.0,
        "CF_SELF_MINT_REPORT": False,
        "CF_SELF_MINT_ALLOW_RAW_HTML": False,
        **knobs,
    }
    _MINT_BROWSER.opened_reset()
    _CLOSED_TABS.clear()
    global _CLEARANCE_COOKIES

    def _no_clearance(urls):
        return []  # 每个用例的 profile 里默认没有 cf_clearance

    _CLEARANCE_COOKIES = _no_clearance
    with mock.patch.dict(os.environ, _KEY), mock.patch.multiple(cfg, **attrs), \
            mock.patch.object(cf_solver, "_mint_browser", _fake_mint_browser), \
            mock.patch.object(cf_solver, "_patchright_factory", lambda: _fake_mint_browser), \
            mock.patch.object(cf_solver, "_open_mint_page", _fake_open_mint_page), \
            mock.patch.object(cf_solver, "_close_mint_tab", _fake_close_mint_tab):
        with contextlib.redirect_stdout(io.StringIO()):
            yield


@contextlib.contextmanager
def station(responses):
    """桩掉打码站 HTTP：``responses`` 按调用顺序消费（最后一个重复用）。"""
    calls: list[tuple[str, dict]] = []

    def fake_http_json(url, payload, timeout):
        calls.append((url, payload))
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    with mock.patch.object(cf_solver, "_http_json", fake_http_json):
        yield calls


def ok_body(**data):
    return 200, {"code": 0, "msg": "ok", "data": {"result": "success", **data}}


def fail_body(kind, *, retryable=True, code=1001, status=200, msg="failed"):
    return status, {"code": code, "msg": msg, "error": msg,
                    "data": {"kind": kind, "retryable": retryable}}


class _HookPage:
    """Page double：evaluate 按 JS 常量身份分发，记录 init script / 回填参数。"""

    def __init__(self, *, widgets=None, dom=None, status_sitekey="", deliver=None, url=_URL,
                 receiver=None, loading=None):
        self.url = url
        self.state = {"hooked": bool(widgets), "widgets": widgets or []}
        self.dom = dom or {"sitekey": "", "action": "", "cdata": "", "traces": 0}
        self.status_sitekey = status_sitekey
        self.deliver = {"via": "callback", "seq": 1} if deliver is None else deliver
        self.receiver = {"inputs": 0, "dataCallback": False} if receiver is None else receiver
        self.delivered: list = []
        self.delivered_args: list = []
        self.init_scripts: list = []
        self.front = False
        # api.js 加载状态（TURNSTILE_LOADING_JS）与挂钩已记录的 render 次数
        self.loading = loading if loading is not None else {"api": False, "hasApi": False}
        self.hook_seq = len(self.state["widgets"])
        self.context = self

    async def evaluate(self, js, arg=None):
        if js is cf_solver.TURNSTILE_STATE_JS:
            return self.state
        if js is cf_solver.TURNSTILE_DOM_PROBE_JS:
            return self.dom
        if js is cf_solver._STATUS_SITEKEY_JS:
            return self.status_sitekey
        if js is cf_solver.TURNSTILE_RECEIVER_JS:
            return self.receiver
        if js is cf_solver.TURNSTILE_LOADING_JS:
            return self.loading
        if js is cf_solver._HOOK_SEQ_JS:
            return self.hook_seq
        if js is cf_solver.TURNSTILE_DELIVER_JS:
            # 参数是 [token, seq]（只喂求解时选定的 widget）或裸 token
            self.delivered_args.append(arg)
            self.delivered.append(arg[0] if isinstance(arg, list) else arg)
            return self.deliver
        if js is cf_solver.TURNSTILE_HOOK_JS:
            return "installed" if not self.init_scripts else "already"
        raise AssertionError(f"unexpected evaluate: {js[:40]!r}")

    async def add_init_script(self, js):
        self.init_scripts.append(js)

    async def bring_to_front(self):
        self.front = True


def _widget(seq=1, **patch):
    return {"seq": seq, "sitekey": _SITEKEY, "action": "checkin", "cdata": "",
            "hasCallback": True, "visible": True, **patch}


class TestEnabled(unittest.TestCase):
    def test_station_disabled_without_station_key_but_chain_stays_active(self):
        """没有打码站 key：付费站关、自铸（默认开）仍让链路 active；两样都关才是 disabled。"""
        cf_solver.reset_run_state()
        env = {k: v for k, v in _KEY.items()}
        env["CAPTCHA_RUN_KEY"] = ""
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cf_solver.enabled())
            self.assertTrue(cf_solver.self_mint_enabled())
            self.assertTrue(cf_solver.active())
            page = _HookPage(widgets=[_widget()])
            with mock.patch.object(cfg, "CF_SELF_MINT_ENABLED", False):
                self.assertFalse(cf_solver.active())
                outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="test"))
                self.assertFalse(asyncio.run(cf_solver.arm_turnstile_hook(_HookPage())))
        self.assertEqual((outcome.status, outcome.detail), ("skipped", "disabled"))

    def test_enabled_flag_off_forces_disable(self):
        with solver_env(CF_SOLVER_ENABLED=False, CF_SELF_MINT_ENABLED=True):
            self.assertFalse(cf_solver.enabled())
            self.assertFalse(cf_solver.self_mint_enabled())
            self.assertFalse(cf_solver.active())
            self.assertFalse(asyncio.run(cf_solver.arm_turnstile_hook(_HookPage())))

    def test_enabled_with_station_key(self):
        with solver_env():
            self.assertTrue(cf_solver.enabled())


class TestStationClient(unittest.TestCase):
    def test_turnstile_targets_latest_visible_widget(self):
        page = _HookPage(
            widgets=[_widget(seq=1, sitekey="0x4AAAAAAAold", visible=False), _widget(seq=2)],
            deliver={"via": "callback", "seq": 2},
        )
        page.url = f"{_URL}?tab=1#top"
        with solver_env(), station([ok_body(token="0.tok", userAgent="UA solver")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual((outcome.via, outcome.seq), ("callback", 2))
        # 最新可见的 widget 为准；action 透传；页面 URL 去掉查询串 / hash；
        # 调用方预算透传给打码站（runner 等多久，站里就只等多久）
        ((url, payload),) = calls
        self.assertEqual(url, _PRIMARY)
        self.assertEqual(payload, {"type": "turnstile", "url": _URL, "sitekey": _SITEKEY,
                                   "action": "checkin", "timeout": 5})
        self.assertEqual(page.delivered, ["0.tok"])
        # 备注进结果 detail；本轮计数与待裁决标记
        self.assertIn("turnstile[post_click] solved", cf_solver.detail_suffix(page))
        self.assertEqual(cf_solver.run_stats()["solved"], 1)
        asyncio.run(cf_solver.settle_if_pending(page, ok=True))
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)

    def test_sitekey_falls_back_to_dom_then_api_status(self):
        dom_page = _HookPage(dom={"sitekey": _SITEKEY, "action": "", "cdata": "", "traces": 1},
                             receiver={"inputs": 1, "dataCallback": True},
                             deliver={"via": "data-callback", "seq": None})
        status_page = _HookPage(status_sitekey=_SITEKEY,
                                dom={"sitekey": "", "action": "", "cdata": "", "traces": 2})
        with solver_env(), station([ok_body(token="t1"), ok_body(token="t2")]) as calls:
            dom_outcome = asyncio.run(cf_solver.solve_page_turnstile(dom_page, stage="pre_click"))
            status_outcome = asyncio.run(cf_solver.solve_page_turnstile(status_page, stage="pre_click"))
        self.assertTrue(dom_outcome.ok, dom_outcome.detail)
        self.assertEqual(calls[0][1]["sitekey"], _SITEKEY)
        self.assertNotIn("action", calls[0][1])
        # 显式渲染但回调没抓到（只能从 /api/status 兜底拿 sitekey）：token 进不了应用，
        # 不解、不花额度，也不占本页的尝试次数；原因进备注供排查
        self.assertEqual((status_outcome.status, len(calls)), ("skipped", 1))
        self.assertIn("before its callback could be captured", status_outcome.detail)
        self.assertIn("cf-solver", cf_solver.detail_suffix(status_page))

    def test_implicit_widget_without_any_token_receiver_is_not_solved(self):
        """隐式渲染但 api.js 还没落隐藏 input、也没有 data-callback：不解（解了送不进去）。"""
        page = _HookPage(dom={"sitekey": _SITEKEY, "action": "", "cdata": "", "traces": 1})
        with solver_env(), station([ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="pre_click"))
        self.assertEqual((outcome.status, calls), ("skipped", []))
        self.assertIn("no turnstile callback/input", outcome.detail)

    def test_no_widget_or_sitekey_skips_without_station_call(self):
        page = _HookPage(dom={"sitekey": "", "action": "", "cdata": "", "traces": 0})
        with solver_env(), station([ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(outcome.status, "skipped")
        self.assertEqual(calls, [])

    def test_non_http_page_is_skipped(self):
        page = _HookPage(widgets=[_widget()], url="chrome-error://chromewebdata/")
        with solver_env(), station([ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(outcome.status, "skipped")
        self.assertEqual(calls, [])

    def test_proxy_is_passed_through_when_configured(self):
        page = _HookPage(widgets=[_widget()])
        proxy = "http://u:p@proxy.example:8080"
        with solver_env(CF_SOLVER_PROXY=proxy), station([ok_body(token="t")]) as calls:
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(calls[0][1]["proxy"], proxy)

    def test_transport_error_fails_over_to_standby(self):
        down = cf_solver.CFSolverError("station unreachable", kind="network")
        with solver_env(), station([down, ok_body(token="t")]) as calls:
            data = asyncio.run(cf_solver.solve("turnstile", _URL, sitekey=_SITEKEY))
        self.assertEqual([c[0] for c in calls], [_PRIMARY, _STANDBY])
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertEqual(data["_base"], "http://10.144.144.1:8077")

    def test_socket_timeout_becomes_transport_error_and_fails_over(self):
        """真 ``_http_json`` 路径：主站 socket 超时 → network 类错误 → 备站接手。"""

        class _Resp:
            status = 200

            def read(self):
                return json.dumps({"code": 0, "msg": "ok", "data": {"token": "t"}}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _Opener:
            def open(self, request, timeout):
                if request.full_url.startswith("http://10.144.144.9:8077/"):
                    raise TimeoutError("timed out")
                return _Resp()

        page = _HookPage(widgets=[_widget()])
        opener = mock.patch.object(cf_solver.urllib.request, "build_opener", lambda *h: _Opener())
        with opener, solver_env():
            with self.assertRaises(cf_solver.CFSolverError) as ctx:
                cf_solver._http_json(_PRIMARY, {"type": "turnstile"}, 1.0)
            self.assertEqual(ctx.exception.kind, "network")
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertIn("10.144.144.1:8077", outcome.detail)  # 备站接手

    def test_busy_503_fails_over_to_standby(self):
        with solver_env(), station([fail_body("solver_busy", status=503, code=1004),
                                    ok_body(token="t")]) as calls:
            data = asyncio.run(cf_solver.solve("turnstile", _URL, sitekey=_SITEKEY))
        self.assertEqual(len(calls), 2)
        self.assertEqual(data["token"], "t")

    def test_401_does_not_fail_over(self):
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([fail_body("unauthorized", retryable=False, status=401, code=401),
                                    ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(len(calls), 1)
        self.assertEqual((outcome.status, outcome.retryable), ("failed", False))
        self.assertIn("unauthorized", outcome.detail)

    def test_business_failure_does_not_fail_over(self):
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([fail_body("pigeonw_unsolvable", msg="ERROR_PROXY_REQUIRED: x"),
                                    ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(len(calls), 1)
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertIn("ERROR_PROXY_REQUIRED", outcome.detail)
        # 失败的尝试不留下待裁决标记
        asyncio.run(cf_solver.settle_if_pending(page, ok=False))
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)

    def test_missing_station_key_is_config_error(self):
        with solver_env(), station([]) as calls, mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            with self.assertRaises(cf_solver.CFSolverError) as ctx:
                cf_solver._solve_sync("turnstile", _URL, sitekey=_SITEKEY, timeout_s=1.0)
        self.assertEqual(ctx.exception.kind, "config")
        self.assertEqual(calls, [])

    def test_solver_timeout_is_reported_as_failure(self):
        """打码站调用挂死：外层 wait_for 超时必须落成 failed，不打断签到流程。"""
        page = _HookPage(widgets=[_widget()])
        with solver_env(), \
                mock.patch.object(cf_solver, "solve", mock.AsyncMock(side_effect=asyncio.TimeoutError())):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertIn("timeout", outcome.detail)

    def test_http_json_sends_bearer_key_and_direct_opener(self):
        seen = {}

        class _Resp:
            status = 200

            def read(self):
                return json.dumps({"code": 0, "msg": "ok", "data": {"token": "raw"}}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _Opener:
            def open(self, request, timeout):
                seen["auth"] = request.get_header("Authorization")
                seen["body"] = json.loads(request.data)
                seen["timeout"] = timeout
                return _Resp()

        def fake_build_opener(*handlers):
            seen["proxy_handler"] = handlers[0]
            return _Opener()

        with mock.patch.dict(os.environ, _KEY), \
                mock.patch.object(cf_solver.urllib.request, "build_opener", fake_build_opener):
            status, body = cf_solver._http_json("http://station/v1/solve", {"type": "turnstile"}, 7.0)
        self.assertEqual((status, body["data"]["token"]), (200, "raw"))
        self.assertEqual(seen["auth"], "Bearer sk-test-station")
        self.assertEqual(seen["body"], {"type": "turnstile"})
        self.assertEqual(seen["timeout"], 7.0)
        # 系统代理 / Clash 7897 会吃掉 mesh 网段：必须显式空 ProxyHandler 直连
        self.assertIsInstance(seen["proxy_handler"], cf_solver.urllib.request.ProxyHandler)
        self.assertEqual(seen["proxy_handler"].proxies, {})

    def test_station_base_override_from_env(self):
        cf_solver.reset_run_state()
        env = dict(_KEY, CF_SOLVER_BASE="http://10.144.144.1:8077/,")
        with mock.patch.dict(os.environ, env):
            knobs = cfg._cf_solver_knobs()
        self.assertEqual(knobs["CF_SOLVER_BASES"], ("http://10.144.144.1:8077",))
        with mock.patch.dict(os.environ, {k: v for k, v in env.items() if k != "CF_SOLVER_BASE"} | {
            "CAPTCHA_RUN_BASE": "http://10.144.144.9:8077",
        }):
            self.assertEqual(cfg._cf_solver_knobs()["CF_SOLVER_BASES"], ("http://10.144.144.9:8077",))


class TestStationRedirectBoundary(unittest.TestCase):
    """重定向信任边界：打码站 key 只跟同 origin（scheme+主机+端口）的 3xx 走，其余拒绝跟随。"""

    def _followed(self, old, new):
        request = urllib.request.Request(old)
        handler = cf_solver._SameHostRedirect()
        return handler.redirect_request(request, None, 302, "Found", {}, new) is not None

    def test_same_origin_redirect_is_followed(self):
        self.assertTrue(self._followed("http://10.144.144.9:8077/v1/solve", "http://10.144.144.9:8077/v1/solve2"))
        self.assertTrue(self._followed("https://a.example/x", "https://a.example:443/x"))  # 显式 443 = 默认端口
        self.assertTrue(self._followed("https://A.example/x", "https://a.example/x"))  # 主机大小写不敏感

    def test_cross_host_redirect_is_rejected(self):
        self.assertFalse(self._followed("https://a.example/x", "https://b.example/x"))
        self.assertFalse(self._followed("https://a.example/x", "https://a.example.evil/x"))
        self.assertFalse(self._followed("http://10.144.144.9:8077/v1/solve", "http://10.144.144.1:8077/v1/solve"))

    def test_https_downgrade_redirect_is_rejected(self):
        # https→http：Authorization 会进明文，拒绝跟随（key 不落地）
        self.assertFalse(self._followed("https://a.example/x", "http://a.example/x"))

    def test_same_scheme_port_change_redirect_is_rejected(self):
        # 同 scheme 换端口：key 会进同一台主机上的另一个服务，拒绝跟随
        self.assertFalse(self._followed("http://a.example:8077/x", "http://a.example:9999/x"))
        self.assertFalse(self._followed("https://a.example/x", "https://a.example:8443/x"))
        self.assertFalse(self._followed("http://a.example/x", "http://a.example:8080/x"))

    def test_http_to_https_upgrade_is_rejected(self):
        # 升级也跨 origin：base 应直接配置最终 TLS 地址，不携 key 跟随到另一个服务
        self.assertFalse(self._followed("http://a.example:8077/x", "https://a.example/x"))

    def test_unparseable_port_redirect_is_rejected(self):
        self.assertFalse(self._followed("https://a.example/x", "https://a.example:notaport/x"))


class TestQuotaGuards(unittest.TestCase):
    def test_per_page_attempt_cap(self):
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([ok_body(token="t")]) as calls:
            for _ in range(cf_solver.MAX_ATTEMPTS_PER_PAGE):
                asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                asyncio.run(cf_solver.settle_if_pending(page, ok=True))
            third = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(len(calls), cf_solver.MAX_ATTEMPTS_PER_PAGE)
        self.assertIn("already attempted", third.detail)

    def test_call_budget_exhausted(self):
        with solver_env(CF_SOLVER_MAX_CALLS=1), station([ok_body(token="t")]) as calls:
            asyncio.run(cf_solver.solve_page_turnstile(_HookPage(widgets=[_widget()]), stage="post_click"))
            page = _HookPage(widgets=[_widget()])
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(len(calls), 1)
        self.assertIn("call budget", outcome.detail)

    def test_breaker_opens_after_consecutive_rejections(self):
        with solver_env(), station([ok_body(token="t")]) as calls:
            for _ in range(3):
                page = _HookPage(widgets=[_widget()])
                asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            stats = cf_solver.run_stats()
            self.assertEqual((stats["rejects"], stats["calls"]), (3, 3))
            self.assertIn("CF_SOLVER_PROXY", stats["breaker_reason"])
            fourth = asyncio.run(cf_solver.solve_page_turnstile(
                _HookPage(widgets=[_widget()]), stage="post_click"))
        self.assertEqual(len(calls), 3)
        self.assertIn("breaker open", fourth.detail)

    def test_accepted_token_resets_consecutive_rejects(self):
        with solver_env(), station([ok_body(token="t")]):
            for _ in range(2):
                page = _HookPage(widgets=[_widget()])
                asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            page = _HookPage(widgets=[_widget()])
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=True))
            for _ in range(2):
                page = _HookPage(widgets=[_widget()])
                asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
        self.assertEqual(cf_solver.run_stats()["rejects"], 4)
        self.assertEqual(cf_solver.run_stats()["breaker_reason"], "")

    def test_token_without_page_receiver_is_not_counted_as_solved(self):
        page = _HookPage(widgets=[_widget()], deliver={"via": "none", "seq": None})
        with solver_env(), station([ok_body(token="t")]):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=False))
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertEqual(cf_solver.run_stats()["solved"], 0)
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)

    def test_hook_widget_without_callback_is_delivered_and_targets_that_seq(self):
        """挂钩记录到的 widget 没带回调（应用靠 getResponse / 隐藏 input 取 token）也照解；
        回填只喂求解时选定的那个 widget（seq 透传给回填脚本）。"""
        page = _HookPage(
            widgets=[_widget(seq=1, sitekey="0x4AAAAAAAold"),
                     _widget(seq=2, sitekey="0x4AAAAAAAnew", hasCallback=False, visible=True)],
            deliver={"via": "getResponse", "seq": 2},
        )
        with solver_env(), station([ok_body(token="t")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(calls[0][1]["sitekey"], "0x4AAAAAAAnew")
        self.assertEqual(page.delivered_args, [["t", 2]])
        self.assertIn("via getResponse", outcome.detail)

    def test_re_rendered_after_delivered_seq(self):
        page = _HookPage(widgets=[_widget(seq=1)])
        with solver_env(), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(asyncio.run(cf_solver.turnstile_re_rendered_after(page, 1)))
            page.state["widgets"].append(_widget(seq=2))
            self.assertTrue(asyncio.run(cf_solver.turnstile_re_rendered_after(page, 1)))
            self.assertFalse(asyncio.run(cf_solver.turnstile_re_rendered_after(page, None)))

    def test_reset_run_state_clears_everything(self):
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([ok_body(token="t")]):
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            self.assertTrue(cf_solver.notes_for(page))
        cf_solver.reset_run_state()
        self.assertEqual(cf_solver.run_stats(),
                         {"calls": 0, "solved": 0, "rejects": 0, "breaker_reason": "",
                          "self_calls": 0, "self_ok": 0, "self_breaker_reason": "",
                          "plan_remote": 0, "plan_local": 0})
        self.assertEqual(cf_solver.notes_for(page), [])


class _MintMouse:
    """鼠标 double：记录按下 / 松开时的位置；只把落在 checkbox 区域内的松开算作一次点击
    （``_mint_click`` 会先在空白处点一下做 user activation，那一下不算）。"""

    def __init__(self, box):
        self.box = box
        self.pos = None
        self.ups: list = []
        self.downs = 0

    async def move(self, x, y, steps=1):
        self.pos = (x, y)

    async def down(self):
        self.downs += 1

    async def up(self):
        self.ups.append(self.pos)

    @property
    def clicks(self) -> list:
        bx, by = float(self.box["x"]), float(self.box["y"])
        return [p for p in self.ups if p and bx + 14 <= p[0] <= bx + 30 and by + 24 <= p[1] <= by + 40]


class _MintPage:
    """自铸标签页 double：token 立即出现 / 点 N 次后出现 / 永不出现；记录生命周期。"""

    def __init__(self, *, token_now="", token_after_clicks=None, box=None, raise_on=None,
                 token_during_settle=False):
        self.box = {"x": 40, "y": 40, "w": 300, "h": 65} if box is None else box
        self.mouse = _MintMouse(self.box)
        self.token_now = token_now
        self.token_after_clicks = token_after_clicks
        self.token_during_settle = token_during_settle  # iframe 出现后才给 token（非交互 widget）
        self.raise_on = raise_on or {}
        self.routes: list = []
        self.gotos: list = []
        self.closed = False
        self.front = False

    async def route(self, url, handler):
        if "route" in self.raise_on:
            raise self.raise_on["route"]
        self.routes.append((url, handler))

    async def goto(self, url, **kwargs):
        if "goto" in self.raise_on:
            raise self.raise_on["goto"]
        self.gotos.append(url)

    async def bring_to_front(self):
        self.front = True

    def _token(self):
        if self.token_now:
            return self.token_now
        if self.token_after_clicks is not None and len(self.mouse.clicks) >= self.token_after_clicks:
            return "minted-token"
        return ""

    async def input_value(self, selector, timeout=None):
        assert "cf-turnstile-response" in selector
        return self._token()

    async def query_selector_all(self, selector):
        assert selector == "iframe"
        return []  # 让 iframe 查找落到 JS shadow-root 遍历那条路

    async def evaluate(self, js, arg=None):
        if js is cf_solver._SELF_MINT_TOKEN_JS:
            return self._token()
        if js is cf_solver._SELF_MINT_IFRAME_JS:
            return self.box
        raise AssertionError(f"unexpected mint evaluate: {js[:40]!r}")

    async def close(self):
        if "close" in self.raise_on:
            raise self.raise_on["close"]
        self.closed = True


_LATEST_MINT = None


_LATEST_MINT = None


class _MintContext:
    def __init__(self):
        self.opened = 0

    async def new_page(self):
        self.opened += 1
        return _LATEST_MINT

    async def cookies(self, urls=None):
        # 整页质询自铸靠它读 profile 里的 cf_clearance；由 _CLEARANCE_COOKIES 按用例脚本化
        return list(_CLEARANCE_COOKIES(urls))


_CLEARANCE_COOKIES = lambda urls: []  # noqa: E731 - solver_env 每次重置


class _MintBrowser:
    """自铸专用 patchright 连接的 browser double（cf_solver._mint_browser 的桩返回它）。"""

    def __init__(self):
        self.contexts = [_MintContext()]
        self.closed = False

    def is_connected(self):
        return not self.closed

    def opened_reset(self):
        self.contexts[0].opened = 0

    async def close(self):
        self.closed = True


_MINT_BROWSER = _MintBrowser()
_CLOSED_TABS: list = []


async def _fake_mint_browser():
    return _MINT_BROWSER


async def _fake_open_mint_page(browser):
    """_open_mint_page 桩：模拟 /json/new → 按 target id 附着，返回 (标签页, target id)。"""
    _MINT_BROWSER.contexts[0].opened += 1
    return _LATEST_MINT, f"tab-{_MINT_BROWSER.contexts[0].opened}"


async def _fake_close_mint_tab(tab_id):
    _CLOSED_TABS.append(tab_id)


def _mint_page(mint, **widget_kw):
    """登记本次要开的自铸标签页（_open_mint_page 桩会开它），返回站点页 double。"""
    global _LATEST_MINT
    _LATEST_MINT = mint
    return _HookPage(widgets=[_widget(**widget_kw)])


class TestSelfMint(unittest.TestCase):
    """自铸：被动之后、付费站之前，在签到浏览器自己的新标签页里铸 token。"""

    def test_token_is_minted_and_delivered_without_station_key(self):
        mint = _MintPage(token_after_clicks=2)
        page = _mint_page(mint)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_BUDGET_S=4.5), \
                station([ok_body(token="paid")]) as calls, \
                mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}), \
                mock.patch.object(cf_solver, "_SELF_MINT_CLICK_INTERVAL_S", 0.0):
            self.assertFalse(cf_solver.enabled())
            self.assertTrue(cf_solver.active())
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=True))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(page.delivered_args, [["minted-token", 1]])
        self.assertEqual(len(mint.mouse.clicks), 2)
        self.assertEqual(mint.mouse.downs, 4)  # 每次：空白处一次 user activation + checkbox 一次
        self.assertEqual(calls, [])  # 没碰付费站
        stats = cf_solver.run_stats()
        self.assertEqual((stats["self_calls"], stats["self_ok"], stats["calls"]), (1, 1, 0))
        # 合成页挂在站点 origin 的根路径上；点在 iframe 左上角 checkbox 处（约 +22,+32）
        self.assertEqual(mint.gotos, ["https://site.example/"])
        self.assertEqual(mint.routes[0][0], "https://site.example/")
        x, y = mint.mouse.clicks[0]
        self.assertTrue(58 <= x <= 66 and 68 <= y <= 76, (x, y))
        self.assertTrue(mint.front)
        self.assertTrue(mint.closed)  # 标签页必关
        self.assertEqual(_CLOSED_TABS, ["tab-1"])  # 且按 target id 兜底关闭
        self.assertTrue(page.front)  # 铸完把站点页拉回前台
        self.assertIn("via callback (self-mint, 2 clicks [plan local])", outcome.detail)
        self.assertEqual(len(cf_solver.notes_for(page)), 1)  # 成功只记一条，不重复
        # 没打码站 key 也有 plan 来源计数：内置默认
        self.assertEqual((cf_solver.run_stats()["plan_remote"], cf_solver.run_stats()["plan_local"]), (0, 1))

    def test_synthetic_html_carries_escaped_sitekey_action_cdata(self):
        mint = _MintPage(token_now="t")
        page = _mint_page(mint, sitekey='0x4"A<&', action='ch"eck', cdata="c<d")
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]):
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        # 直接调用 route handler 拿合成页
        captured = {}

        class _R:
            async def fulfill(self, **kw):
                captured.update(kw)
        asyncio.run(mint.routes[0][1](_R()))
        html = captured["body"]
        self.assertEqual(captured["status"], 200)
        self.assertIn('data-sitekey="0x4&quot;A&lt;&amp;"', html)
        self.assertIn('data-action="ch&quot;eck"', html)
        self.assertIn('data-cdata="c&lt;d"', html)
        self.assertNotIn("__SITEKEY__", html)

    def test_invisible_widget_token_needs_no_click(self):
        mint = _MintPage(token_now="invisible-token")
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="pre_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(mint.mouse.clicks, [])
        self.assertIn("(self-mint, invisible [plan local])", outcome.detail)
        self.assertEqual(calls, [])

    def test_failure_falls_back_to_station_and_counts_charged_time(self):
        mint = _MintPage()
        page = _mint_page(mint)
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=True))
            charged = cf_solver.charged_seconds(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertEqual(page.delivered, ["paid"])
        self.assertIn("self-mint failed: no token in 1s", outcome.detail)
        self.assertTrue(mint.closed)
        self.assertGreaterEqual(charged, 1.0)  # 自铸耗时从站点 wall clock 里剔除
        stats = cf_solver.run_stats()
        self.assertEqual((stats["self_calls"], stats["self_ok"], stats["calls"]), (1, 0, 1))
        self.assertEqual(stats["self_breaker_reason"], "")

    def test_exception_in_mint_never_propagates_and_closes_tab(self):
        mint = _MintPage(raise_on={"goto": RuntimeError("target crashed")})
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertTrue(mint.closed)
        self.assertIn("mint error (RuntimeError", outcome.detail)

    def test_without_station_key_failed_mint_is_failed_not_skipped(self):
        mint = _MintPage()
        with solver_env(CF_SELF_MINT_ENABLED=True), \
                mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
            self.assertTrue(cf_solver.self_mint_enabled())
            self.assertFalse(cf_solver.enabled())
            self.assertTrue(cf_solver.active())
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertIn("station disabled", outcome.detail)
        self.assertTrue(mint.closed)

    def test_self_mint_breaker_skips_minting_and_goes_straight_to_station(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_BREAKER=2), station([ok_body(token="paid")]):
            for _ in range(2):
                asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
            self.assertIn("2 consecutive self-mint failures", cf_solver.run_stats()["self_breaker_reason"])
            opened = _MINT_BROWSER.contexts[0].opened
            mint = _MintPage(token_after_clicks=1)
            page = _mint_page(mint)
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, opened)  # 熔断后不再开标签页
        self.assertEqual(page.delivered, ["paid"])
        self.assertIn("self-mint skipped: self-mint breaker open", outcome.detail)
        self.assertEqual(_CLOSED_TABS, ["tab-1", "tab-2"])  # 前两次各开各关，第三次没开

    def test_self_mint_success_resets_its_consecutive_failures(self):
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]):
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
            self.assertEqual(cf_solver._RUN.consecutive_self_failures, 2)
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            self.assertEqual(cf_solver._RUN.consecutive_self_failures, 0)
            self.assertEqual(cf_solver.run_stats()["self_breaker_reason"], "")

    def test_station_breaker_does_not_block_self_mint(self):
        # 付费站熔断打开（站端超时两连）后，自铸仍应得到机会
        with solver_env(CF_SELF_MINT_ENABLED=True), station([fail_body("pigeonw_timeout")]) as calls:
            for _ in range(2):
                asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
            self.assertTrue(cf_solver._RUN.breaker_reason)
            n = len(calls)
            page = _mint_page(_MintPage(token_now="self-made"))
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), n)  # 付费站被熔断，一次都没再调
        self.assertEqual(page.delivered, ["self-made"])

    def test_both_blocked_returns_station_skip_without_probing(self):
        page = _HookPage(widgets=[_widget()])
        page.evaluate = None  # 若仍去探测页面，这里会炸
        with solver_env(CF_SELF_MINT_ENABLED=True):
            cf_solver._RUN.breaker_reason = "3 consecutive solved tokens rejected (or never confirmed) by sites"
            cf_solver._RUN.reject_breaker = True
            cf_solver._RUN.self_breaker_reason = "3 consecutive self-mint failures"
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(outcome.status, "skipped")
        self.assertIn("breaker open", outcome.detail)
        self.assertIn("breaker open", cf_solver.notes_for(page)[0])

    def test_site_reject_breaker_also_blocks_self_mint(self):
        # 自铸喂进去的 token 连续被站点拒收 → 拒收熔断 → 后续连自铸也不做（问题不在出口/价格）
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls:
            for _ in range(3):
                page = _mint_page(_MintPage(token_now="t"))
                asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            self.assertTrue(cf_solver._RUN.reject_breaker)
            self.assertEqual(len(calls), 0)
            opened = _MINT_BROWSER.contexts[0].opened
            page = _mint_page(_MintPage(token_now="t"))
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertEqual(outcome.status, "skipped")
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, opened)
        self.assertIn("rejected", outcome.detail)

    def test_station_reject_breaker_does_not_block_self_mint(self):
        # 2027-01-03 CapGate Proxyless 异 IP 拒收：连续 3 次付费站 token 被拒只熔断付费站，
        # 不连坐真实浏览器同出口的 self-mint；若后续 self-mint 本身连续 3 次被拒仍会熔断。
        # CF_SELF_MINT_BREAKER 调高以隔离「无 token 熔断」，专测「付费站拒收熔断」不连坐 self-mint
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_BREAKER=10), station([ok_body(token="paid")]) as calls:
            for _ in range(3):
                page = _mint_page(_MintPage())  # self-mint 无 token → 落付费站
                out = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                self.assertTrue(out.ok)
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            self.assertEqual(len(calls), 3)
            self.assertTrue(cf_solver._RUN.breaker_reason)
            self.assertFalse(cf_solver._RUN.reject_breaker)
            self.assertEqual(cf_solver._admit_self_mint(), "")
            # 付费站已熔断，但 self-mint 照常顶上
            n_paid = len(calls)
            for _ in range(3):
                page = _mint_page(_MintPage(token_now="self-ok"))
                out = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
                self.assertTrue(out.ok, out.detail)
                self.assertEqual(len(calls), n_paid)
                asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            # self-mint 本身也连败 3 次后才会封掉 self-mint
            self.assertTrue(cf_solver._RUN.reject_breaker)
            self.assertTrue(cf_solver._RUN.self_breaker_reason)
            blocked = asyncio.run(cf_solver.solve_page_turnstile(
                _mint_page(_MintPage(token_now="self-ok")), stage="post_click"))
            self.assertEqual(blocked.status, "skipped")
            self.assertIn("rejected", blocked.detail)

    def test_self_mint_respects_run_call_cap(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_MAX_CALLS=1), station([ok_body(token="paid")]):
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
            opened = _MINT_BROWSER.contexts[0].opened
            mint = _MintPage(token_now="t")
            page = _mint_page(mint)
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(opened, 1)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, opened)
        self.assertEqual(page.delivered, ["paid"])
        self.assertIn("self-mint call budget exhausted", outcome.detail)

    def test_lazy_modal_path_needs_no_proxy_when_self_mint_on(self):
        with solver_env(CF_SELF_MINT_ENABLED=True), mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            self.assertTrue(cf_solver.lazy_modal_enabled())
        with solver_env(CF_SELF_MINT_ENABLED=False), mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            self.assertFalse(cf_solver.lazy_modal_enabled())
            self.assertFalse(cf_solver.active())
        with solver_env(CF_SELF_MINT_ENABLED=False, CF_SOLVER_PROXY="http://p:1"):
            self.assertTrue(cf_solver.lazy_modal_enabled())  # 旧路径：站 key + 同出口代理

    def test_missing_patchright_is_unavailable_and_not_counted_toward_breaker(self):
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls, \
                mock.patch.object(cf_solver, "_patchright_factory", lambda: None):
            self.assertFalse(cf_solver.self_mint_available())
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)  # 直接走付费站
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, 0)
        self.assertEqual(cf_solver._RUN.consecutive_self_failures, 0)
        self.assertEqual(cf_solver.run_stats()["self_calls"], 0)
        self.assertIn("self-mint unavailable (patchright not installed)", outcome.detail)

    def test_mint_driver_error_falls_back_to_station(self):
        async def boom():
            raise RuntimeError("cdp connect failed")
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls, \
                mock.patch.object(cf_solver, "_mint_browser", boom):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertIn("mint driver error (RuntimeError", outcome.detail)

    def test_mint_browser_starts_driver_once_and_connects_to_runner_cdp(self):
        """真正走建连路径：factory() → .start() → chromium.connect_over_cdp(CDP_HTTP)；二次调用复用。"""
        import types

        class _Ctx:
            def __init__(self, pw): self._pw = pw
            async def start(self): return self._pw

        class _Pw:
            def __init__(self, browser):
                self.chromium = types.SimpleNamespace(
                    connect_over_cdp=mock.AsyncMock(return_value=browser))
            async def stop(self): pass

        browser = _MintBrowser()
        pw = _Pw(browser)
        # _patchright_factory() 返回的是 async_playwright 这样的函数：调用它得到上下文管理器
        async_playwright_like = mock.Mock(return_value=_Ctx(pw))
        def factory():
            return async_playwright_like
        cf_solver.reset_run_state()
        cf_solver._MINT_PW, cf_solver._MINT_BROWSER = None, None
        try:
            with mock.patch.object(cf_solver, "_patchright_factory", factory), \
                    mock.patch.object(cdp, "CDP_HTTP", "http://127.0.0.1:9222"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(asyncio.run(cf_solver._mint_browser()), browser)
                self.assertIs(asyncio.run(cf_solver._mint_browser()), browser)
            async_playwright_like.assert_called_once()
            pw.chromium.connect_over_cdp.assert_awaited_once()
            self.assertEqual(pw.chromium.connect_over_cdp.await_args.args[0], "http://127.0.0.1:9222")
            # 连接断了（Chrome 重启）→ 重连
            browser.closed = True
            fresh = _MintBrowser()
            pw.chromium.connect_over_cdp.return_value = fresh
            with mock.patch.object(cf_solver, "_patchright_factory", factory), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(asyncio.run(cf_solver._mint_browser()), fresh)
            self.assertEqual(pw.chromium.connect_over_cdp.await_count, 2)
        finally:
            cf_solver._MINT_PW, cf_solver._MINT_BROWSER = None, None

    def test_tab_is_closed_by_target_id_even_when_page_close_raises(self):
        mint = _MintPage(token_now="t", raise_on={"close": RuntimeError("Target closed")})
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)  # 拿到 token 不受收尾影响
        self.assertFalse(mint.closed)
        self.assertEqual(_CLOSED_TABS, ["tab-1"])  # /json/close/{id} 兜底

    def test_open_failure_closes_tab_and_falls_back_to_station(self):
        async def no_attach(browser):
            _CLOSED_TABS.append("tab-x")
            raise RuntimeError(cf_solver._SELF_MINT_NO_TAB)
        with solver_env(CF_SELF_MINT_ENABLED=True), station([ok_body(token="paid")]) as calls, \
                mock.patch.object(cf_solver, "_open_mint_page", no_attach):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertIn("mint error (RuntimeError: mint tab not attached", outcome.detail)

    def test_token_during_settle_is_returned_without_clicking(self):
        # iframe 可见后才出 token（非交互 widget）：settle 轮询里就该返回，不等满、不点击
        mint = _MintPage(token_during_settle=True)
        mint._token = lambda: "settled-token" if mint.front else ""
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_SETTLE_S=2.0), station([ok_body(token="paid")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(mint.mouse.clicks, [])
        self.assertEqual(calls, [])
        self.assertIn("(self-mint, invisible [plan local])", outcome.detail)

    def test_connect_failure_resets_driver_so_next_attempt_rebuilds_it(self):
        import types

        class _Ctx:
            def __init__(self, pw): self._pw = pw
            async def start(self): return self._pw

        class _Pw:
            def __init__(self):
                self.chromium = types.SimpleNamespace(connect_over_cdp=mock.AsyncMock(side_effect=RuntimeError("handshake timeout")))
                self.stopped = 0
            async def stop(self): self.stopped += 1

        pw = _Pw()
        async_playwright_like = mock.Mock(return_value=_Ctx(pw))
        def factory():
            return async_playwright_like
        cf_solver._MINT_PW, cf_solver._MINT_BROWSER = None, None
        try:
            with mock.patch.object(cf_solver, "_patchright_factory", factory), \
                    mock.patch.object(cdp, "CDP_HTTP", "http://127.0.0.1:9222"), \
                    mock.patch.object(cdp, "wake_suspended_cdp_tabs", lambda *a, **k: 0), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaises(RuntimeError):
                asyncio.run(cf_solver._mint_browser())
            self.assertIsNone(cf_solver._MINT_PW)  # 连接失败连驱动一起重置
            self.assertIsNone(cf_solver._MINT_BROWSER)
            self.assertEqual(pw.stopped, 1)
            self.assertEqual(async_playwright_like.call_count, 1)
        finally:
            cf_solver._MINT_PW, cf_solver._MINT_BROWSER = None, None

    def test_shutdown_stops_driver_without_touching_station(self):
        pw = mock.AsyncMock()
        browser = _MintBrowser()
        cf_solver._MINT_PW, cf_solver._MINT_BROWSER = pw, browser
        try:
            asyncio.run(cf_solver.self_mint_shutdown())
        finally:
            cf_solver._MINT_PW, cf_solver._MINT_BROWSER = None, None
        self.assertTrue(browser.closed)
        pw.stop.assert_awaited_once()

    def test_close_tab_treats_404_as_already_closed_and_logs_other_failures(self):
        import urllib.error
        cases = [
            ("404", urllib.error.HTTPError("u", 404, "Not Found", {}, None), ""),  # page.close() 已关，常态静默
            ("500", urllib.error.HTTPError("u", 500, "oops", {}, None),
             "  ! self-mint tab tab-abc1… close via /json/close failed (HTTP 500)\n"),
            ("oserr", OSError("connection refused"),
             "  ! self-mint tab tab-abc1… close via /json/close failed (OSError)\n"),
        ]
        for label, raised, expected in cases:
            with self.subTest(label), \
                    mock.patch.object(cdp, "http_call", mock.Mock(side_effect=raised)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                asyncio.run(cf_solver._close_mint_tab("tab-abc12345"))
            self.assertEqual(out.getvalue(), expected)
        with mock.patch.object(cdp, "http_call", mock.Mock(return_value="Target is closing")) as call, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(cf_solver._close_mint_tab("tab-abc12345"))
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(call.call_args.args[:2], ("GET", f"{cdp.CDP_HTTP}/json/close/tab-abc12345"))
        call.reset_mock()
        asyncio.run(cf_solver._close_mint_tab(""))  # 无 tab id 直接返回，不碰 CDP
        call.assert_not_called()

    def test_open_mint_page_cancellation_closes_the_tab(self):
        # 外层 wait_for 掐掉 _open_mint_page（取消也是退出路径之一）时，刚开出的铸币标签页
        # 必须按 target id 收掉——tab_id 没交到调用方手里也不能丢。
        # solver_env 会把 _open_mint_page 换成桩：进 with 前抓真实现来测。
        real_open_mint_page = cf_solver._open_mint_page

        async def slow_find(browser, tab_id):
            await asyncio.sleep(30)

        async def go():
            task = asyncio.create_task(real_open_mint_page(_MINT_BROWSER))
            await asyncio.sleep(0.05)  # 让它先拿到 tab id、挂进 find_temp_page
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with solver_env(), mock.patch.object(cdp, "silent_open_tab", mock.AsyncMock(return_value="tab-cancel-1")), \
                mock.patch.object(cdp, "find_temp_page", slow_find):
            asyncio.run(go())
        self.assertEqual(_CLOSED_TABS, ["tab-cancel-1"])

    def test_open_mint_page_missing_attach_closes_the_tab_and_raises(self):
        # find_temp_page 返回 None（附着不上）：RuntimeError 之余标签页也要收掉
        real_open_mint_page = cf_solver._open_mint_page

        async def no_page(browser, tab_id):
            return None

        with solver_env(), mock.patch.object(cdp, "silent_open_tab", mock.AsyncMock(return_value="tab-gone")), \
                mock.patch.object(cdp, "find_temp_page", no_page):
            with self.assertRaises(RuntimeError):
                asyncio.run(real_open_mint_page(_MINT_BROWSER))
        self.assertEqual(_CLOSED_TABS, ["tab-gone"])


# ── 自铸计划线上下发：runner 侧薄执行器 ──────────────────────────────────────


@contextlib.contextmanager
def plan_station(responses):
    """桩掉 GET /v1/turnstile/mint-plan：``responses`` 按调用顺序消费（最后一个重复用）。"""
    calls: list[str] = []

    def fake_get(url, timeout):
        calls.append(url)
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    with mock.patch.object(cf_solver, "_http_get_json", fake_get):
        yield calls


@contextlib.contextmanager
def report_station(responses=None):
    """桩掉 POST /v1/turnstile/mint-report，记录上报 body。"""
    posts: list[dict] = []
    responses = list(responses or [(202, {})])

    def fake_post(url, payload, timeout):
        posts.append({"url": url, **payload})
        item = responses[min(len(posts) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    with mock.patch.object(cf_solver, "_http_post_json", fake_post):
        yield posts


def remote_plan_data(**patch):
    """站端 mint-plan 的 ``data``（校验前原样）。嵌套 dict 按字段覆盖。"""
    data = {
        "version": 1, "enabled": True, "mint_url": "https://site.example/", "template": "implicit",
        "widget": {"sitekey": _SITEKEY, "action": "checkin", "cData": "", "pageData": "",
                   **cf_solver._PLAN_WIDGET_DEFAULTS},
        "exec": {"budget_s": 5.0, "settle_s": 0.0, "click_interval_s": 2.0, "max_clicks": 5,
                 "render_wait_frac": 0.7},
        "order": ["self_mint", "station"], "ttl_s": 3600, "source": "observed",
    }
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    return data


def cf_plan_data(**patch):
    """站端 mint-plan 对整页质询的 ``data``：同 origin（mailhub），其余按 patch 覆盖。"""
    return remote_plan_data(mint_url="https://mailhub.pigeonw.com/", **patch)


def plan_response(data):
    return 200, {"code": 0, "msg": "ok", "data": data}


def _run_with_reports(page, stage="post_click"):
    """跑一次求解并在同一事件循环里把在途上报送完（asyncio.run 退出会取消未完成任务）。"""
    async def go():
        outcome = await cf_solver.solve_page_turnstile(page, stage=stage)
        await cf_solver._drain_mint_reports(5.0)
        return outcome
    return asyncio.run(go())


_MAILHUB_OAUTH = "https://mailhub.pigeonw.com/auth/linuxdo"
_SOCKS_RELAY = "socks5h://u:p@huawei-sg.example:20840"  # 12-14 给 turnstile 配的 SOCKS5 中继

def _clearance_with_reports(page, url=_MAILHUB_OAUTH):
    """跑一次整页质询求解并在同一事件循环里把在途上报送完。"""
    async def go():
        outcome = await cf_solver.solve_page_cf_clearance(page, url)
        await cf_solver._drain_mint_reports(5.0)
        return outcome
    return asyncio.run(go())


class TestSelfMintPlan(unittest.TestCase):
    """自铸计划：线上大脑（打码站）+ 本地薄执行器；任何回落都等于线上化之前的行为。"""

    def test_remote_plan_drives_the_mint_and_is_tagged_in_note(self):
        mint = _MintPage(token_after_clicks=1)
        page = _mint_page(mint)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(mint_url="https://site.example/login"))]) as gets, \
                station([ok_body(token="paid")]) as calls:
            outcome = _run_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(gets), 1)
        self.assertTrue(gets[0].startswith("http://10.144.144.9:8077/v1/turnstile/mint-plan?"))
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(gets[0]).query))
        self.assertEqual(query["url"], _URL)  # 观测值原样上报给站端
        self.assertEqual(query["sitekey"], _SITEKEY)
        self.assertEqual(query["action"], "checkin")
        self.assertNotIn("runner", query)  # 站端 plan() 不读；部署信息不进 URL / 访问日志
        self.assertEqual(mint.gotos, ["https://site.example/login"])  # 画在哪由 plan 决定
        self.assertIn("(self-mint, 1 click [plan remote v1])", outcome.detail)
        self.assertEqual(calls, [])
        stats = cf_solver.run_stats()
        self.assertEqual((stats["plan_remote"], stats["plan_local"], stats["self_ok"]), (1, 0, 1))
        self.assertTrue(mint.closed)

    def test_plan_fetch_fails_over_to_standby_station(self):
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([cf_solver.CFSolverError("down", kind="network"), plan_response(remote_plan_data())]) as gets:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(gets), 2)
        self.assertIn("10.144.144.1", gets[1])
        self.assertIn("[plan remote v1]", outcome.detail)
        self.assertEqual(cf_solver.run_stats()["plan_remote"], 1)

    def test_all_stations_down_falls_back_to_local_plan_and_still_mints(self):
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([cf_solver.CFSolverError("down", kind="network")]) as gets, station([ok_body(token="paid")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(gets), 2)
        self.assertIn("(self-mint, invisible [plan local])", outcome.detail)
        self.assertEqual(mint.gotos, ["https://site.example/"])  # 内置默认：origin 根路径
        self.assertEqual(calls, [])
        self.assertEqual(cf_solver.run_stats()["plan_local"], 1)

    def test_unrecognized_plan_shapes_fall_back_to_local(self):
        bad_shapes = [
            (401, {"code": 401}),                                   # key 不对：换站不会更好，不试备站
            (404, {}),                                               # 旧站没这接口
            (422, {"code": 422}),                                    # 站端表缺 sitekey
            (200, {"code": 0, "data": "not-a-dict"}),                # 坏信封
            plan_response({**remote_plan_data(), "version": 2}),     # 版本不认识
            plan_response({**remote_plan_data(), "mint_url": "https://evil.example/"}),  # 跨 origin
            plan_response({**remote_plan_data(), "widget": {"sitekey": "bad key"}}),
            plan_response({**remote_plan_data(), "enabled": "yes"}),
        ]
        for response in bad_shapes:
            with self.subTest(response[0]), solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                    plan_station([response]) as gets:
                mint = _MintPage(token_now="t")
                outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
                self.assertTrue(outcome.ok, outcome.detail)
                self.assertIn("[plan local]", outcome.detail)
                self.assertEqual(len(gets), 1)  # 4xx / 坏形状不在两站之间来回试
                self.assertEqual(cf_solver.run_stats()["plan_local"], 1)

    def test_server_error_on_primary_tries_standby(self):
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([(503, {}), plan_response(remote_plan_data())]) as gets:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(gets), 2)
        self.assertIn("[plan remote v1]", outcome.detail)

    def test_validate_plan_matrix(self):
        url = _URL
        valid = cf_solver._validate_plan(remote_plan_data(), url)
        self.assertIsNotNone(valid)
        self.assertEqual(valid["source"], "remote")
        self.assertEqual(valid["mint_url"], "https://site.example/")
        invalid = [
            {"widget": {"sitekey": "short"}},
            {"widget": {"sitekey": "x" * 65}},
            {"widget": {"sitekey": "0x4AAAAAAA<b>"}},
            {"widget": {"action": "bad action!"}},
            {"widget": {"cData": "tab\there"}},
            {"widget": {"cData": "x" * 242}},
            {"widget": {"pageData": "\u00e9"}},
            {"widget": {"size": "huge"}},
            {"widget": {"theme": "blue"}},
            {"widget": {"language": "not a lang!!"}},
            {"widget": {"retryInterval": "fast"}},
            {"mint_url": "http://site.example/"},         # scheme 不同
            {"mint_url": "https://site.example:8443/"},   # 端口不同
            {"mint_url": "https://site.example.evil/"},
            {"mint_url": "https://user@site.example/"},   # 与站点 URL 同 origin 但带凭据
            {"order": ["station"]},
            {"order": ["self_mint", "self_mint"]},
            {"order": "self_mint,station"},
            {"order": ["self_mint", "station", "extra"]},
            {"enabled": 1},
            {"exec": {"budget_s": "sixty"}},
            {"exec": {"settle_s": None}},
            {"exec": {"render_wait_frac": float("nan")}},
        ]
        for patch in invalid:
            with self.subTest(patch):
                self.assertIsNone(cf_solver._validate_plan(remote_plan_data(**patch), url), patch)
        # version 塞布尔：True == 1，直接 != 比较会放行（P3-7）
        for bad_version in (True, False):
            with self.subTest(version=bad_version):
                self.assertIsNone(cf_solver._validate_plan(remote_plan_data(version=bad_version), url))
        # 结构性坏形状
        for raw in (None, [], "plan", {"version": 1}, {"version": 1, "widget": {}, "exec": "x"},
                    {"version": 1, "widget": "x", "exec": {}}):
            with self.subTest(raw):
                self.assertIsNone(cf_solver._validate_plan(raw, url))
        # 未知 template 落 implicit；exec 越界钳位；retryInterval 钳位
        clean = cf_solver._validate_plan(remote_plan_data(template="mystery", **{"exec": {"budget_s": 999, "settle_s": -1,
                                                                                    "click_interval_s": 0.1, "max_clicks": 99,
                                                                                    "render_wait_frac": 1.5}},
                                                          widget={"retryInterval": 5}), url)
        self.assertEqual(clean["template"], "implicit")
        self.assertEqual(clean["exec"], {"budget_s": 120.0, "settle_s": 0.0, "click_interval_s": 2.0,
                                         "max_clicks": 8, "render_wait_frac": 0.9})
        self.assertEqual(clean["widget"]["retryInterval"], 1000)

    def test_validate_plan_accepts_port_and_scheme_matched_origins(self):
        plan = cf_solver._validate_plan(remote_plan_data(mint_url="http://127.0.0.1:3000/"), "http://127.0.0.1:3000/x")
        self.assertEqual(plan["mint_url"], "http://127.0.0.1:3000/")
        self.assertIsNone(cf_solver._validate_plan(remote_plan_data(mint_url="http://127.0.0.1:3000/"), "http://127.0.0.1/"))

    def test_explicit_template_is_rendered_with_escaped_options(self):
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(template="explicit", widget={
                    "sitekey": '0x4AAAAAAA_ex-ample', "cData": 'c"d</script><b>', "theme": "dark",
                    "retryInterval": 3000, "action": "checkin"}))]):
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        captured = {}

        class _R:
            async def fulfill(self, **kw):
                captured.update(kw)
        asyncio.run(mint.routes[0][1](_R()))
        html = captured["body"]
        self.assertIn("api.js?render=explicit", html)
        self.assertIn("window.turnstile.render(document.getElementById('mint'), {", html)
        self.assertIn('"sitekey": "0x4AAAAAAA_ex-ample"', html)
        self.assertIn('"theme": "dark"', html)
        self.assertIn('"retryInterval": 3000', html)
        # 注入的 "</script>" 变成 \u003c/script>（字面反斜杠序列），无法提前闭合脚本块
        self.assertIn('"cData": "c\\"d\\u003c/script>\\u003cb>"', html)
        self.assertNotIn("</script><b>", html)
        self.assertNotIn("data-size", html)  # 默认值不进 options
        self.assertIn("__mintToken", html)

    def test_implicit_template_adds_data_attrs_only_for_non_defaults_and_escapes(self):
        with solver_env(CF_SELF_MINT_ENABLED=True):
            plan = cf_solver._local_plan(_URL, '0x4"A<&', 'ch"eck', "c<d")
            html = cf_solver._render_mint_html(plan, _URL)
            # 内置默认 = 线上化之前的合成页，逐字节相同
            self.assertEqual(html, cf_solver._SELF_MINT_HTML.replace("__TITLE__", "site.example")
                             .replace("__SITEKEY__", "0x4&quot;A&lt;&amp;").replace("__EXTRA__", ' data-action="ch&quot;eck" data-cdata="c&lt;d"'))
            remote = cf_solver._validate_plan(remote_plan_data(widget={
                "size": "compact", "theme": "dark", "language": "zh-CN", "appearance": "execute",
                "execution": "execute", "retry": "never", "retryInterval": 3000, "pageData": 'p"d&',
                "action": "a-b_C9", "cData": "c<d>&q"}), _URL)
            html = cf_solver._render_mint_html(remote, _URL)
            for attr in ('data-sitekey="0x4AAAAAAAexample"', 'data-action="a-b_C9"', 'data-cdata="c&lt;d&gt;&amp;q"',
                         'data-pagedata="p&quot;d&amp;"', 'data-size="compact"', 'data-theme="dark"', 'data-language="zh-CN"',
                         'data-appearance="execute"', 'data-execution="execute"', 'data-retry="never"',
                         'data-retry-interval="3000"'):
                self.assertIn(attr, html)
            self.assertNotIn("__", html)  # 占位符全部替换

    def test_fill_is_single_pass_interpolation_does_not_re_expand(self):
        # P3-2：插值文本里带占位符字样（如站名撞成 __EXTRA__），单趟替换不二趟展开
        plan = cf_solver._local_plan("https://__extra__.example/login", '0x4AAAAAAAexample', "", "")
        html = cf_solver._render_mint_html(plan, "https://__extra__.example/login")
        self.assertIn("<title>__extra__.example</title>", html)  # 原样字面输出……
        self.assertNotIn("<title>", html.replace("<title>__extra__.example</title>", "", 1))  # ……且只有一处
        # 站点数据把 __TITLE__ 塞进 data-action 也一样：落在属性值里就待在属性值里
        remote = cf_solver._validate_plan(remote_plan_data(widget={"action": "__TITLE__"}), _URL)
        html = cf_solver._render_mint_html(remote, _URL)
        self.assertIn('data-action="__TITLE__"', html)
        self.assertEqual(html.count("<title>"), 1)

    def test_exec_knobs_from_plan_drive_the_click_loop(self):
        # max_clicks=0：控件在也不点（本地默认会点 5 次）；budget_s=5（钳位下限）
        mint = _MintPage(token_after_clicks=1)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(**{"exec": {"max_clicks": 0, "budget_s": 5}}))]), \
                station([ok_body(token="paid")]) as calls:
            started = time.monotonic()
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
            elapsed = time.monotonic() - started
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(mint.mouse.clicks, [])
        self.assertIn("self-mint failed: no token in 5s (0 clicks) [plan remote v1]", outcome.detail)
        self.assertGreaterEqual(elapsed, 4.5)
        self.assertEqual(len(calls), 1)

    def test_plan_cache_is_per_host_sitekey_within_a_run(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(ttl_s=60))]) as gets:
            for _ in range(2):
                asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            self.assertEqual(len(gets), 1)
            self.assertEqual(len(cf_solver._PLAN_CACHE), 1)
            other = _HookPage(widgets=[_widget(sitekey="0x4AAAAAAAother1")])
            asyncio.run(cf_solver.solve_page_turnstile(other, stage="post_click"))
            self.assertEqual(len(gets), 2)  # 不同 sitekey 另取
            # cData 由站点后端按会话下发：观测到不同 cData 也要另取，不能复用上一次会话的合成页参数
            session2 = _HookPage(widgets=[_widget(cdata="session-2")])
            asyncio.run(cf_solver.solve_page_turnstile(session2, stage="post_click"))
            self.assertEqual(len(gets), 3)
            self.assertIn("cdata=session-2", gets[2])
            asyncio.run(cf_solver.solve_page_turnstile(_HookPage(widgets=[_widget(cdata="session-2")]), stage="post_click"))
            self.assertEqual(len(gets), 3)  # 同参数命中缓存
            cf_solver.reset_run_state()
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            self.assertEqual(len(gets), 4)  # 新一轮重取
            self.assertEqual(cf_solver.run_stats()["plan_remote"], 1)  # 计数随 reset 清零

    def test_expired_cache_entry_is_refetched(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(ttl_s=60))]) as gets:
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            key = next(iter(cf_solver._PLAN_CACHE))
            cf_solver._PLAN_CACHE[key] = (0.0, cf_solver._PLAN_CACHE[key][1])  # 过期
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            self.assertEqual(len(gets), 2)

    def test_plan_cache_is_origin_separated_not_host_only(self):
        # 同 host 的 http/https 或不同端口是不同站点：plan 缓存按 origin（scheme+host+port）分隔。
        # 站端按请求回同 origin 的 mint_url（跨 origin 的 plan 会被校验整体拒绝）。
        calls: list[str] = []

        def fake_get(url, timeout):
            calls.append(url)
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            return plan_response(remote_plan_data(mint_url=cf_solver._origin_root(query["url"]), ttl_s=60))

        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                mock.patch.object(cf_solver, "_http_get_json", fake_get), \
                station([ok_body(token="paid")]):
            asyncio.run(cf_solver.solve_page_turnstile(_HookPage(widgets=[_widget()]), stage="post_click"))
            self.assertEqual(len(calls), 1)
            asyncio.run(cf_solver.solve_page_turnstile(
                _HookPage(widgets=[_widget()], url="http://site.example/profile"), stage="post_click"))
            self.assertEqual(len(calls), 2)  # http 同 host：不同 origin，另取
            asyncio.run(cf_solver.solve_page_turnstile(
                _HookPage(widgets=[_widget()], url="https://site.example:8443/profile"), stage="post_click"))
            self.assertEqual(len(calls), 3)  # 不同端口：另取
            asyncio.run(cf_solver.solve_page_turnstile(
                _HookPage(widgets=[_widget()], url="http://site.example/x?y=1#z"), stage="post_click"))
            self.assertEqual(len(calls), 3)  # 同 origin 命中缓存（路径 / 查询 / hash 不进键）
            self.assertEqual({key[0] for key in cf_solver._PLAN_CACHE},
                             {"https://site.example", "http://site.example", "https://site.example:8443"})

    def test_plan_fetch_failure_backs_off_within_a_run(self):
        # 打码站挂掉：一次取计划把主备各打一遍，之后 60s 失败缓存内不再反复打站（自铸不等站）
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([cf_solver.CFSolverError("down", kind="network")]) as gets, \
                station([ok_body(token="paid")]):
            for _ in range(3):
                outcome = asyncio.run(cf_solver.solve_page_turnstile(
                    _mint_page(_MintPage(token_now="t")), stage="post_click"))
                self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(gets), 2)  # 只有第一次：primary + standby
        stats = cf_solver.run_stats()
        self.assertEqual((stats["plan_local"], stats["plan_remote"]), (3, 0))

    def test_cached_plan_beats_global_failure_backoff(self):
        # 打码站对本站的最后决定（这里给 host A 下发 enabled:false 并缓存）不被别的 host
        # 取计划失败进入的 backoff 覆盖成内置默认：命中缓存先于失败缓存
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(enabled=False)),
                              cf_solver.CFSolverError("down", kind="network")]) as gets, \
                station([ok_body(token="paid")]):
            outcome = _run_with_reports(_HookPage(widgets=[_widget()]))  # host A：缓存 disabled plan
            self.assertIn("self-mint skipped: plan disabled", outcome.detail)
            self.assertEqual(len(gets), 1)
            # host B：主备全试、失败 → 进入 60s backoff，这次用内置默认
            other = _mint_page(_MintPage(token_now="t"))
            other.url = "https://other.example/profile"
            outcome = asyncio.run(cf_solver.solve_page_turnstile(other, stage="post_click"))
            self.assertEqual(len(gets), 3)
            self.assertIn("[plan local]", outcome.detail)
            # host A 再来：命中缓存不打站，站端 disabled 决定仍生效（付费站接手）
            outcome = _run_with_reports(_HookPage(widgets=[_widget()]))
            self.assertIn("self-mint skipped: plan disabled", outcome.detail)
            self.assertEqual(len(gets), 3)
            self.assertEqual(len(cf_solver._PLAN_CACHE), 1)
            stats = cf_solver.run_stats()
            self.assertEqual((stats["plan_remote"], stats["plan_local"]), (2, 1))

    def test_plan_local_or_missing_key_never_calls_the_station_for_plan(self):
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="local"), plan_station([plan_response(remote_plan_data())]) as gets:
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(gets, [])
        self.assertIn("[plan local]", outcome.detail)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), plan_station([plan_response(remote_plan_data())]) as gets, \
                mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click"))
            self.assertTrue(outcome.ok, outcome.detail)  # 没 key 自铸照常
            self.assertTrue(cf_solver.self_mint_enabled())
        self.assertEqual(gets, [])

    def test_plan_disabled_skips_mint_entirely_and_goes_to_station(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(enabled=False))]), station([ok_body(token="paid")]), \
                report_station() as posts:
            page = _HookPage(widgets=[_widget()])
            outcome = _run_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, 0)  # 不开标签页
        self.assertEqual(page.delivered, ["paid"])
        self.assertIn("self-mint skipped: plan disabled", outcome.detail)
        stats = cf_solver.run_stats()
        self.assertEqual((stats["self_calls"], stats["calls"], stats["plan_remote"]), (0, 1, 1))
        self.assertEqual(cf_solver._RUN.consecutive_self_failures, 0)  # 不计熔断
        self.assertEqual(posts, [])  # 没尝试就没上报

    def test_order_station_first_skips_mint_when_station_succeeds(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(order=["station", "self_mint"]))]), \
                station([ok_body(token="paid")]) as calls:
            page = _HookPage(widgets=[_widget()])
            outcome = _run_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, 0)
        self.assertEqual(page.delivered, ["paid"])
        self.assertEqual(cf_solver.run_stats()["self_calls"], 0)

    def test_order_station_first_falls_back_to_mint_when_station_fails(self):
        mint = _MintPage(token_now="self-made")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(order=["station", "self_mint"]))]), \
                station([fail_body("pigeonw_timeout")]) as calls:
            page = _mint_page(mint)
            outcome = _run_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertEqual(page.delivered, ["self-made"])
        self.assertIn("(self-mint, invisible [plan remote v1])", outcome.detail)
        self.assertTrue(any("pigeonw_timeout" in n for n in cf_solver.notes_for(page)))  # 站失败也留痕

    def test_order_station_first_both_fail_is_failed_with_mint_note(self):
        mint = _MintPage()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(order=["station", "self_mint"]))]), \
                station([fail_body("pigeonw_timeout")]):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        self.assertEqual(outcome.status, "failed")
        self.assertIn("self-mint failed:", outcome.detail)

    def test_report_is_sent_after_mint_without_token_or_cookies(self):
        mint = _MintPage(token_after_clicks=2)
        _MINT_BROWSER.version = "158.0.7204.100"
        try:
            with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote", CF_SELF_MINT_REPORT=True), \
                    plan_station([plan_response(remote_plan_data())]), report_station() as posts:
                page = _mint_page(mint)
                outcome = _run_with_reports(page)
        finally:
            del _MINT_BROWSER.version
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertTrue(post["url"].startswith("http://10.144.144.9:8077/v1/turnstile/mint-report"))
        self.assertEqual(post["host"], "site.example")
        self.assertEqual(post["sitekey_prefix"], _SITEKEY[:8])
        self.assertEqual(post["outcome"], "ok")
        self.assertEqual(post["note"], "2 clicks")
        self.assertEqual(post["clicks"], 2)
        self.assertGreaterEqual(post["elapsed_s"], 0.0)
        self.assertEqual((post["template"], post["plan_version"], post["plan_source"]), ("implicit", 1, "remote"))
        self.assertEqual(post["chrome_major"], 158)
        self.assertEqual(post["runner"], cf_solver._RUNNER_TAG)
        self.assertEqual(post["kind"], "turnstile")
        self.assertEqual(set(post), {"url", "host", "sitekey_prefix", "outcome", "note", "clicks", "elapsed_s",
                                     "template", "plan_version", "plan_source", "chrome_major", "runner", "kind"})
        self.assertNotIn("minted-token", json.dumps(post))

    def test_failed_mint_is_reported_as_fail_with_local_plan_source(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True), report_station() as posts:
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(_MintPage()), stage="post_click"))
        self.assertEqual(len(posts), 1)
        self.assertEqual((posts[0]["outcome"], posts[0]["plan_source"]), ("fail", "local"))
        self.assertIn("no token in 1s", posts[0]["note"])

    def test_report_errors_and_timeouts_never_affect_the_mint(self):
        mint = _MintPage(token_now="t")
        # 网络错 / 5xx 会换备站再试一次（所以帖子数 ≥ 次数），异常与坏状态码都不影响自铸结果
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True), \
                report_station([cf_solver.CFSolverError("down", kind="network"), RuntimeError("boom"), (500, {})]) as posts:
            for _ in range(3):
                outcome = _run_with_reports(_mint_page(_MintPage(token_now="t")))
                self.assertTrue(outcome.ok, outcome.detail)
        self.assertGreaterEqual(len(posts), 3)
        self.assertEqual(cf_solver._MINT_REPORT_TASKS, set())

        async def hang(body):
            await asyncio.sleep(30)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True), \
                mock.patch.object(cf_solver, "_send_mint_report", hang):
            started = time.monotonic()
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
            self.assertLess(time.monotonic() - started, 2.0)  # 上报不拖慢求解
            asyncio.run(cf_solver._drain_mint_reports(0.2))
        self.assertTrue(mint.closed)

    def test_report_off_or_no_key_sends_nothing(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=False), report_station() as posts:
            _run_with_reports(_mint_page(_MintPage(token_now="t")))
        self.assertEqual(posts, [])
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True), report_station() as posts, \
                mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            _run_with_reports(_mint_page(_MintPage(token_now="t")))
        self.assertEqual(posts, [])

    def test_raw_html_is_ignored_unless_both_sides_opt_in(self):
        evil = "<html><script>window.__pwned=1</script></html>"
        mint = _MintPage(token_now="t")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data(html=evil))]):
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        captured = {}

        class _R:
            async def fulfill(self, **kw):
                captured.update(kw)
        asyncio.run(mint.routes[0][1](_R()))
        self.assertNotIn("__pwned", captured["body"])  # 默认：本地模板渲染
        self.assertIn('class="cf-turnstile"', captured["body"])
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote", CF_SELF_MINT_ALLOW_RAW_HTML=True), \
                plan_station([plan_response(remote_plan_data(html=evil))]):
            mint = _MintPage(token_now="t")
            asyncio.run(cf_solver.solve_page_turnstile(_mint_page(mint), stage="post_click"))
        asyncio.run(mint.routes[0][1](_R()))
        self.assertEqual(captured["body"], evil)

    def test_station_request_uses_direct_opener_bearer_and_method(self):
        captured = {}

        class _Resp:
            status = 200
            def read(self): return b'{"code": 0}'
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class _Opener:
            def open(self, request, timeout):
                captured.update(method=request.get_method(), url=request.full_url, timeout=timeout,
                                auth=request.get_header("Authorization"), ua=request.get_header("User-agent"))
                return _Resp()

        with mock.patch.dict(os.environ, _KEY), \
                mock.patch.object(urllib.request, "build_opener", return_value=_Opener()) as build:
            self.assertEqual(cf_solver._http_get_json("http://10.144.144.9:8077/v1/turnstile/mint-plan?url=x", 3.0),
                             (200, {"code": 0}))
            self.assertEqual(cf_solver._http_post_json("http://x/v1/turnstile/mint-report", {"a": 1}, 1.5),
                             (200, {"code": 0}))
        self.assertEqual((captured["method"], captured["auth"], captured["ua"], captured["timeout"]),
                         ("POST", "Bearer sk-test-station", "daily-checkin-cf-solver/0.1", 1.5))
        # 必须是空 ProxyHandler：mesh 网段直连，不被系统代理 / Clash 吃掉
        self.assertEqual(build.call_args.args[0].proxies, {})

    def test_runner_summary_counts_plan_sources(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data())]):
            _run_with_reports(_mint_page(_MintPage(token_now="t")))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            engine.print_run_summary([])
        self.assertIn("self-mint=1/1 plan=remote:1/local:0", out.getvalue())

    def test_shutdown_drains_pending_reports(self):
        slow = {"done": False}

        async def slow_report(body):
            await asyncio.sleep(0.1)
            slow["done"] = True
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True), \
                mock.patch.object(cf_solver, "_send_mint_report", slow_report):
            # 生产里 engine 在同一个事件循环里收尾；asyncio.run 退出会取消未完成任务，所以放一起跑
            async def go():
                await cf_solver.solve_page_turnstile(_mint_page(_MintPage(token_now="t")), stage="post_click")
                self.assertFalse(slow["done"])
                await cf_solver.self_mint_shutdown()
            asyncio.run(go())
        self.assertTrue(slow["done"])
        self.assertEqual(cf_solver._MINT_REPORT_TASKS, set())

    def test_plan_fetch_time_is_charged_to_solver_not_site_clock(self):
        mint = _MintPage(token_now="t")
        page = _mint_page(mint)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(remote_plan_data())]):
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
        state = cf_solver._page_state(page)
        # 取 plan 的等待也在计费窗口内（站点超时顺延），且无论成败窗口都闭合
        self.assertEqual(state.solver_depth, 0)
        self.assertIsNone(state.solver_since)
        self.assertGreaterEqual(state.solver_s, 0.0)


class TestClearance(unittest.TestCase):
    def _page(self, ua="Mozilla/5.0 (real Chrome)"):
        page = _HookPage(url="https://site.example/profile?x=1#h")
        page.deliver = None
        page.ua = ua
        page.cookies = []
        page.sessions = []

        class _Ctx:
            async def add_cookies(self, cookies):
                page.cookies.extend(cookies)

            async def new_cdp_session(self, target):
                session = mock.AsyncMock()
                page.sessions.append(session)
                return session

        page.context = _Ctx()

        async def evaluate(js, arg=None):
            if js == "() => navigator.userAgent":
                return page.ua
            raise AssertionError(f"unexpected evaluate: {js[:40]!r}")

        page.evaluate = evaluate
        return page

    def test_clearance_requires_proxy(self):
        page = self._page()
        with solver_env(CF_SOLVER_PROXY=""), station([ok_body(cf_clearance="c")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, page.url))
        self.assertEqual(outcome.status, "skipped")
        self.assertIn("CF_SOLVER_PROXY", outcome.detail)
        self.assertEqual(calls, [])

    def test_clearance_writes_host_cookie_and_aligns_user_agent(self):
        page = self._page()
        solver_ua = "Mozilla/5.0 (solver) Chrome/149.0.0.0"
        proxy = "http://u:p@proxy.example:8080"
        body = ok_body(cf_clearance="clr-1", cookies={"cf_clearance": "clr-1"}, userAgent=solver_ua)
        with solver_env(CF_SOLVER_PROXY=proxy), station([body]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, page.url))
            self.assertTrue(outcome.ok, outcome.detail)
            # 每页只解一次 clearance
            again = asyncio.run(cf_solver.solve_page_cf_clearance(page, page.url))
            asyncio.run(cf_solver.release_page_overrides(page))
        self.assertEqual(calls[0][1], {"type": "cf_clearance",
                                       "url": "https://site.example/profile", "proxy": proxy, "timeout": 5})
        self.assertEqual(again.status, "skipped")
        (cookie,) = page.cookies
        self.assertEqual((cookie["name"], cookie["value"], cookie["url"], cookie["httpOnly"]),
                         ("cf_clearance", "clr-1", "https://site.example", True))
        (session,) = page.sessions
        session.send.assert_awaited_once_with("Network.setUserAgentOverride", {"userAgent": solver_ua})
        session.detach.assert_awaited_once()

    def test_clearance_keeps_real_ua_when_solver_used_the_same(self):
        page = self._page(ua="Mozilla/5.0 (same)")
        body = ok_body(cf_clearance="clr-2", userAgent="Mozilla/5.0 (same)")
        with solver_env(CF_SOLVER_PROXY="http://p:1"), station([body]):
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, page.url))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(page.sessions, [])

    def test_clearance_with_empty_cookie_is_failure(self):
        page = self._page()
        with solver_env(CF_SOLVER_PROXY="http://p:1"), station([ok_body(userAgent="UA")]):
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, page.url))
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertEqual(page.cookies, [])


# ── 整页 Cloudflare 质询自铸（cf_clearance）：真实 Chrome 真加载质询 URL ─────────



class _ClearanceMintPage(_MintPage):
    """整页质询自铸的标签页 double：真加载（不该有任何 route 拦截），响应头 / DOM 质询态可控。"""

    def __init__(self, *, challenged=True, mitigated="challenge", page_state=None, **kw):
        super().__init__(**kw)
        self.response = mock.Mock(headers={"cf-mitigated": mitigated} if mitigated else {})
        self.page_state = page_state if page_state is not None else {
            "challenged": challenged, "title": "Just a moment..." if challenged else "Mailhub"}

    async def goto(self, url, **kwargs):
        if "goto" in self.raise_on:
            raise self.raise_on["goto"]
        self.gotos.append(url)
        return self.response

    async def route(self, url, handler):
        raise AssertionError("clearance self-mint must load the real page, never intercept")

    async def evaluate(self, js, arg=None):
        if js == cf_solver._CF_CHALLENGE_PAGE_JS:
            return self.page_state
        if js == cf_solver._SELF_MINT_IFRAME_JS:
            return self.box
        raise AssertionError(f"unexpected clearance mint evaluate: {js[:40]!r}")


def _clearance_cookies(*, before="", after_clicks=None, after_s=None, state=None):
    """脚本化 profile 里的 cf_clearance：初始 ``before``；点 N 次后 / 过 s 秒后换成新值（None = 永不）。

    必须在 ``solver_env()`` **里面**调用——solver_env 进入时会把 profile 重置为「没有 cf_clearance」。
    返回可变的点击计数 state（给 ``_count_click`` 用）。
    """
    global _CLEARANCE_COOKIES
    state = state if state is not None else {"clicks": 0}
    state["t0"] = time.monotonic()

    def fn(urls):
        if after_clicks is not None and state["clicks"] >= after_clicks:
            return [{"name": "cf_clearance", "value": "fresh-clearance"}]
        if after_s is not None and time.monotonic() - state["t0"] >= after_s:
            return [{"name": "cf_clearance", "value": "fresh-clearance"}]
        return [{"name": "cf_clearance", "value": before}] if before else []
    _CLEARANCE_COOKIES = fn
    return state


class TestSelfMintClearance(unittest.TestCase):
    """整页质询：自铸专用标签页真加载质询 URL，等 cf_clearance 落到共享 profile；付费站需 HTTP 代理。"""

    def _page(self, url=_MAILHUB_OAUTH):
        page = _HookPage(url=url)
        page.deliver = None
        page.cookies = []
        page.sessions = []

        class _Ctx:
            async def add_cookies(self, cookies):
                page.cookies.extend(cookies)

            async def new_cdp_session(self, target):
                session = mock.AsyncMock()
                page.sessions.append(session)
                return session

        page.context = _Ctx()
        return page

    def _mint(self, **kw):
        mint = _ClearanceMintPage(**kw)
        global _LATEST_MINT
        _LATEST_MINT = mint
        return mint

    def test_mailhub_oauth_challenge_is_self_minted_with_socks_relay_and_no_paid_call(self):
        # 2027-01-02 实证场景：同出口中继是 SOCKS5 → 付费 cf_clearance 不可用；自铸在真实 Chrome 里过
        mint = self._mint(challenged=True, mitigated="challenge")
        clicks = {"clicks": 0}
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY, CF_SELF_MINT_REPORT=True), \
                station([ok_body(cf_clearance="paid")]) as calls, report_station() as posts, \
                mock.patch.object(cf_solver, "_mint_click", mock.AsyncMock(side_effect=_count_click(clicks, mint))), \
                mock.patch.object(cf_solver, "_SELF_MINT_CLICK_INTERVAL_S", 0.0):
            _clearance_cookies(after_clicks=1, state=clicks)
            outcome = _clearance_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertIn("cf_clearance[interstitial] self-minted", outcome.detail)
        self.assertIn("1 click [plan local]", outcome.detail)
        self.assertEqual(mint.gotos, [_MAILHUB_OAUTH])  # 真加载质询 URL，路径保留
        self.assertTrue(mint.front and mint.closed)
        self.assertEqual(_CLOSED_TABS, ["tab-1"])
        self.assertEqual(page.cookies, [{"name": "cf_clearance", "value": "fresh-clearance",
                                          "url": "https://mailhub.pigeonw.com", "secure": True,
                                          "httpOnly": True, "sameSite": "None"}])
        self.assertEqual(page.sessions, [])  # 同一浏览器：不需要对齐 UA
        self.assertEqual(calls, [])  # 没碰付费站
        stats = cf_solver.run_stats()
        self.assertEqual((stats["self_calls"], stats["self_ok"], stats["calls"], stats["plan_local"]), (1, 1, 0, 1))
        # 上报：kind=cf_clearance、sitekey 前缀为空、不带 cookie 值
        (post,) = posts
        self.assertEqual((post["kind"], post["sitekey_prefix"], post["outcome"], post["note"]),
                         ("cf_clearance", "", "ok", "1 click"))
        self.assertNotIn("fresh-clearance", json.dumps(post))

    def test_managed_challenge_that_passes_by_itself_needs_no_click(self):
        mint = self._mint(challenged=True)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=""), station([ok_body(cf_clearance="paid")]) as calls:
            _clearance_cookies(after_s=0.3)
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(self._page(), _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(mint.mouse.clicks, [])
        self.assertIn("invisible", outcome.detail)
        self.assertEqual(calls, [])

    def test_stale_cookie_is_not_mistaken_for_clearance(self):
        # profile 里残留上一轮的 cf_clearance（站点页正是带着它被拦的）：值没变就不算过
        mint = self._mint(challenged=True)
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY), station([ok_body(cf_clearance="paid")]) as calls:
            _clearance_cookies(before="stale")
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertEqual(outcome.status, "skipped")  # 自铸没过 + 付费站被 socks 闸挡住
        self.assertIn("self-mint failed: no clearance in 1s", outcome.detail)
        self.assertIn("cf_clearance requires http/https proxy (socks unsupported)", outcome.detail)
        self.assertEqual(page.cookies, [])
        self.assertEqual(calls, [])
        self.assertEqual(cf_solver._RUN.consecutive_self_failures, 1)
        self.assertTrue(mint.closed)

    def test_no_challenge_on_page_means_reload_will_pass(self):
        # 铸币页加载出来没被质询（质询已过去）：不算成败、不上报、不累计熔断，站点页重载即可
        mint = self._mint(challenged=False, mitigated="", page_state={"challenged": False, "title": "Mailhub"})
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SELF_MINT_REPORT=True, CF_SOLVER_PROXY=_SOCKS_RELAY), \
                report_station() as posts:
            _clearance_cookies(before="unchanged")
            outcome = _clearance_with_reports(page)
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertIn("no challenge on page", outcome.detail)
        self.assertEqual(posts, [])
        self.assertEqual((cf_solver._RUN.self_ok, cf_solver._RUN.consecutive_self_failures), (0, 0))
        self.assertEqual(page.cookies, [])
        self.assertTrue(mint.closed)

    def test_falls_back_to_paid_station_with_http_proxy_when_mint_fails(self):
        self._mint(challenged=True)  # cookie 永不出现
        page = self._page()
        body = ok_body(cf_clearance="clr-paid", userAgent="Mozilla/5.0 (solver)")
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="http://u:p@relay:20841"), station([body]) as calls:
            _clearance_cookies()
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertIn("self-mint failed:", outcome.detail)
        self.assertIn("cf_clearance[interstitial] solved", outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertEqual(page.cookies[0]["value"], "clr-paid")
        self.assertEqual(len(page.sessions), 1)  # 付费站解出的 cookie 要对齐 UA

    def test_without_station_key_failed_mint_is_failed_not_skipped(self):
        self._mint(challenged=True)
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True), mock.patch.dict(os.environ, {"CAPTCHA_RUN_KEY": ""}):
            _clearance_cookies()
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
            self.assertTrue(cf_solver.active())
            self.assertFalse(cf_solver.enabled())
        self.assertEqual((outcome.status, outcome.retryable), ("failed", True))
        self.assertIn("station disabled", outcome.detail)

    def test_station_first_order_runs_mint_after_blocked_station(self):
        mint = self._mint(challenged=True)
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(cf_plan_data(order=["station", "self_mint"]))]) as gets:
            _clearance_cookies(after_s=0.2)
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(gets[0]).query, keep_blank_values=True))
        self.assertEqual((query["kind"], query["url"], query["sitekey"]), ("cf_clearance", _MAILHUB_OAUTH, ""))
        self.assertIn("invisible [plan remote v1]", outcome.detail)  # 付费站被 socks 闸挡住后自铸接手
        self.assertEqual(len(mint.gotos), 1)

    def test_station_first_order_runs_mint_after_failed_station(self):
        # order=[station, self_mint]：付费站真的失败（超时类熔断计数 +1）只挡付费站这一步，自铸照走
        self._mint(challenged=True)
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="http://u:p@relay:20841", CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(cf_plan_data(order=["station", "self_mint"]))]), \
                station([cf_solver.CFSolverError("down", kind="network")]) as calls:
            _clearance_cookies(after_s=0.2)
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 2)  # 付费站试过（主备各一遍传输层故障转移）且只试了一轮
        self.assertIn("self-minted", outcome.detail)
        self.assertIn("invisible [plan remote v1]", outcome.detail)
        self.assertEqual(cf_solver._RUN.consecutive_station_failures, 1)  # 失败入账，但没拖死后面的自铸
        self.assertEqual(cf_solver._RUN.self_breaker_reason, "")

    def test_plan_disabled_skips_mint_and_reports_blocked_station(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(cf_plan_data(enabled=False))]):
            opened = _MINT_BROWSER.contexts[0].opened  # solver_env 进入时会归零，基线要在里面取
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(self._page(), _MAILHUB_OAUTH))
        self.assertEqual(outcome.status, "skipped")
        self.assertIn("self-mint skipped: plan disabled", outcome.detail)
        self.assertIn("socks unsupported", outcome.detail)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, opened)  # 没开标签页
        self.assertEqual(cf_solver._RUN.consecutive_self_failures, 0)

    def test_remote_plan_cannot_redirect_the_mint_tab_elsewhere(self):
        # 站端哪怕回了别的路径，整页质询也只打调用方卡住的 URL
        mint = self._mint(challenged=True)
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="", CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(cf_plan_data())]) as gets:
            _clearance_cookies(after_s=0.2)
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(self._page(), _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(mint.gotos, [_MAILHUB_OAUTH])
        self.assertIn("kind=cf_clearance", gets[0])

    def test_cached_clearance_plan_pins_current_url_on_hit(self):
        # 缓存键是 origin 级而质询只在卡住的那条路径触发：命中缓存也要把 mint_url 钉回当前 URL，
        # 不能带着上一个路径的 mint_url 去开铸币标签页
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY, CF_SELF_MINT_PLAN="remote"), \
                plan_station([plan_response(cf_plan_data())]) as gets:
            self._mint(challenged=True)
            _clearance_cookies(after_s=0.2)
            first = asyncio.run(cf_solver.solve_page_cf_clearance(
                self._page("https://mailhub.pigeonw.com/auth/linuxdo"), "https://mailhub.pigeonw.com/auth/linuxdo"))
            self.assertTrue(first.ok, first.detail)
            self.assertEqual(len(gets), 1)
            mint = self._mint(challenged=True)
            _clearance_cookies(after_s=0.2)
            second = asyncio.run(cf_solver.solve_page_cf_clearance(
                self._page("https://mailhub.pigeonw.com/auth/github"), "https://mailhub.pigeonw.com/auth/github"))
            self.assertTrue(second.ok, second.detail)
        self.assertEqual(len(gets), 1)  # 第二次命中缓存，没打站
        self.assertEqual(mint.gotos, ["https://mailhub.pigeonw.com/auth/github"])  # 钉在当前 URL，不是缓存的旧路径

    def test_cross_origin_plan_is_rejected_and_html_dropped_for_clearance(self):
        url = _MAILHUB_OAUTH
        base = {"version": 1, "kind": "cf_clearance", "enabled": True, "mint_url": url,
                "widget": {"sitekey": "", **cf_solver._PLAN_WIDGET_DEFAULTS},
                "exec": dict(cf_solver._local_plan(url, "", "", "")["exec"]),
                "order": ["self_mint", "station"], "ttl_s": 3600}
        clean = cf_solver._validate_plan(base, url, "cf_clearance")
        self.assertEqual((clean["kind"], clean["mint_url"]), ("cf_clearance", url))
        self.assertIsNone(cf_solver._validate_plan({**base, "mint_url": "https://evil.example/auth/linuxdo"}, url, "cf_clearance"))
        self.assertIsNone(cf_solver._validate_plan(
            {**base, "widget": {"sitekey": "bad key", **cf_solver._PLAN_WIDGET_DEFAULTS}}, url, "cf_clearance"))
        self.assertIsNone(cf_solver._validate_plan(base, url, "turnstile"))  # turnstile 仍必须有 sitekey
        with solver_env(CF_SELF_MINT_ALLOW_RAW_HTML=True):
            clean = cf_solver._validate_plan({**base, "html": "<html>x</html>"}, url, "cf_clearance")
        self.assertNotIn("html", clean)  # 整页质询永远不 fulfill 合成页
        self.assertEqual(cf_solver._local_plan(url, "", "", "", "cf_clearance")["mint_url"], url)

    def test_mint_error_closes_tab_and_falls_back_to_station(self):
        mint = self._mint(challenged=True, raise_on={"goto": RuntimeError("target crashed")})
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="http://u:p@relay:20841"), \
                station([ok_body(cf_clearance="clr", userAgent="UA")]) as calls:
            _clearance_cookies()
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertTrue(mint.closed)
        self.assertEqual(_CLOSED_TABS, ["tab-1"])
        self.assertEqual(cf_solver._RUN.consecutive_self_failures, 1)

    def test_missing_patchright_uses_station_only(self):
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="http://u:p@relay:20841"), \
                mock.patch.object(cf_solver, "_patchright_factory", lambda: None), \
                station([ok_body(cf_clearance="clr")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertTrue(outcome.ok, outcome.detail)
        self.assertEqual(len(calls), 1)
        self.assertIn("self-mint unavailable", outcome.detail)
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, 0)

    def test_self_mint_globally_off_keeps_old_socks_skip(self):
        page = self._page()
        with solver_env(CF_SELF_MINT_ENABLED=False, CF_SOLVER_PROXY=_SOCKS_RELAY), station([ok_body(cf_clearance="x")]) as calls:
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(page, _MAILHUB_OAUTH))
        self.assertEqual(outcome.status, "skipped")
        self.assertIn("cf_clearance requires http/https proxy (socks unsupported)", outcome.detail)
        self.assertEqual(calls, [])
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, 0)

    def test_self_mint_breaker_blocks_clearance_mint_too(self):
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY, CF_SELF_MINT_BREAKER=1):
            self._mint(challenged=True)
            _clearance_cookies()
            asyncio.run(cf_solver.solve_page_cf_clearance(self._page(), _MAILHUB_OAUTH))
            self.assertTrue(cf_solver._RUN.self_breaker_reason)
            opened = _MINT_BROWSER.contexts[0].opened
            outcome = asyncio.run(cf_solver.solve_page_cf_clearance(self._page(), _MAILHUB_OAUTH))
        self.assertEqual(outcome.status, "skipped")
        self.assertEqual(_MINT_BROWSER.contexts[0].opened, opened)  # 熔断后不再开标签页

    def test_sso_clearance_helper_reloads_page_after_self_mint(self):
        mint = self._mint(challenged=True)
        page = self._page("https://mailhub.pigeonw.com/auth/linuxdo?next=/wallet")
        reloaded = []
        page.reload = mock.AsyncMock(side_effect=lambda **kw: reloaded.append(kw))
        with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY=_SOCKS_RELAY):
            _clearance_cookies(after_s=0.2)
            self.assertTrue(asyncio.run(sso._sso_cf_clearance(page, page.url)))
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(mint.gotos, ["https://mailhub.pigeonw.com/auth/linuxdo"])  # clean URL

    def test_chrome_major_and_template_are_reported_for_clearance(self):
        _MINT_BROWSER.version = "158.0.7204.100"
        try:
            self._mint(challenged=True)
            with solver_env(CF_SELF_MINT_ENABLED=True, CF_SOLVER_PROXY="", CF_SELF_MINT_REPORT=True), report_station() as posts:
                _clearance_cookies(after_s=0.2)
                _clearance_with_reports(self._page())
        finally:
            del _MINT_BROWSER.version
        self.assertEqual((posts[0]["chrome_major"], posts[0]["template"], posts[0]["kind"]), (158, "", "cf_clearance"))


def _count_click(state, mint):
    """替换 ``_mint_click``：记一次点击（供 cookie 脚本判定），不真动鼠标（点击手感由 Turnstile 用例覆盖）。"""
    async def click(page, box):
        state["clicks"] += 1
        mint.mouse.ups.append((float(box["x"]) + 22, float(box["y"]) + 32))
    return click


async def _launch_browser(playwright):
    """bundled chromium → msedge → chrome，都没有返回 None。

    必须在 ``try`` 里 ``await``：``launch()`` 只返回协程，可执行文件缺失的错误要到
    等待时才抛出（仓内 ``tests/test_web_e2e_csp.py`` 的同步版本把异常漏给了调用方）。
    """
    for channel in (None, "msedge", "chrome"):
        try:
            if channel is None:
                return await playwright.chromium.launch(headless=True)
            return await playwright.chromium.launch(headless=True, channel=channel)
        except Exception:
            continue
    return None


async def _open_local_page(page, body_html, script="", before_script=""):
    """本地路由出一个 https 页面（零网络），``before_script`` 与 ``script`` 在 ``body_html`` 之后。

    官方 api.js 的地址也路由到本地桩 ``_STUB_API``：页面插入该脚本时零网络加载。
    init script 只在真实导航的新文档上执行，``about:blank`` / ``set_content`` 都不算。"""
    html = (f"<!doctype html><html><head></head><body>{body_html}{before_script}"
            f"<script>{script}</script></body></html>")

    async def fulfill(route):
        await route.fulfill(status=200, content_type="text/html", body=html)

    async def fulfill_api(route):
        await route.fulfill(status=200, content_type="application/javascript", body=_STUB_API)

    await page.route("https://hook.test/**", fulfill)
    await page.route("https://challenges.cloudflare.com/turnstile/**", fulfill_api)
    await page.goto("https://hook.test/profile")


_CF_API = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"

# api.js 桩与官方库的关键行为一致：脚本执行时同步把 window.turnstile 定义成自有数据
# 属性对象，render 是对象上的普通方法。（真正的官方库另有 e2e 探针覆盖，见 cf_solver
# 模块头注释；单测不能依赖外网。）
_STUB_API = """window.__real = { tokens: {} };
window.__apiObject = {
  render(el, opts) {
    (window.__stubCalls = window.__stubCalls || []).push(el && el.id ? el.id : String(el));
    const id = 'id-' + (el && el.id ? el.id : 'none');
    window.__real.tokens[id] = window.__real.tokens[id] || '';
    return id;
  },
  getResponse(id) {
    if (id !== undefined && id !== null) return window.__real.tokens[id] || '';
    const first = Object.keys(window.__real.tokens)[0];
    return first ? (window.__real.tokens[first] || '') : '';
  },
  reset(id) {
    for (const k of Object.keys(window.__real.tokens)) if (id === undefined || k === id) window.__real.tokens[k] = '';
  },
  remove(id) { delete window.__real.tokens[id]; },
};
window.__apiObject.__raw = window.__apiObject.render;
window.turnstile = window.__apiObject;
"""


def _insert_api_js(render_js=""):
    """New API 的写法：动态插入 api.js，``onload`` 属性回调里首次 render（``render_js``）。"""
    return """() => new Promise((resolve, reject) => {
      window.__stubCalls = [];
      const s = document.createElement('script');
      s.src = '%s';
      s.async = true; s.defer = true;
      s.onload = () => { %s resolve(true); };
      s.onerror = () => reject(new Error('stub api.js failed to load'));
      document.head.appendChild(s);
    })""" % (_CF_API, render_js)


async def _wait_until_wrapped(page, mark="0x4AAAAAAAmrk"):
    """反复用标记 sitekey 调 render，直到挂钩记录到它（即 render 已被包装）为止。"""
    await page.wait_for_function("""(mark) => {
      if (typeof (window.turnstile && window.turnstile.render) !== 'function') return false;
      window.turnstile.render('probe', { sitekey: mark });
      return window.__cfSolverHook.widgets.some((w) => w.sitekey === mark);
    }""", arg=mark, timeout=10000)


_BOX = "style='width:300px;height:65px'"


def _system_chromium_exe():
    candidates = (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    )
    return next((path for path in candidates if os.path.exists(path)), None)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_cdp_port(port, timeout_s=25.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except OSError:
            await asyncio.sleep(0.25)
    return False


class TestHook(unittest.TestCase):
    def test_arm_is_idempotent_and_uses_init_script(self):
        page = _HookPage()
        with solver_env():
            self.assertTrue(asyncio.run(cf_solver.arm_turnstile_hook(page)))
            self.assertTrue(asyncio.run(cf_solver.arm_turnstile_hook(page)))
        self.assertEqual(page.init_scripts, [cf_solver.TURNSTILE_HOOK_JS])

    def test_arm_still_installs_on_current_document_without_init_script_support(self):
        """init script 装不上（页面类型不支持）时，当前文档的即时挂钩照装。"""
        page = _HookPage()

        async def no_init_script(js):
            raise NotImplementedError("add_init_script unsupported")

        page.add_init_script = no_init_script
        with solver_env():
            self.assertTrue(asyncio.run(cf_solver.arm_turnstile_hook(page)))


@pytest.mark.e2e
class TestHookInBrowser(unittest.TestCase):
    """在真实 JS 引擎里跑挂钩脚本（临时 profile 的无头浏览器，不碰 9222 常驻实例）。"""

    def test_hook_wraps_render_after_api_js_lands_and_delivers_to_latest_callback(self):
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright

        async def scenario() -> bool:
            async with async_playwright() as p:
                browser = await _launch_browser(p)
                if browser is None:
                    return False
                try:
                    page = await browser.new_page()
                    page_errors = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)[:160]))
                    await page.add_init_script(cf_solver.TURNSTILE_HOOK_JS)
                    await _open_local_page(
                        page,
                        f"<div id='w1' {_BOX}></div><div id='w2' {_BOX}></div>",
                    )
                    # init script 已在文档启动前装好挂钩：重复安装是 no-op；且绝不预先在
                    # window 上定义 turnstile——官方 api.js 见到已有属性就不暴露 API
                    self.assertEqual(await page.evaluate(cf_solver.TURNSTILE_HOOK_JS), "already")
                    self.assertFalse(await page.evaluate("() => 'turnstile' in window"))
                    # 应用动态插入 api.js，在 onload 里首次 render：挂钩必须赶在这次
                    # render 之前包好
                    await page.evaluate(_insert_api_js(
                        "window.w1cb = (t) => window.__stubCalls.push('cb1:' + t);"
                        "window.r1 = window.turnstile.render(document.getElementById('w1'), {"
                        "  sitekey: '0x4AAAAAAAone', action: 'checkin', cData: 'cd-1',"
                        "  callback: window.w1cb });"))
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([(w["seq"], w["sitekey"], w["hasCallback"]) for w in state["widgets"]],
                                     [(1, "0x4AAAAAAAone", True)])
                    self.assertEqual((state["widgets"][0]["action"], state["widgets"][0]["cdata"]),
                                     ("checkin", "cd-1"))
                    self.assertTrue(state["widgets"][0]["visible"])
                    self.assertEqual(state["apiSeen"], 1)
                    # 全局没被换成包装对象：应用拿到的就是 api.js 自己那个对象；原 render
                    # 照常被调用，返回值透传
                    self.assertTrue(await page.evaluate("() => window.turnstile === window.__apiObject"))
                    self.assertEqual(await page.evaluate("() => [window.r1, window.__stubCalls]"),
                                     ["id-w1", ["w1"]])
                    # 同一对象上再渲染一个 widget（如弹窗重开）
                    await page.evaluate("""() => {
                        window.w2cb = (t) => window.__stubCalls.push('cb2:' + t);
                        window.r2 = window.turnstile.render(document.getElementById('w2'), {
                            sitekey: '0x4AAAAAAAtwo', callback: window.w2cb });
                    }""")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([w["seq"] for w in state["widgets"]], [1, 2])
                    self.assertTrue(all(w["visible"] for w in state["widgets"]))
                    self.assertEqual(await page.evaluate("() => window.r2"), "id-w2")
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-1")
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 2))
                    self.assertEqual(await page.evaluate("() => window.__stubCalls"),
                                     ["w1", "w2", "cb2:tok-1"])
                    # getResponse 透传：没喂过的 widget 读官方实现；喂过的 widget（含不传 id
                    # 时「最新喂过的那个」）读得到喂进去的 token——轮询 getResponse 取 token 的应用
                    await page.evaluate("() => { window.__real.tokens['id-w1'] = 'real-token'; }")
                    self.assertEqual(await page.evaluate(
                        "() => [window.turnstile.getResponse('id-w1'), window.turnstile.getResponse('id-w2'),"
                        " window.turnstile.getResponse()]"),
                        ["real-token", "tok-1", "tok-1"])
                    # 已从 DOM 摘掉的 widget 不再是候选；剩下的 w1 被隐藏时仍兜底选它
                    await page.evaluate("() => document.getElementById('w2').remove()")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([w["seq"] for w in state["widgets"]], [1])
                    await page.evaluate("() => { document.getElementById('w1').style.display = 'none'; }")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([w["visible"] for w in state["widgets"]], [False])
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-2")
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 1))
                    # 其它 widget 上喂过的旧 token 一并清掉
                    self.assertEqual(await page.evaluate(
                        "() => [window.turnstile.getResponse('id-w1'), window.turnstile.getResponse('id-w2')]"),
                        ["tok-2", ""])
                    # 应用 reset widget 后，喂进去的旧 token 读不到（回落到官方实现）
                    await page.evaluate("() => window.turnstile.reset('id-w1')")
                    self.assertEqual(await page.evaluate("() => window.turnstile.getResponse('id-w1')"), "")
                    # 容器是 id 字符串（Turnstile 也接受）：拿不到元素也照常记录，
                    # 可见性按 false，但没有可见 widget 时仍可兜底回填
                    await page.evaluate("""() => {
                        window.turnstile.render('w3', {
                            sitekey: '0x4AAAAAAAthree', callback: (t) => window.__stubCalls.push('cb3:' + t) });
                    }""")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([(w["seq"], w["visible"]) for w in state["widgets"]],
                                     [(1, False), (3, False)])
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-3")
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 3))
                    self.assertEqual(await page.evaluate("() => window.__stubCalls.slice(-1)"), ["cb3:tok-3"])
                    # 页面二次加载 api.js：window.turnstile 换成新对象、render 没包装 → 轮询
                    # 兜底补包，新对象上的 render 调用重新被记录
                    await page.evaluate(_insert_api_js())
                    await _wait_until_wrapped(page)
                    await page.evaluate("""() => {
                        window.r4 = window.turnstile.render(document.getElementById('w1'), {
                            sitekey: '0x4AAAAAAAfour', callback: () => {} });
                    }""")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([(w["seq"], w["sitekey"]) for w in state["widgets"]][-2:],
                                     [(4, "0x4AAAAAAAmrk"), (5, "0x4AAAAAAAfour")])
                    self.assertEqual(await page.evaluate("() => [window.r4, window.__stubCalls]"),
                                     ["id-w1", ["probe", "w1"]])
                    # 给了 seq 就只喂那个 widget（不同 widget 的 sitekey 不同，不能串）
                    await page.evaluate("""() => {
                        window.got = {};
                        window.turnstile.render(document.getElementById('w1'), {
                            sitekey: '0x4AAAAAAAa', callback: (t) => { window.got.a = t; } });
                        window.turnstile.render('w3', {
                            sitekey: '0x4AAAAAAAb', callback: (t) => { window.got.b = t; } });
                    }""")
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, ["tok-x", 6])
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 6))
                    self.assertEqual(await page.evaluate("() => window.got"), {"a": "tok-x"})
                    # 没带回调的 widget（应用靠 getResponse / 隐藏 input 取 token）：token 记在
                    # 它身上，getResponse 读得到
                    await page.evaluate("""() => {
                        window.turnstile.render(document.getElementById('w1'), { sitekey: '0x4AAAAAAAc' });
                    }""")
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, ["tok-nc", 8])
                    self.assertEqual((delivery["via"], delivery["seq"]), ("getResponse", 8))
                    self.assertEqual(await page.evaluate(
                        "() => [window.turnstile.getResponse('id-w1'), window.turnstile.getResponse()]"),
                        ["tok-nc", "tok-nc"])
                    self.assertEqual(page_errors, [])
                finally:
                    await browser.close()
            return True

        if not asyncio.run(scenario()):
            self.skipTest("no chromium/edge/chrome available for the JS hook test")

    def test_hook_covers_static_script_tag_and_late_arm_without_breaking_unwrapped_render(self):
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright

        async def scenario() -> bool:
            async with async_playwright() as p:
                browser = await _launch_browser(p)
                if browser is None:
                    return False
                try:
                    page = await browser.new_page()
                    page_errors = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)[:160]))
                    await page.add_init_script(cf_solver.TURNSTILE_HOOK_JS)
                    # ① 页面 HTML 里静态写的 api.js（defer）：DOMContentLoaded（capture）
                    #    时包装，赶在应用自己的 DOMContentLoaded 回调之前
                    await _open_local_page(
                        page, f"<div id='w' {_BOX}></div>",
                        script="document.addEventListener('DOMContentLoaded', () => {"
                               "  window.r = window.turnstile.render(document.getElementById('w'), {"
                               "    sitekey: '0x4AAAAAAAstat', callback: (t) => { window.got = t; } });"
                               "});",
                        before_script=f"<script src='{_CF_API}' defer></script>",
                    )
                    self.assertTrue(await page.evaluate("() => window.r"))
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([(w["sitekey"], w["hasCallback"]) for w in state["widgets"]],
                                     [("0x4AAAAAAAstat", True)])
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-stat")
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 1))
                    self.assertEqual(await page.evaluate("() => window.got"), "tok-stat")

                    # ② 挂钩晚于页面加载才装（arm 时 api 对象已存在）：立即包装已有对象
                    page = await browser.new_page()
                    await _open_local_page(page, f"<div id='w' {_BOX}></div>")
                    await page.evaluate("() => { window.turnstile = { render: () => 'late-raw' }; }")
                    self.assertEqual(await page.evaluate(cf_solver.TURNSTILE_HOOK_JS), "installed")
                    await page.evaluate("""() => {
                        window.token = '';
                        window.lateId = window.turnstile.render(document.getElementById('w'), {
                            sitekey: '0x4AAAAAAAlate', callback: (t) => { window.token = t; } });
                    }""")
                    self.assertEqual(await page.evaluate("() => window.lateId"), "late-raw")
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-late")
                    self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 1))
                    self.assertEqual(await page.evaluate("() => window.token"), "tok-late")

                    # ③ 已知边界：api 对象落地与首次 render 在同一任务里完成、中间没有任何
                    #    时机可插（真实页面不会这样，api.js 必经外部脚本加载）。这次 render
                    #    记录不到——调用方按「回调没抓到」不解、不花额度——但页面本身不受
                    #    影响，之后的 render 照常被记录。
                    page = await browser.new_page()
                    page.on("pageerror", lambda e: page_errors.append(str(e)[:160]))
                    await page.add_init_script(cf_solver.TURNSTILE_HOOK_JS)
                    await _open_local_page(page, f"<div id='w' {_BOX}></div>")
                    await page.evaluate("""() => {
                        window.turnstile = { render: () => 'unwrapped' };
                        window.preId = window.turnstile.render(document.getElementById('w'), {
                            sitekey: '0x4AAAAAAApre', callback: () => {} });
                    }""")
                    self.assertEqual(await page.evaluate("() => window.preId"), "unwrapped")
                    self.assertEqual((await page.evaluate(cf_solver.TURNSTILE_STATE_JS))["widgets"], [])
                    await _wait_until_wrapped(page)
                    await page.evaluate("""() => {
                        window.postId = window.turnstile.render(document.getElementById('w'), {
                            sitekey: '0x4AAAAAAApost', callback: () => {} });
                    }""")
                    self.assertEqual(await page.evaluate("() => window.postId"), "unwrapped")
                    state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                    self.assertEqual([w["sitekey"] for w in state["widgets"]],
                                     ["0x4AAAAAAAmrk", "0x4AAAAAAApost"])
                    self.assertEqual(page_errors, [])
                finally:
                    await browser.close()
            return True

        if not asyncio.run(scenario()):
            self.skipTest("no chromium/edge/chrome available for the JS hook test")

    def test_hook_handles_implicit_render_fallback(self):
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright

        async def scenario() -> bool:
            async with async_playwright() as p:
                browser = await _launch_browser(p)
                if browser is None:
                    return False
                try:
                    page = await browser.new_page()
                    await page.add_init_script(cf_solver.TURNSTILE_HOOK_JS)
                    await _open_local_page(
                        page,
                        # reCAPTCHA 容器排在前面：它的 6L… key 不能被当成 Turnstile sitekey
                        "<div class='g-recaptcha' data-sitekey='6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ'></div>"
                        "<div class='cf-turnstile' data-sitekey='0x4AAAAAAAimp' data-action='login'>"
                        "<input type='hidden' name='cf-turnstile-response' value=''></div>",
                    )
                    await page.evaluate("() => { window.got = []; window.onToken = (t) => window.got.push(t); }")
                    dom = await page.evaluate(cf_solver.TURNSTILE_DOM_PROBE_JS)
                    self.assertEqual((dom["sitekey"], dom["action"], dom["traces"]),
                                     ("0x4AAAAAAAimp", "login", 1))
                    self.assertEqual((await page.evaluate(cf_solver.TURNSTILE_STATE_JS))["widgets"], [])
                    # 隐式渲染：没有回调记录，走隐藏 input + data-callback 全局函数
                    await page.evaluate(
                        "() => document.querySelector('.cf-turnstile').setAttribute('data-callback', 'onToken')")
                    delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-imp")
                    self.assertEqual(delivery["via"], "data-callback")
                    value = await page.evaluate(
                        "() => document.querySelector('[name=cf-turnstile-response]').value")
                    self.assertEqual(value, "tok-imp")
                    self.assertEqual(await page.evaluate("() => window.got"), ["tok-imp"])
                finally:
                    await browser.close()
            return True

        if not asyncio.run(scenario()):
            self.skipTest("no chromium/edge/chrome available for the JS hook test")

    def test_hook_is_armed_before_page_scripts_on_cdp_attached_tab(self):
        """与 runner 同款接入：about:blank 标签页 → arm（init script）→ 导航。

        页面一加载就按 New API 的写法插入 api.js、在 onload 里首次 render——此刻挂钩
        必须已就位。起一个独立的临时 profile 无头 Chrome（自带调试端口），只连、只关
        自己开的标签页，不触碰 9222 常驻实例。
        """
        pytest.importorskip("playwright.async_api")
        from playwright.async_api import async_playwright

        exe = _system_chromium_exe()
        if exe is None:
            self.skipTest("no system chrome/edge for the CDP-attached test")

        async def scenario() -> bool:
            port = _free_port()
            with tempfile.TemporaryDirectory(prefix="cf-solver-cdp-") as profile:
                proc = subprocess.Popen(
                    [exe, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                     "--headless=new", "--no-first-run", "--no-default-browser-check",
                     "--disable-gpu", "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                try:
                    if not await _wait_cdp_port(port):
                        return False
                    async with async_playwright() as p:
                        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                        page = await browser.contexts[0].new_page()
                        try:
                            with solver_env():
                                self.assertTrue(await cf_solver.arm_turnstile_hook(page))
                            inline_script = (
                                "window.hookAtLoad = !!(window.__cfSolverHook && window.__cfSolverHook.installed);"
                                "window.tokens = [];"
                                "const s = document.createElement('script');"
                                f"s.src = '{_CF_API}';"
                                "s.async = true; s.defer = true;"
                                "s.onload = () => { window.turnstile.render(document.getElementById('w'), {"
                                "  sitekey: '0x4AAAAAAAcpt', callback: (t) => window.tokens.push(t) }); };"
                                "document.head.appendChild(s);"
                            )
                            await _open_local_page(page, f"<div id='w' {_BOX}></div>", inline_script)
                            self.assertTrue(await page.evaluate("() => window.hookAtLoad"))
                            await page.wait_for_function("() => window.__cfSolverHook.widgets.length > 0")
                            state = await page.evaluate(cf_solver.TURNSTILE_STATE_JS)
                            self.assertEqual([(w["sitekey"], w["hasCallback"]) for w in state["widgets"]],
                                             [("0x4AAAAAAAcpt", True)])
                            delivery = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, "tok-cdp")
                            self.assertEqual((delivery["via"], delivery["seq"]), ("callback", 1))
                            self.assertEqual(await page.evaluate("() => window.tokens"), ["tok-cdp"])
                        finally:
                            await page.close()  # 只关自己开的标签页
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:  # pragma: no cover - 顽固进程
                        proc.kill()
            return True

        if not asyncio.run(scenario()):
            self.skipTest("headless chrome CDP endpoint did not come up")


class TestFlowWiring(unittest.TestCase):
    """三处既有流程的接线：被动优先 → 求解 → 原判定链路照旧。"""

    @contextlib.contextmanager
    def fast(self, **knobs):
        async def _sleep(_s):
            return None

        with solver_env(**knobs), mock.patch("asyncio.sleep", _sleep):
            yield

    @staticmethod
    def _ticking_clock():
        """时钟每次读数前进 100s：等待循环「瞬间」到期，且不会耗尽 side_effect。"""
        ticking = itertools.count(0.0, 100.0)
        return mock.patch.object(dom_helpers.time, "monotonic", side_effect=lambda: next(ticking))

    def test_wait_turnstile_token_asks_solver_after_passive_window(self):
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(return_value="pending")
        solved = cf_solver.SolverOutcome("solved", "turnstile", "solved")
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(cf_solver, "solve_page_turnstile",
                                  mock.AsyncMock(return_value=solved)) as solve:
            self.assertTrue(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=5.0)))
        solve.assert_awaited_once_with(page, stage="pre_click")

    def test_wait_turnstile_token_needs_no_solver_when_widget_self_clears(self):
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(side_effect=["pending", "ready"])
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=30.0), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve:
            self.assertTrue(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=60.0)))
        solve.assert_not_awaited()  # 被动路径先成功：一次额度都不花

    def test_wait_turnstile_token_falls_back_to_passive_wait_when_solver_fails(self):
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(return_value="pending")
        failed = cf_solver.SolverOutcome("failed", "turnstile", "boom")
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(cf_solver, "solve_page_turnstile",
                                  mock.AsyncMock(return_value=failed)) as solve, \
                self._ticking_clock():
            self.assertFalse(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=5.0)))
        solve.assert_awaited_once()

    def test_wait_turnstile_token_never_calls_solver_when_disabled(self):
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(return_value="pending")
        with self.fast(CF_SOLVER_ENABLED=False), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve, \
                self._ticking_clock():
            self.assertFalse(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=5.0)))
        solve.assert_not_awaited()

    def test_wait_turnstile_token_short_passive_window_is_capped_by_max_s(self):
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(return_value="pending")
        failed = cf_solver.SolverOutcome("failed", "turnstile", "boom")
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=600.0), \
                mock.patch.object(cf_solver, "solve_page_turnstile",
                                  mock.AsyncMock(return_value=failed)) as solve, \
                self._ticking_clock():
            self.assertFalse(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=5.0)))
        solve.assert_awaited_once()

    def test_wait_out_captcha_reports_acceptance_on_business_confirm_text(self):
        """喂入后拿到业务成功文本：记「站点接受」。"""
        page = mock.Mock()
        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=7)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0),                 mock.patch.object(confirm, "captcha_blocking", mock.AsyncMock(return_value=True)),                 mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)),                 mock.patch.object(confirm, "page_text",
                                  mock.AsyncMock(side_effect=["", "签到成功！获得 ¥0.0079"])),                 mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)),                 mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=solved)) as solve,                 mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()) as settle:
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=1.0))
        self.assertIsNone(result)
        solve.assert_awaited_once_with(page, stage="post_click")
        settle.assert_any_await(page, ok=True)

    def test_wait_out_captcha_merely_clearing_is_not_acceptance(self):
        """喂入后「验证码不再挡路」但没有业务确认：不算接受，裁决留给站点流程的最终结果。

        后端拒收时前端可能直接关弹窗报错——这时验证码确实「不挡路了」，记成接受的话
        连续拒收的熔断器永远不会触发，出口不匹配的 token 会一直烧额度。
        """
        page = mock.Mock()
        blocking = {"n": 0}

        async def captcha_blocking(_page):
            blocking["n"] += 1
            return blocking["n"] <= 2  # 求解前被挡；喂入后弹窗消失

        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=7)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0),                 mock.patch.object(confirm, "captcha_blocking", captcha_blocking),                 mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)),                 mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")),                 mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)),                 mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=solved)),                 mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()) as settle:
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=1.0))
        self.assertIsNone(result)
        settle.assert_not_awaited()

    def test_wait_out_captcha_does_not_solve_before_passive_window(self):
        page = mock.Mock()
        blocking = {"n": 0}
        clock = {"now": 0.0}

        async def captcha_blocking(_page):
            blocking["n"] += 1
            return blocking["n"] <= 3  # 第 3 次检查时已自愈

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=6.0), \
                mock.patch.object(confirm, "captcha_blocking", captcha_blocking), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve, \
                mock.patch.object(confirm.time, "monotonic", side_effect=lambda: clock["now"]):
            self.assertIsNone(asyncio.run(confirm.wait_out_captcha(page, max_s=40.0)))
        solve.assert_not_awaited()

    def test_wait_out_captcha_detects_rejected_token(self):
        page = mock.Mock()
        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=7)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(confirm, "captcha_blocking", mock.AsyncMock(return_value=True)), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=solved)), \
                mock.patch.object(cf_solver, "turnstile_re_rendered_after", mock.AsyncMock(return_value=True)), \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()) as settle:
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=1.0))
        self.assertEqual(result, "INTERACTIVE")
        settle.assert_any_await(page, ok=False)

    def test_wait_out_captcha_solver_extends_deadline_beyond_human_budget(self):
        """求解耗时不算进人工等待预算：喂入后应用还有 15s 发请求、渲染确认。"""
        page = mock.Mock()
        blocking = {"n": 0}
        clock = {"now": 0.0}

        async def captcha_blocking(_page):
            blocking["n"] += 1
            return blocking["n"] <= 3

        async def solve(*_a, **_k):
            clock["now"] += 30.0  # 求解花了 30s，远超 max_s=1s 的人工预算
            return cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=1)

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(confirm, "captcha_blocking", captcha_blocking), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", solve), \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()), \
                mock.patch.object(confirm.time, "monotonic", side_effect=lambda: clock["now"]):
            self.assertIsNone(asyncio.run(confirm.wait_out_captcha(page, max_s=1.0)))

    def test_wait_out_captcha_interactive_when_still_blocked_after_solve_window(self):
        """喂入后扩展的 15s 确认窗口也过了，弹窗仍在：如实报 INTERACTIVE，并计一次拒收。"""
        page = mock.Mock()
        clock = {"now": 0.0}

        async def captcha_blocking(_page):
            clock["now"] += 10.0  # 每次检查推进 10s，让扩展后的窗口自然到期
            return True

        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=1)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(confirm, "captcha_blocking", captcha_blocking), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=solved)) as solve, \
                mock.patch.object(cf_solver, "turnstile_re_rendered_after", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()) as settle, \
                mock.patch.object(confirm.time, "monotonic", side_effect=lambda: clock["now"]):
            self.assertEqual("INTERACTIVE", asyncio.run(confirm.wait_out_captcha(page, max_s=1.0)))
        solve.assert_awaited_once()
        settle.assert_any_await(page, ok=False)

    def test_wait_out_captcha_ignores_cf_clearance_while_awaiting_turnstile(self):
        """站点已挂 cf_clearance Cookie 时，点击后的显式 Turnstile 弹窗仍必须求解，不得 0s 误判通过。"""
        page = mock.Mock()
        awaiting_seq = ["widget", "widget", ""]
        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=1)

        async def fake_awaiting(_page, after_click=False):
            return awaiting_seq.pop(0) if awaiting_seq else ""

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0, CF_SOLVER_PROXY="http://p:1"), \
                mock.patch.object(cf_solver, "awaiting_token", side_effect=fake_awaiting), \
                mock.patch.object(confirm, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=True)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=solved)) as solve, \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()), \
                mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=10.0, after_click=True))
        self.assertIsNone(result)
        solve.assert_awaited_once()

    def test_wait_out_captcha_after_click_without_proxy_ignores_cf_clearance(self):
        """after_click=True 且未配 CF_SOLVER_PROXY 时，cf_clearance 同样不得跳过弹窗等待。"""
        page = mock.Mock()
        blocking = mock.AsyncMock(side_effect=[True, True, False])
        gate_cleared = mock.AsyncMock(return_value=True)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0, CF_SOLVER_PROXY=""), \
                mock.patch.object(confirm, "captcha_blocking", blocking), \
                mock.patch.object(confirm, "_cf_gate_cleared", gate_cleared), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()), \
                mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=10.0, after_click=True))
        self.assertIsNone(result)
        gate_cleared.assert_not_awaited()
        self.assertEqual(blocking.await_count, 3)

    def test_wait_out_captcha_after_click_false_ignores_stale_cf_clearance_until_rotated(self):
        """整页等待前已有旧 cf_clearance 时不提前放行，直到签发出新 Cookie 值。"""
        page = mock.Mock()
        page.url = "https://site.example/profile"
        cookie_seq = [
            [{"name": "cf_clearance", "value": "old_tok"}],
            [{"name": "cf_clearance", "value": "old_tok"}],
            [{"name": "cf_clearance", "value": "new_tok"}],
        ]
        page.context = mock.Mock()
        page.context.cookies = mock.AsyncMock(side_effect=cookie_seq)
        gate_cleared = mock.AsyncMock(return_value=True)
        page_text = mock.AsyncMock(return_value="")
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=99.0, CF_SOLVER_PROXY=""), \
                mock.patch.object(confirm, "page_url", mock.AsyncMock(return_value="https://site.example/profile")), \
                mock.patch.object(confirm, "captcha_blocking", mock.AsyncMock(return_value=True)), \
                mock.patch.object(confirm, "_cf_gate_cleared", gate_cleared), \
                mock.patch.object(confirm, "page_text", page_text), \
                mock.patch.object(confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()), \
                mock.patch.object(confirm.asyncio, "sleep", mock.AsyncMock()):
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=10.0, after_click=False))
        self.assertIsNone(result)
        gate_cleared.assert_awaited_once()
        self.assertEqual(page_text.await_count, 1)

    def test_wait_out_cloudflare_reloads_after_clearance_solved(self):
        page = mock.Mock()
        urls = iter(["https://site.example/profile", "https://site.example/profile"])
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0, CF_SOLVER_PROXY="http://p:1"), \
                mock.patch.object(sso, "page_url", mock.AsyncMock(side_effect=lambda p: next(urls))), \
                mock.patch.object(sso, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(sso, "is_cloudflare", mock.Mock(side_effect=[True, False])), \
                mock.patch.object(sso, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance",
                                  mock.AsyncMock(return_value=cf_solver.SolverOutcome(
                                      "solved", "cf_clearance", "ok"))) as solve:
            page.reload = mock.AsyncMock()
            result = asyncio.run(sso.wait_out_cloudflare(page, max_s=1.0))
        self.assertIsNone(result)
        solve.assert_awaited_once_with(page, "https://site.example/profile")
        page.reload.assert_awaited_once_with(wait_until="commit", timeout=cfg.GOTO_TIMEOUT_MS)

    def test_wait_out_cloudflare_does_not_reload_when_clearance_not_solved(self):
        page = mock.Mock()
        skipped = cf_solver.SolverOutcome("skipped", "cf_clearance", "no proxy")
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(sso, "page_url", mock.AsyncMock(return_value="https://s.example/")), \
                mock.patch.object(sso, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(sso, "is_cloudflare", mock.Mock(side_effect=[True, False])), \
                mock.patch.object(sso, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance",
                                  mock.AsyncMock(return_value=skipped)) as solve:
            page.reload = mock.AsyncMock()
            self.assertIsNone(asyncio.run(sso.wait_out_cloudflare(page, max_s=1.0)))
        solve.assert_awaited_once()
        page.reload.assert_not_awaited()

    def test_wait_out_cloudflare_without_proxy_never_calls_the_station(self):
        page = mock.Mock()
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0, CF_SOLVER_PROXY=""), \
                mock.patch.object(sso, "page_url", mock.AsyncMock(return_value="https://s.example/")), \
                mock.patch.object(sso, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(sso, "is_cloudflare", mock.Mock(side_effect=[True, False])), \
                mock.patch.object(sso, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve", mock.AsyncMock()) as station_call:
            page.reload = mock.AsyncMock()
            self.assertIsNone(asyncio.run(sso.wait_out_cloudflare(page, max_s=1.0)))
        station_call.assert_not_awaited()  # 无 proxy：clearance 自行跳过，站点零调用
        page.reload.assert_not_awaited()

    def test_checkin_on_page_arms_hook_and_always_releases_overrides(self):
        page = mock.Mock()

        async def inner(*_a, **_k):
            raise RuntimeError("site flow blew up")

        with solver_env(), \
                mock.patch.object(cf_solver, "arm_turnstile_hook", mock.AsyncMock(return_value=True)) as arm, \
                mock.patch.object(cf_solver, "release_page_overrides", mock.AsyncMock()) as release, \
                mock.patch.object(engine, "_checkin_on_page_inner", inner):
            with self.assertRaises(RuntimeError):
                asyncio.run(engine.checkin_on_page(page, mock.Mock()))
        arm.assert_awaited_once_with(page)
        release.assert_awaited_once_with(page)


@contextlib.contextmanager
def no_sleep():
    """asyncio.sleep 立即返回：等待循环靠页面状态翻转让出，不靠真实时间。"""
    async def _sleep(_s):
        return None

    with mock.patch("asyncio.sleep", _sleep):
        yield


@contextlib.contextmanager
def stepping_clock(step=0.2):
    """时钟每读一次前进 step 秒：等待循环不靠真实时间到期，也不会耗尽 side_effect。"""
    ticks = itertools.count(0.0, step)
    with mock.patch("time.monotonic", lambda: next(ticks)):
        yield


class _LateWidgetPage(_HookPage):
    """点击后弹「安全验证」的页面 double：api.js 已插入，到 ``render_at``（假时钟）控件才渲染。

    与 anytoken 实测一致（2026-12-14）：点击 → 不带 token 的请求被拒 → 弹窗 → 此时才
    插 api.js → 渲染控件；``captcha_blocking`` 全程为 False。
    """

    def __init__(self, clock, render_at):
        super().__init__()
        self.clock = clock
        self.render_at = render_at

    async def evaluate(self, js, arg=None):
        if js is cf_solver.TURNSTILE_STATE_JS:
            self.clock["now"] += 0.5  # 每读一次页面状态，时间往前走
            self.state = {"hooked": True, "apiSeen": 1,
                          "widgets": [_widget()] if self.clock["now"] >= self.render_at else []}
        if js is cf_solver.TURNSTILE_LOADING_JS:
            return {"api": True, "hasApi": self.clock["now"] >= self.render_at}
        return await super().evaluate(js, arg)


def _modal_not_blocking():
    """confirm 模块里与页面打交道的桩：``captcha_blocking`` 恒 False（anytoken 形态）。"""
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(
        confirm, "captcha_blocking", mock.AsyncMock(return_value=False)))
    stack.enter_context(mock.patch.object(
        confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)))
    stack.enter_context(mock.patch.object(
        confirm, "try_click_challenge_widgets", mock.AsyncMock(return_value=False)))
    return stack


class TestPostClickTurnstileModal(unittest.TestCase):
    """点击后才懒加载的 Turnstile 验证弹窗（New API 系签到）：等控件渲染完再交给打码站。"""

    @contextlib.contextmanager
    def fast(self, **knobs):
        async def _sleep(_s):
            return None

        # 点击后的懒加载弹窗只在配了同出口 CF_SOLVER_PROXY 时才交给打码站（见下方闸门测试）
        with solver_env(CF_SOLVER_PROXY="http://same-exit:1", **knobs), \
                mock.patch("asyncio.sleep", _sleep):
            yield

    def test_lazy_modal_path_requires_same_exit_proxy(self):
        """New API 的 siteverify 带 remoteip：不同出口解出的 token 必被拒，不配代理就不买。"""
        page = _HookPage()
        adapter = engine.SiteAdapter("A", "https://a.example/profile", kind="newapi_profile",
                                     already_selectors=["done"])
        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=1)
        with solver_env(CF_SOLVER_PROXY=""), _modal_not_blocking(), \
                mock.patch.object(engine, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")), \
                mock.patch.object(engine, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(cf_solver, "solve_page_turnstile",
                                  mock.AsyncMock(return_value=solved)) as solve:
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))  # 点击触发的验证控件确实在等 token
            self.assertEqual("widget", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))
            self.assertFalse(asyncio.run(engine._postclick_blocked(page, adapter)))
            self.assertIsNone(asyncio.run(
                confirm.wait_out_captcha(page, max_s=20.0, after_click=True)))
        solve.assert_not_awaited()

    def test_awaiting_token_only_counts_widgets_rendered_after_the_click(self):
        page = _HookPage(widgets=[_widget(seq=1)])  # 页面自带的常驻 widget
        with self.fast():
            asyncio.run(cf_solver.note_cta_click(page))  # 点击时的基线 = 1
            self.assertEqual("", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))
            page.state["widgets"].append(_widget(seq=2))  # 这次点击才触发的验证控件
            self.assertEqual("widget", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))
            page.state["widgets"][-1] = _widget(seq=3, hasCallback=False)  # 应用不是在等回调
            self.assertEqual("", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))

    def test_awaiting_token_reports_api_js_still_loading(self):
        page = _HookPage(loading={"api": True, "hasApi": False})
        with self.fast():
            self.assertEqual("loading", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))
            page.loading = {"api": True, "hasApi": True}  # 加载完了、也没人在等：不算
            self.assertEqual("", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))

    def test_post_click_wait_enters_when_only_the_modal_awaits_a_token(self):
        """anytoken 形态：``captcha_blocking`` 全程 False，靠「点击后才渲染的控件」进入等待并求解。"""
        page = _HookPage()
        solved = cf_solver.SolverOutcome("solved", "turnstile", "ok", seq=1)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0), _modal_not_blocking(), \
                mock.patch.object(confirm, "page_text",
                                  mock.AsyncMock(side_effect=["", "签到成功！获得 ¥1"])), \
                mock.patch.object(cf_solver, "solve_page_turnstile",
                                  mock.AsyncMock(return_value=solved)) as solve:
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))
            self.assertIsNone(asyncio.run(
                confirm.wait_out_captcha(page, max_s=20.0, after_click=True)))
        solve.assert_awaited_once_with(page, stage="post_click")

        # 同一页面不带 after_click（点击前的语义）：常驻被动 widget 不是人工闸，不进等待
        page = _HookPage(widgets=[_widget(seq=1)])
        with self.fast(), _modal_not_blocking(), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve:
            self.assertIsNone(asyncio.run(confirm.wait_out_captcha(page, max_s=20.0)))
        solve.assert_not_awaited()

    def test_post_click_wait_waits_for_late_widget_then_solves_once(self):
        """Cloudflare 慢：api.js 第 12s 才加载完。等控件渲染出来再买，且只买这一枚。"""
        clock = {"now": 0.0}
        page = _LateWidgetPage(clock, render_at=12.0)
        bought_at = []

        async def text(*_a, **_k):
            clock["now"] += 1.0
            return "签到成功！获得 ¥1" if bought_at else ""

        async def solve(*_a, **_k):
            bought_at.append(clock["now"])
            clock["now"] += 2.0  # 求解花了 2s
            return {"token": "bought-token", "_base": "stub"}

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=6.0, CF_SOLVER_RENDER_WAIT_S=30.0), \
                _modal_not_blocking(), \
                mock.patch.object(confirm, "page_text", text), \
                mock.patch.object(cf_solver, "solve", solve), \
                mock.patch.object(time, "monotonic", lambda: clock["now"]):
            asyncio.run(cf_solver.note_cta_click(page))
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=5.0, after_click=True))
        self.assertIsNone(result)
        self.assertEqual(len(bought_at), 1)
        self.assertGreaterEqual(bought_at[0], 12.0)  # 控件渲染之前一枚都不买
        self.assertEqual(page.delivered, ["bought-token"])
        self.assertGreaterEqual(cf_solver.charged_seconds(page), 10.0)  # 等加载 + 求解

    def test_post_click_wait_gives_up_at_render_budget_without_buying(self):
        clock = {"now": 0.0}
        page = _LateWidgetPage(clock, render_at=10 ** 9)
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=0.0, CF_SOLVER_RENDER_WAIT_S=8.0), \
                _modal_not_blocking(), \
                mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")), \
                mock.patch.object(cf_solver, "solve", mock.AsyncMock()) as solve, \
                mock.patch.object(time, "monotonic", lambda: clock["now"]):
            asyncio.run(cf_solver.note_cta_click(page))
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=5.0, after_click=True))
        self.assertIsNone(result)  # 弹窗不挡签到按钮：按既有语义不算 INTERACTIVE
        solve.assert_not_awaited()  # 控件没渲染出来，一枚都不买
        self.assertLess(clock["now"], 10.0)  # 到渲染预算（8s）就收手
        self.assertGreaterEqual(cf_solver.charged_seconds(page), 1.0)  # 等加载记在打码站账上
        self.assertEqual(cf_solver._page_state(page).solver_depth, 0)  # 没有挂着没结的账

    def test_postclick_blocked_ignores_standalone_widgets_disabled_solver_and_done_pages(self):
        page = _HookPage(widgets=[_widget(seq=1)])
        adapter = engine.SiteAdapter("A", "https://a.example/profile", kind="newapi_profile",
                                     already_selectors=["done"])
        with self.fast(), \
                mock.patch.object(engine, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(engine, "page_text", mock.AsyncMock(return_value="")) as text, \
                mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")) as done:
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=2))
            self.assertTrue(asyncio.run(engine._postclick_blocked(page, adapter)))
            page.state["widgets"].pop()  # 只剩点击前就有的常驻 widget
            self.assertFalse(asyncio.run(engine._postclick_blocked(page, adapter)))
            page.state["widgets"].append(_widget(seq=2))
            with solver_env(CF_SOLVER_ENABLED=False):
                self.assertFalse(asyncio.run(engine._postclick_blocked(page, adapter)))
            # 签到其实已经成功（成功文案 / 已签到状态）：页面上留着控件也不进去买 token
            text.return_value = "签到成功！获得 ¥1"
            self.assertFalse(asyncio.run(engine._postclick_blocked(page, adapter)))
            text.return_value = ""
            done.return_value = "今日已签到"
            self.assertFalse(asyncio.run(engine._postclick_blocked(page, adapter)))

    def test_click_flow_waits_after_the_click(self):
        adapter = engine.SiteAdapter("A", "https://a.example/profile", kind="newapi_profile",
                                     already_selectors=["done"])
        page = _HookPage()

        class Btn:
            async def click(self, **_kw):
                # 点击才触发：不带 token 的请求被拒 → 弹窗 → 控件渲染出来
                page.state["widgets"].append(_widget(seq=1))

        async def text(*_a, **_k):
            return "签到成功！获得 ¥1" if page.delivered else ""

        def fed(*_a, **_k):  # 模拟等待：等控件 → 打码站 → 经回调喂入
            page.delivered.append("bought-token")
            return None

        with self.fast(), \
                mock.patch.object(engine, "wait_turnstile_token", mock.AsyncMock(return_value=True)), \
                mock.patch.object(engine, "dismiss_obstructing_dialogs", mock.AsyncMock()), \
                mock.patch.object(engine, "maybe_select_fengwind_validity", mock.AsyncMock()), \
                mock.patch.object(engine, "handle_post_click_dialogs_if_needed", mock.AsyncMock()), \
                mock.patch.object(engine, "lucky_flip_if_needed", mock.AsyncMock(return_value=None)), \
                mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")), \
                mock.patch.object(engine, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(engine, "page_text", text), \
                mock.patch.object(engine, "wait_out_captcha", mock.AsyncMock(side_effect=fed)) as wait:
            result = asyncio.run(engine._click_cta_and_confirm(
                page, Btn(), "button", adapter,
                engine.ActionEvidence(kind="dom_click", target="button"),
            ))
        self.assertTrue(result.ok)
        wait.assert_awaited_once_with(page, min(cfg.CAPTCHA_WAIT_S, 40.0), after_click=True)

    def test_solve_time_is_charged_to_the_page(self):
        page = _HookPage(widgets=[_widget()])

        async def slow_solve(*_a, **_k):
            # 200ms + 150ms 下界，留足 Windows 计时器分辨率误差(asyncio.sleep(0.05)
            # 实测在 windows-smoke 上只能量到 0.047s，0.05 下界会随机红)。
            await asyncio.sleep(0.2)
            return {"token": "t"}

        with solver_env(), mock.patch.object(cf_solver, "solve", slow_solve):
            outcome = asyncio.run(cf_solver.solve_page_turnstile(page, stage="test"))
            self.assertTrue(outcome.ok)
            self.assertGreaterEqual(cf_solver.charged_seconds(page), 0.15)

    def test_site_timeout_does_not_count_solver_time(self):
        page = _HookPage()
        with solver_env():
            async def flow():
                cf_solver._charge_begin(page)
                await asyncio.sleep(0.3)  # 远超 0.2s 的站点预算，但这是打码站的时间
                cf_solver._charge_end(page)
                return "done"

            self.assertEqual("done", asyncio.run(engine._run_site_with_timeout(flow(), 0.2, page)))

    def test_site_timeout_still_fires_without_solver_time(self):
        page = _HookPage()
        state = {"cancelled": False}

        async def flow():
            try:
                await asyncio.sleep(5)
            finally:
                state["cancelled"] = True

        with solver_env(), self.assertRaises(asyncio.TimeoutError):
            asyncio.run(engine._run_site_with_timeout(flow(), 0.1, page))
        self.assertTrue(state["cancelled"])

    def test_post_click_clicks_turnstile_start_button_immediately_and_avoids_paid_solve(self):
        """turnstile-retry.js 显式执行按钮：进等待立即点开始人机验证，自愈窗内通过则零调用打码站。"""
        clock = {"now": 0.0}
        page = _HookPage()
        start_clicked = {"ok": False}

        async def fake_start(_page):
            start_clicked["ok"] = True
            return True

        async def fake_awaiting(_page, after_click=False):
            return "" if start_clicked["ok"] else "widget"

        async def fake_text(*_a, **_k):
            clock["now"] += 0.5
            return "签到成功！获得 $0.25" if start_clicked["ok"] else ""

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=6.0), \
                _modal_not_blocking(), \
                mock.patch.object(confirm, "try_click_turnstile_start_button", fake_start), \
                mock.patch.object(cf_solver, "awaiting_token", fake_awaiting), \
                mock.patch.object(confirm, "page_text", fake_text), \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve, \
                mock.patch.object(confirm.time, "monotonic", lambda: clock["now"]):
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=30.0, after_click=True))
        self.assertIsNone(result)
        self.assertTrue(start_clicked["ok"])
        solve.assert_not_awaited()

    def test_wait_out_captcha_preserves_remaining_budget_and_clicks_widgets_after_solver_timeout(self):
        """打码站超时/失败时把求解占用的时间补回本地等待预算，并允许挑战控件继续尝试。"""
        clock = {"now": 0.0}
        page = _HookPage()
        widget_clicks = []

        async def fake_solve(_page, stage="post_click"):
            clock["now"] += 60.0  # 打码站等待 60s 后超时
            return cf_solver.SolverOutcome("failed", "turnstile", "pigeonw_timeout", elapsed_s=60.0)

        async def fake_widget_click(_page):
            widget_clicks.append(clock["now"])
            return True

        async def fake_awaiting(_page, after_click=False):
            return "" if widget_clicks else "widget"

        async def fake_text(*_a, **_k):
            clock["now"] += 1.0
            return "签到成功！获得 $0.25" if widget_clicks else ""

        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=6.0), \
                mock.patch.object(confirm, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "_cf_gate_cleared", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "try_click_turnstile_start_button", mock.AsyncMock(return_value=False)), \
                mock.patch.object(confirm, "try_click_challenge_widgets", fake_widget_click), \
                mock.patch.object(cf_solver, "awaiting_token", fake_awaiting), \
                mock.patch.object(confirm, "page_text", fake_text), \
                mock.patch.object(cf_solver, "solve_page_turnstile", fake_solve), \
                mock.patch.object(confirm.time, "monotonic", lambda: clock["now"]):
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=30.0, after_click=True))
        self.assertIsNone(result)
        self.assertEqual(len(widget_clicks), 1)
        self.assertGreaterEqual(widget_clicks[0], 66.0)

    def test_wait_turnstile_token_triggers_start_button_when_pending(self):
        """点击前常驻 Turnstile 若使用 turnstile-retry.js，pending 态先点开始按钮再轮询。"""
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(side_effect=["pending", "ready"])
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=30.0), \
                mock.patch.object(dom_helpers, "try_click_turnstile_start_button",
                                  mock.AsyncMock(return_value=True)) as start_btn, \
                mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock()) as solve:
            self.assertTrue(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=12.0)))
        start_btn.assert_awaited_once_with(page)
        solve.assert_not_awaited()

    def test_awaiting_token_stops_when_inline_widget_already_has_token(self):
        """loxo/ajimage 形态：内嵌 Turnstile 通过后容器仍在 DOM，一旦 hasToken=True 就不再判 awaiting。"""
        page = _HookPage(widgets=[{**_widget(seq=1), "hasToken": True}])
        with self.fast():
            self.assertEqual("", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))
            page.state["widgets"][0]["hasToken"] = False
            self.assertEqual("widget", asyncio.run(cf_solver.awaiting_token(page, after_click=True)))

    def test_wait_turnstile_token_rechecks_after_solver_timeout(self):
        """打码站 pre_click 超时 60s 后，仍继续用剩余预算轮询并在浏览器已出 token 时放行。"""
        clock = {"now": 0.0}
        states = iter(["pending", "pending", "ready"])
        page = mock.Mock()

        async def fake_eval(*_a, **_k):
            clock["now"] += 1.0
            return next(states, "ready")

        async def fake_solve(*_a, **_k):
            clock["now"] += 60.0
            return cf_solver.SolverOutcome("failed", "turnstile", "pigeonw_timeout", elapsed_s=60.0)

        page.evaluate = fake_eval
        with self.fast(CF_SOLVER_PASSIVE_WAIT_S=1.0), \
                mock.patch.object(dom_helpers, "try_click_turnstile_start_button", mock.AsyncMock(return_value=False)), \
                mock.patch.object(cf_solver, "solve_page_turnstile", fake_solve), \
                mock.patch.object(dom_helpers.time, "monotonic", lambda: clock["now"]):
            self.assertTrue(asyncio.run(dom_helpers.wait_turnstile_token(page, max_s=12.0)))

    def test_turnstile_probe_recognizes_loading_script_and_container_before_hidden_input(self):
        """loxo/ajimage 异步挂载 Turnstile：hidden input 尚未生成前，loading 脚本或容器也算 pending。"""
        probe = dom_helpers._TURNSTILE_TOKEN_PROBE
        self.assertIn(".turnstile-container", probe)
        self.assertIn("typeof window.turnstile === 'undefined'", probe)

    def test_wait_cta_ready_if_disabled_waits_for_turnstile_unlock(self):
        """ajimage 形态：按钮初始 disabled 等 Turnstile，解锁后返回空串放行点击而非强点 disabled。"""
        clock = {"now": 0.0}
        state = {"disabled": True, "probe": "pending"}
        page = mock.Mock()
        page.evaluate = mock.AsyncMock(side_effect=lambda *_a, **_k: state["probe"])

        class Btn:
            async def is_disabled(self):
                return state["disabled"]

        async def fake_wait_ts(*_a, **_k):
            state["probe"] = "ready"
            state["disabled"] = False
            return True

        with self.fast(), \
                mock.patch.object(dom_helpers, "already_done", mock.AsyncMock(return_value="")), \
                mock.patch.object(dom_helpers, "wait_turnstile_token", fake_wait_ts), \
                mock.patch.object(dom_helpers.time, "monotonic", lambda: clock["now"]):
            res = asyncio.run(dom_helpers.wait_cta_ready_if_disabled(page, Btn(), ["done"]))
        self.assertEqual(res, "")
        self.assertFalse(state["disabled"])

    def test_click_flow_reclicks_live_cta_without_reload_after_captcha_clears(self):
        """loxo/ajimage 形态：点击过早触发后置人机等待，通过后不重载丢 token，直接点亮按钮完成签到。"""
        adapter = engine.SiteAdapter("loxo", "https://loxo.cc/check-in", kind="browser",
                                     sign_selectors=['button[data-testid="check-in-button"]'],
                                     already_selectors=['[data-testid="check-in-today-done"]'])
        page = _HookPage()
        page.goto = mock.AsyncMock()
        clicks = []
        solved = {"done": False}

        class Btn:
            async def is_disabled(self):
                return False

            async def click(self, **_kw):
                clicks.append(solved["done"])

        async def fake_wait_out(*_a, **_k):
            solved["done"] = True
            return None

        async def fake_text(*_a, **_k):
            # 第一次点击在 Turnstile 前未产生确认；第二次（无重载直点）后产生确认
            return "今日已签到" if (len(clicks) >= 2 and solved["done"]) else ""

        with self.fast(), \
                mock.patch.object(engine, "wait_turnstile_token", mock.AsyncMock(return_value=True)), \
                mock.patch.object(engine, "wait_cta_ready_if_disabled", mock.AsyncMock(return_value="")), \
                mock.patch.object(engine, "dismiss_obstructing_dialogs", mock.AsyncMock()), \
                mock.patch.object(engine, "maybe_select_fengwind_validity", mock.AsyncMock()), \
                mock.patch.object(engine, "handle_post_click_dialogs_if_needed", mock.AsyncMock()), \
                mock.patch.object(engine, "lucky_flip_if_needed", mock.AsyncMock(return_value=None)), \
                mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")), \
                mock.patch.object(engine, "captcha_blocking", mock.AsyncMock(return_value=False)), \
                mock.patch.object(engine, "page_text", fake_text), \
                mock.patch.object(engine, "wait_out_captcha", fake_wait_out), \
                mock.patch.object(engine, "wait_for_any_visible",
                                  mock.AsyncMock(return_value=(Btn(), 'button[data-testid="check-in-button"]'))):
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))
            result = asyncio.run(engine._click_cta_and_confirm(
                page, Btn(), 'button[data-testid="check-in-button"]', adapter,
                engine.ActionEvidence(kind="dom_click", target='button[data-testid="check-in-button"]'),
            ))
        self.assertTrue(result.ok)
        self.assertEqual(clicks, [False, True])
        page.goto.assert_not_awaited()  # 绝不重载销毁刚解出的 Turnstile token


class _FlowLocator:
    """darkforger 流程的 locator 桩：可见性随 state 翻转，点「确认签到」算提交。"""

    def __init__(self, sel, page):
        self.sel = sel
        self.page = page

    @property
    def first(self):
        return self

    async def _visible(self):
        state = self.page.state
        if "使用 Linux.do" in self.sel:
            return False
        if "今日已签到" in self.sel:
            return state["submitted"]
        if "验证并签到" in self.sel:
            return not state["submitted"]
        return True

    async def count(self):
        return 1 if await self._visible() else 0

    async def is_visible(self, timeout=800):
        return await self._visible()

    async def wait_for(self, state="visible", timeout=6000):
        return True

    async def click(self, **kw):
        self.page.clicks.append(self.sel)
        if "确认签到" in self.sel or "verification-submit" in self.sel:
            self.page.state["submitted"] = True


class _HiddenLocator:
    """cross 流程里的登录 / 签到按钮：一律不存在。"""

    @property
    def first(self):
        return self

    async def count(self):
        return 0


class _DarkforgerPage:
    """darkforger 的 page double：提交按钮要等 token 喂进应用（fed）才放开。"""

    url = "https://welfare.darkforger.com/#/checkin"

    def __init__(self, *, confirm_on_submit=True):
        self.state = {"submitted": False, "fed": False}
        self.clicks = []
        self.probes = 0
        self.probes_when_fed = None
        self.confirm_on_submit = confirm_on_submit

    async def goto(self, *a, **k):
        return None

    def locator(self, sel):
        return _FlowLocator(sel, self)

    async def evaluate(self, expr, arg=None, *a, **k):
        if expr is cf_solver.TURNSTILE_STATE_JS:
            return {"hooked": True, "widgets": [_widget(seq=1, sitekey="0x4AAAAAADark")], "apiSeen": 1}
        if expr is cf_solver.TURNSTILE_DELIVER_JS:
            self.state["fed"] = True
            self.probes_when_fed = self.probes
            return {"via": "callback", "seq": 1}
        if "verification-submit" in expr:
            self.probes += 1
            return {"found": True, "disabled": not self.state["fed"], "text": "确认签到"}
        if "toast" in expr:
            return "签到成功！已获得 5.00 额度" if (self.state["submitted"] and self.confirm_on_submit) else ""
        return ""


class _CrossPage:
    """cross 的 page double：/api/info 可签到且启用验证码；签到脚本按次序返回结果。"""

    url = "https://newapi-checkin.keungliang.dpdns.org/"

    def __init__(self, script_results, *, widget_needs_token=True, landed=True):
        self.info = {"logged_in": True, "can_checkin": True, "quota": 1, "quota_threshold": 5,
                     "captcha": {"enabled": True, "site_key": "0x4AAAAAAAcross"}, "pow": {"enabled": False}}
        self.script_results = list(script_results)
        self.script_runs = 0
        self.widget_needs_token = widget_needs_token
        self.landed = landed

    async def goto(self, *a, **k):
        return None

    def locator(self, sel):
        return _HiddenLocator()

    async def evaluate(self, expr, arg=None, *a, **k):
        if expr is cf_solver.TURNSTILE_STATE_JS:
            return {"hooked": True, "apiSeen": 1,
                    "widgets": [_widget(seq=1, sitekey="0x4AAAAAAAcross", hasCallback=False)]}
        if expr is cf_solver.TURNSTILE_DELIVER_JS:
            return {"via": "getResponse", "seq": 1}
        if "solvePoW" in expr:  # 签到脚本（站点前端自己的 PoW + 提交）
            self.script_runs += 1
            return self.script_results[min(self.script_runs - 1, len(self.script_results) - 1)]
        if "captcha-widget" in expr:  # _cross_ensure_captcha_widget
            return self.widget_needs_token
        if ".json()).can_checkin" in expr:  # 落账复核（True = 已落账）
            return self.landed
        return self.info  # 流程开头的 /api/info


_CROSS_REJECTED = {"error": "PoW task acquisition failed", "task": {"error": "captcha token required"}}


class TestCustomFlowWiring(unittest.TestCase):
    """自建流程的两处接线（cross / darkforger）：被动路径失败后白鸽才介入，原判定链路照旧。

    走的是真实 ``solve_page_turnstile``（打码站用桩），从被动失败 → 求解 → 喂入 →
    站点自己的代码提交 → 裁决回报一整条链。
    """

    @staticmethod
    def _cross_adapter():
        return spin_and_web.SiteAdapter(name="cross", url=_CrossPage.url, kind="cross", ready_rounds=2)

    @staticmethod
    def _darkforger_adapter():
        return spin_and_web.SiteAdapter(
            name="darkforger", url=_DarkforgerPage.url, kind="darkforger",
            sign_selectors=['button:has-text("验证并签到")', 'button:has-text("确认签到")'],
            already_selectors=['button:has-text("今日已签到")'], ready_rounds=2,
        )

    # ── cross ──────────────────────────────────────────────────────────────

    def test_cross_feeds_solved_token_then_reruns_site_script(self):
        page = _CrossPage([_CROSS_REJECTED,
                           {"success": True, "checkinData": {"can_checkin": False, "leaderboard": []}}])
        with no_sleep(), solver_env(), station([ok_body(token="t")]) as calls:
            res = asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
        self.assertEqual((res.status, page.script_runs), ("OK", 2))
        self.assertIn("签到成功", res.detail)
        self.assertIn("[cf-solver:", res.detail)
        ((_, payload),) = calls
        self.assertEqual(payload["sitekey"], "0x4AAAAAAAcross")
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)  # 站点接受了 token

    def test_cross_weak_fallback_counts_verdict_from_api_info_recheck(self):
        """既有的弱兜底（响应形态不认识也算签到完成）不动；但喂过 token 时拿 /api/info
        复核是否真落账，只用于回报白鸽裁决——没落账就按拒收计，熔断器不被假成功骗过。"""
        weak = [_CROSS_REJECTED, {"success": True, "checkinData": {"message": "ok"}}]
        with no_sleep(), solver_env():
            page = _CrossPage(weak, landed=False)
            with station([ok_body(token="t")]):
                res = asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
            self.assertTrue(res.detail.startswith("签到完成"), res.detail)
            self.assertIn("[cf-solver:", res.detail)
            self.assertEqual((cf_solver.run_stats()["rejects"], cf_solver.run_stats()["solved"]), (1, 1))

            page = _CrossPage(weak, landed=True)
            with station([ok_body(token="t")]):
                asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
            # 第二次：/api/info 说落账了，接受；拒收计数不增
            self.assertEqual((cf_solver.run_stats()["rejects"], cf_solver.run_stats()["solved"]), (1, 2))

    def test_cross_keeps_original_behaviour_when_solver_disabled(self):
        page = _CrossPage([_CROSS_REJECTED])
        with solver_env(CF_SOLVER_ENABLED=False), no_sleep(), station([ok_body(token="t")]) as calls:
            res = asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
        self.assertEqual((res.status, res.reason, page.script_runs, calls),
                         ("FAIL", "checkin_failed", 1, []))
        self.assertEqual(res.detail, _CROSS_REJECTED["error"])

    def test_cross_does_not_buy_a_token_unnecessarily(self):
        """widget 上已经有 token（失败另有原因）或站点没启用验证码：都不该花额度。"""
        page = _CrossPage([_CROSS_REJECTED], widget_needs_token=False)
        with no_sleep(), solver_env(), station([ok_body(token="t")]) as calls:
            asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
        self.assertEqual((page.script_runs, calls), (1, []))

        page = _CrossPage([_CROSS_REJECTED])
        page.info["captcha"]["enabled"] = False
        with no_sleep(), solver_env(), station([ok_body(token="t")]) as calls:
            asyncio.run(spin_and_web.cross_checkin(page, self._cross_adapter()))
        self.assertEqual((page.script_runs, calls), (1, []))

    # ── darkforger ─────────────────────────────────────────────────────────

    def test_darkforger_solves_stuck_widget_then_submits_and_reports_acceptance(self):
        page = _DarkforgerPage()
        # 自愈窗口 10s：按钮卡住的头几轮探测必须先干等，不能上来就花额度
        with no_sleep(), stepping_clock(), \
                solver_env(CF_SOLVER_PASSIVE_WAIT_S=10.0), station([ok_body(token="t")]) as calls:
            res = asyncio.run(spin_and_web.darkforger_checkin(page, self._darkforger_adapter()))
        self.assertEqual((res.status, len(page.clicks)), ("OK", 2))
        self.assertIn("签到成功", res.detail)
        self.assertIn("[cf-solver:", res.detail)
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual(page.probes_when_fed, 10)
        stats = cf_solver.run_stats()
        self.assertEqual((stats["solved"], stats["rejects"]), (1, 0))

    def test_darkforger_without_solver_keeps_original_timeout_failure(self):
        page = _DarkforgerPage()
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_ENABLED=False), \
                station([ok_body(token="t")]) as calls:
            res = asyncio.run(spin_and_web.darkforger_checkin(page, self._darkforger_adapter()))
        self.assertEqual((res.status, res.reason, page.clicks, calls),
                         ("FAIL", "verification_timeout",
                          ['button.button.primary.wide:has-text("验证并签到"), button:has-text("验证并签到")'], []))
        self.assertEqual(res.detail, "Turnstile/PoW timeout (确认签到)")

    def test_darkforger_unconfirmed_submit_is_reported_as_rejected(self):
        page = _DarkforgerPage(confirm_on_submit=False)
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                station([ok_body(token="t")]):
            res = asyncio.run(spin_and_web.darkforger_checkin(page, self._darkforger_adapter()))
        self.assertEqual(res.reason, "no_confirm")
        self.assertEqual(cf_solver.run_stats()["rejects"], 1)

    def test_darkforger_solver_failure_falls_back_to_original_wait(self):
        page = _DarkforgerPage()
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                station([fail_body("pigeonw_timeout")]):
            res = asyncio.run(spin_and_web.darkforger_checkin(page, self._darkforger_adapter()))
        self.assertEqual(res.reason, "verification_timeout")
        self.assertIn("cf-solver: turnstile[darkforger_modal] failed: pigeonw_timeout", res.detail)
        self.assertEqual(len(page.clicks), 1)  # 没喂进去：不会去点提交


class TestRunLifecycle(unittest.TestCase):
    """每轮批次重置计数 / 熔断；收尾汇总把白鸽的账打出来。"""

    def test_run_resets_solver_state_at_batch_start(self):
        source = inspect.getsource(engine.run)
        self.assertLess(source.index("cf_solver.reset_run_state()"),
                        source.index('source = getattr(args, "source", "cli")'))
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([ok_body(token="t")]):
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=False))
            self.assertTrue(any(cf_solver.run_stats().values()))
        cf_solver.reset_run_state()
        self.assertEqual(cf_solver.run_stats(),
                         {"calls": 0, "solved": 0, "rejects": 0, "breaker_reason": "",
                          "self_calls": 0, "self_ok": 0, "self_breaker_reason": "",
                          "plan_remote": 0, "plan_local": 0})
        self.assertEqual(cf_solver.notes_for(page), [])

    def test_site_flow_end_settles_pending_verdict_from_final_result(self):
        """喂过 token 而站点没给明确裁决：站点流程收尾（checkin_on_page）按最终结果定。"""
        page = mock.Mock()
        failed = engine.fail_result("no_confirm", adapter="x", detail="d")
        results = iter([failed, failed, engine.ok_result("OK", adapter="x", detail="签到成功"), failed])

        async def inner(*_a, **_k):
            cf_solver._page_state(page).pending_verdict = True  # 上游流程喂了 token，没给裁决
            return next(results)

        with solver_env(),                 mock.patch.object(engine, "_checkin_on_page_inner", inner),                 mock.patch.object(cf_solver, "arm_turnstile_hook", mock.AsyncMock(return_value=True)),                 mock.patch.object(cf_solver, "release_page_overrides", mock.AsyncMock()) as release:
            out = [asyncio.run(engine.checkin_on_page(page, mock.Mock())) for _ in range(4)]
        self.assertEqual([r.status for r in out], ["FAIL", "FAIL", "OK", "FAIL"])
        # 失败 = 拒收；成功清零连败（所以三次里夹着一次成功不会熔断）；没喂 token 的轮次不记
        stats = cf_solver.run_stats()
        self.assertEqual((stats["rejects"], stats["breaker_reason"]), (3, ""))
        release.assert_awaited_with(page)

    def test_settle_from_result_is_a_noop_without_pending_verdict(self):
        with solver_env():
            asyncio.run(cf_solver.settle_from_result(mock.Mock(), engine.fail_result("x", adapter="x")))
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)

    def test_site_flow_never_fails_because_of_solver_bookkeeping(self):
        """白鸽只是可选增强：挂钩 / 记账出任何错，都不能把一次签到变成异常。

        2026-12-14 最终回归抓到的真回归：收尾裁决无条件查页面状态，而
        ``WeakKeyDictionary.get()`` 对不可弱引用的页面（裸 ``object()``）抛 TypeError，
        且求解器关闭时也照抛——一个既有用例因此变红。
        """
        done = engine.ok_result("OK", adapter="x", detail="签到成功")

        async def inner(*_a, **_k):
            return done

        adapter = engine.SiteAdapter("A", "https://a.example")
        page = object()  # 不可弱引用
        with mock.patch.object(engine, "_checkin_on_page_inner", inner):
            with solver_env(CF_SOLVER_ENABLED=False):
                self.assertIs(asyncio.run(engine.checkin_on_page(page, adapter)), done)
            with solver_env():
                self.assertIs(asyncio.run(engine.checkin_on_page(page, adapter)), done)
            with solver_env(),                     mock.patch.object(cf_solver, "arm_turnstile_hook",
                                      mock.AsyncMock(side_effect=RuntimeError("arm blew up"))) as arm,                     mock.patch.object(cf_solver, "settle_from_result",
                                      mock.AsyncMock(side_effect=RuntimeError("settle blew up"))) as settle,                     mock.patch.object(cf_solver, "release_page_overrides", mock.AsyncMock()) as release:
                self.assertIs(asyncio.run(engine.checkin_on_page(page, adapter)), done)
        arm.assert_awaited_once()
        settle.assert_awaited_once()
        release.assert_awaited_once()  # 出错也照常解除本页的 UA 覆盖

    def test_page_state_tolerates_non_weakrefable_pages(self):
        """页面状态的容器是 WeakKeyDictionary：不可弱引用的页面要退化成临时状态，不能抛。"""
        page = object()
        with solver_env():
            self.assertIsInstance(cf_solver._page_state(page), cf_solver._PageState)
            self.assertFalse(asyncio.run(cf_solver.has_pending_verdict(page)))
            asyncio.run(cf_solver.settle_from_result(page, engine.fail_result("x", adapter="x")))
            asyncio.run(cf_solver.settle_if_pending(page, ok=False))
        self.assertEqual(cf_solver.run_stats()["rejects"], 0)  # 临时状态没有待裁决，不乱计

    def test_summary_prints_solver_stats_only_when_it_ran(self):
        page = _HookPage(widgets=[_widget()])
        with solver_env(), station([ok_body(token="t")]):
            asyncio.run(cf_solver.solve_page_turnstile(page, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(page, ok=False))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            engine.print_run_summary([])
        self.assertIn("cf-solver: calls=1 fed=1 rejected=1", out.getvalue())
        self.assertNotIn("BREAKER", out.getvalue())

        cf_solver.reset_run_state()
        with solver_env():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                engine.print_run_summary([])
        self.assertNotIn("cf-solver", out.getvalue())  # 没调白鸽的轮次不添噪音

    def test_breaker_and_budget_skips_leave_a_note_on_the_page(self):
        with solver_env(CF_SOLVER_REJECT_BREAKER=1), station([ok_body(token="t")]) as calls:
            first = _HookPage(widgets=[_widget()])
            asyncio.run(cf_solver.solve_page_turnstile(first, stage="post_click"))
            asyncio.run(cf_solver.settle_if_pending(first, ok=False))
            blocked = _HookPage(widgets=[_widget()])
            outcome = asyncio.run(cf_solver.solve_page_turnstile(blocked, stage="post_click"))
        self.assertEqual((outcome.status, len(calls)), ("skipped", 1))
        self.assertIn("breaker open", outcome.detail)
        self.assertIn("breaker open", cf_solver.detail_suffix(blocked))  # 面板上看得出是被闸挡了


class TestSsoCloudflareWiring(unittest.TestCase):
    """SSO 点击穿越循环遇到 CF 质询页：被动窗口过后才换 cf_clearance，换到就重载再判。

    GitHub OAuth 循环走真实代码路径；LinuxDO 循环前置步骤太多（找 CTA、勾条款、弹窗
    跟踪），用源码契约确认它接的是同一个辅助函数。
    """
    _CF_URL = "https://github.com/login/oauth/authorize?client_id=x"

    def _github_loop(self, is_cloudflare, *, timeout=10_000.0):
        """跑真实的 GitHub OAuth 循环；``is_cloudflare(url, text)`` 决定页面是否还在质询页。"""
        page = mock.Mock()
        page.reload = mock.AsyncMock()
        replacements = {
            "page_text": mock.AsyncMock(return_value="Just a moment..."),
            "page_url": mock.AsyncMock(return_value=self._CF_URL),
            "is_cloudflare": is_cloudflare,
            "is_github_authorize_url": lambda url: True,
            "_is_github_login_page": lambda text, url="": False,
            "click_first_visible": mock.AsyncMock(return_value="button.authorize"),
        }
        with contextlib.ExitStack() as stack:
            for name, value in replacements.items():
                stack.enter_context(mock.patch.object(sso, name, value))
            status = asyncio.run(sso._try_github_oauth_locked(page, timeout=timeout))
        return status, page, replacements

    def test_github_loop_clears_wall_via_solver_then_authorizes(self):
        wall = {"on": True}

        async def clear_wall(target, url, **_k):
            wall["on"] = False  # 换到 cf_clearance 并重载后质询页消失
            return cf_solver.SolverOutcome("solved", "cf_clearance", "solved")

        solve = mock.AsyncMock(side_effect=clear_wall)
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance", solve):
            status, page, patched = self._github_loop(lambda url, text: wall["on"])
        self.assertEqual(status, "OK")
        solve.assert_awaited_once()
        self.assertEqual((solve.await_args.args[0], solve.await_args.args[1]), (page, self._CF_URL))
        page.reload.assert_awaited_once()
        patched["click_first_visible"].assert_awaited_once()  # 质询页消失后才去点授权

    def test_github_loop_waits_out_passive_window_before_spending(self):
        """自愈窗口内不调白鸽：质询页要是自己过了，一次额度都不花。"""
        polls = {"n": 0}

        def self_clearing(url, text):
            polls["n"] += 1
            return polls["n"] <= 6  # 头几次还在质询页，随后自愈

        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PASSIVE_WAIT_S=30.0), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance", mock.AsyncMock()) as solve:
            status, page, patched = self._github_loop(self_clearing)
        self.assertEqual(status, "OK")
        solve.assert_not_awaited()
        page.reload.assert_not_awaited()

    def test_github_loop_without_proxy_keeps_original_cf_failure(self):
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PROXY=""), \
                mock.patch.object(cf_solver, "solve", mock.AsyncMock()) as station_call:
            status, page, patched = self._github_loop(lambda url, text: True)
        self.assertEqual(status, "CLOUDFLARE")
        station_call.assert_not_awaited()  # clearance 绑定出口 IP：没配同出口代理就不买
        page.reload.assert_not_awaited()
        patched["click_first_visible"].assert_not_awaited()

    def test_github_loop_never_calls_solver_when_disabled(self):
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_ENABLED=False), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance", mock.AsyncMock()) as solve:
            status, page, patched = self._github_loop(lambda url, text: True)
        self.assertEqual(status, "CLOUDFLARE")
        solve.assert_not_awaited()

    def test_github_loop_solver_failure_tries_once_then_keeps_cf_failure(self):
        solve = mock.AsyncMock(return_value=cf_solver.SolverOutcome("failed", "cf_clearance", "boom"))
        with no_sleep(), stepping_clock(), solver_env(CF_SOLVER_PASSIVE_WAIT_S=0.0), \
                mock.patch.object(cf_solver, "solve_page_cf_clearance", solve):
            status, page, patched = self._github_loop(lambda url, text: True)
        self.assertEqual(status, "CLOUDFLARE")
        solve.assert_awaited_once()
        page.reload.assert_not_awaited()

    def test_clearance_helper_reports_failure_when_reload_fails(self):
        page = mock.Mock()
        page.reload = mock.AsyncMock(side_effect=RuntimeError("navigation aborted"))
        solved = cf_solver.SolverOutcome("solved", "cf_clearance", "solved")
        with mock.patch.object(cf_solver, "solve_page_cf_clearance", mock.AsyncMock(return_value=solved)):
            self.assertFalse(asyncio.run(sso._sso_cf_clearance(page, "https://site.example/login")))

    def test_linuxdo_sso_loop_is_wired_to_the_same_helper(self):
        source = inspect.getsource(sso._try_linuxdo_sso_locked)
        self.assertIn("if await _sso_cf_clearance(active, url):", source)
        self.assertIn("cf_solver.active()", source)  # 自铸不需要站 key：闸门放宽为 active()
        self.assertLess(source.index("cf_solver.active()"),
                        source.index('return "CLOUDFLARE"', source.index("CF on OAuth path")))
        # wait_out_cloudflare 与两个 SSO 循环共用同一条换 clearance 的路径
        self.assertIn("await _sso_cf_clearance(page, url)", inspect.getsource(sso.wait_out_cloudflare))


class TestCheckinResponseWatcher(unittest.TestCase):
    """CheckinResponseWatcher 按 HTTP 方法区分 GET 查询与 POST 提交响应。"""

    def test_get_never_confirms_without_checked_in_today_true(self):
        w = confirm.CheckinResponseWatcher()
        w.records = [
            {
                "url": "https://site.example/api/user/checkin?month=2026-12",
                "method": "GET",
                "status": 200,
                "body": {"success": True, "data": {"stats": {"checked_in_today": False}}},
                "done": True,
            }
        ]
        self.assertIsNone(w.verdict())

    def test_get_confirms_when_checked_in_today_is_true_including_none_outer_field(self):
        w = confirm.CheckinResponseWatcher()
        w.records = [
            {
                "url": "https://site.example/api/user/checkin?month=2026-12",
                "method": "GET",
                "status": 200,
                "body": {"success": True, "data": {"stats": {"checked_in_today": True}}},
                "done": True,
            }
        ]
        v = w.verdict()
        self.assertIsNotNone(v)
        self.assertEqual(v["method"], "GET")
        self.assertTrue(v["checked"])

        w2 = confirm.CheckinResponseWatcher()
        w2.records = [
            {
                "url": "https://site.example/api/user/checkin?month=2026-12",
                "method": "GET",
                "status": 200,
                "body": {"success": True, "data": {"checked_in_today": None, "stats": {"checked_in_today": True}}},
                "done": True,
            }
        ]
        v2 = w2.verdict()
        self.assertIsNotNone(v2)
        self.assertTrue(v2["checked"])

    def test_post_confirms_success_true_and_rejects_checked_false_or_failure(self):
        w_ok = confirm.CheckinResponseWatcher()
        w_ok.records = [
            {
                "url": "https://site.example/api/user/checkin",
                "method": "POST",
                "status": 200,
                "body": {"success": True, "message": "签到成功"},
                "done": True,
            }
        ]
        v = w_ok.verdict()
        self.assertIsNotNone(v)
        self.assertEqual(v["method"], "POST")
        self.assertEqual(v["status"], 200)
        self.assertTrue(v["success"])

        w_false_checked = confirm.CheckinResponseWatcher()
        w_false_checked.records = [
            {
                "url": "https://site.example/api/user/checkin",
                "method": "POST",
                "status": 200,
                "body": {"success": True, "data": {"checked_in_today": False}},
                "done": True,
            }
        ]
        self.assertIsNone(w_false_checked.verdict())

        w_fail = confirm.CheckinResponseWatcher()
        w_fail.records = [
            {
                "url": "https://site.example/api/user/checkin",
                "method": "POST",
                "status": 200,
                "body": {"success": False, "message": "failed"},
                "done": True,
            }
        ]
        self.assertIsNone(w_fail.verdict())
        self.assertIsNone(w_fail.balance_cap_verdict())

    def test_balance_cap_verdict_matches_bitwiseplus_message(self):
        from checkin_runner import confirm
        w = confirm.CheckinResponseWatcher()
        w.records = [
            {
                "url": "https://free.bitwiseplus.cc/api/user/checkin",
                "method": "POST",
                "status": 200,
                "body": {
                    "success": False,
                    "message": "余额超过 ¥18 时不能签到（签到后余额最多 ¥20），先用掉一些再来签到。",
                },
                "done": True,
            }
        ]
        self.assertIsNone(w.verdict())
        cap = w.balance_cap_verdict()
        self.assertIsNotNone(cap)
        self.assertIn("余额超过 ¥18", cap["message"])

        w_get = confirm.CheckinResponseWatcher()
        w_get.records = [{**w.records[0], "method": "GET"}]
        self.assertIsNone(w_get.balance_cap_verdict())

    def test_business_ineligible_verdict_matches_tokenrouter_message(self):
        from checkin_runner import confirm
        w = confirm.CheckinResponseWatcher()
        w.records = [
            {
                "url": "https://www.tokenrouter.tech/api/user/checkin",
                "method": "POST",
                "status": 200,
                "body": {
                    "success": False,
                    "message": "已用完累计 3 次免费签到机会，充值或兑换成功后可继续签到",
                },
                "done": True,
            }
        ]
        self.assertIsNone(w.verdict())
        self.assertIsNone(w.balance_cap_verdict())
        inelig = w.business_ineligible_verdict()
        self.assertIsNotNone(inelig)
        self.assertIn("免费签到机会", inelig["message"])

        w_get = confirm.CheckinResponseWatcher()
        w_get.records = [{**w.records[0], "method": "GET"}]
        self.assertIsNone(w_get.business_ineligible_verdict())

        # 日常已签完提示不能误判为 business_ineligible
        w_daily = confirm.CheckinResponseWatcher()
        w_daily.records = [{
            **w.records[0],
            "body": {"success": False, "message": "已用完今日免费签到次数，明天再来"},
        }]
        self.assertIsNone(w_daily.business_ineligible_verdict())

        # 5xx / 401 等非业务状态码不能被吞为 pending 业务拒绝
        for bad_status in (500, 502, 503, 401, True):
            w_err = confirm.CheckinResponseWatcher()
            w_err.records = [{**w.records[0], "status": bad_status}]
            self.assertIsNone(w_err.business_ineligible_verdict(), bad_status)


class TestStationTimeoutBreaker(unittest.TestCase):
    """连续 2 次 pigeonw_timeout/network 超时应熔断本轮求解器，避免拖死 17 个 Turnstile 站。"""

    def test_breaker_opens_after_two_consecutive_station_timeouts_and_resets_on_solve(self):
        cf_solver.reset_run_state()
        self.assertEqual(cf_solver._admit("turnstile"), "")
        cf_solver._record_station_failure("pigeonw_timeout")
        self.assertEqual(cf_solver._admit("turnstile"), "")
        cf_solver._record_station_failure("pigeonw_timeout")
        self.assertIn("breaker open", cf_solver._admit("turnstile"))
        # 成功后清零计数
        cf_solver.reset_run_state()
        cf_solver._record_station_failure("network")
        cf_solver._RUN.consecutive_station_failures = 0
        cf_solver._record_station_failure("timeout")
        self.assertEqual(cf_solver._admit("turnstile"), "")

    def test_empty_solver_payload_does_not_reset_breaker_counter(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        cf_solver.reset_run_state()
        cf_solver._record_station_failure("pigeonw_http_error", "HTTP_503: down")
        page = type("_P", (), {"url": "https://example.test/wallet"})()
        with (
            patch.object(cf_solver, "enabled", return_value=True),
            patch.object(cf_solver._cfg, "CF_SOLVER_PROXY", "http://u:p@1.2.3.4:8080"),
            patch.object(cf_solver._cfg, "CF_SELF_MINT_ENABLED", False),
            patch.object(cf_solver, "solve", new=AsyncMock(return_value={})),
        ):
            out = asyncio.run(cf_solver.solve_page_cf_clearance(page, "https://example.test/wallet"))
        self.assertEqual(out.status, "failed")
        self.assertEqual(cf_solver._RUN.consecutive_station_failures, 2)
        self.assertIn("breaker open", cf_solver._admit("cf_clearance"))

    def test_breaker_opens_on_http_503_and_backup_timeout_and_skips_socks_clearance(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        # 2026-12-28 cron 实证: pigeonw 返 HTTP 503 连刷 26 次未熔断
        cf_solver.reset_run_state()
        cf_solver._record_station_failure("pigeonw_http_error", "HTTP_503: no worker")
        self.assertEqual(cf_solver._admit("turnstile"), "")
        cf_solver._record_station_failure("pigeonw_http_error", "HTTP_503: no worker")
        self.assertIn("breaker open", cf_solver._admit("turnstile"))

        # turnstile_backup_timeout 同样熔断；单站 unsolvable 不误熔断
        cf_solver.reset_run_state()
        cf_solver._record_station_failure("pigeonw_unsolvable", "ERROR_CAPTCHA_UNSOLVABLE")
        cf_solver._record_station_failure("pigeonw_unsolvable", "ERROR_CAPTCHA_UNSOLVABLE")
        self.assertEqual(cf_solver._admit("turnstile"), "")
        cf_solver._record_station_failure("turnstile_backup_timeout", "timeout")
        cf_solver._record_station_failure("turnstile_backup_timeout", "timeout")
        self.assertIn("breaker open", cf_solver._admit("turnstile"))

        # socks5h 代理在 cf_clearance 付费通道前直接跳过，不白发 422 请求（自铸关着时整条链只剩
        # 付费站，所以整体 skipped；自铸开着时会在真实浏览器里铸——那条路由 TestSelfMintClearance
        # 用桩覆盖，这里必须关掉自铸，否则会去连本机真实的 9222 Chrome）
        cf_solver.reset_run_state()
        solve_mock = AsyncMock()
        page = type("_P", (), {"url": "https://mailhub.pigeonw.com/wallet"})()
        with (
            patch.object(cf_solver, "enabled", return_value=True),
            patch.object(cf_solver._cfg, "CF_SOLVER_PROXY", "socks5h://u:p@1.2.3.4:20840"),
            patch.object(cf_solver._cfg, "CF_SELF_MINT_ENABLED", False),
            patch.object(cf_solver, "solve", new=solve_mock),
        ):
            out = asyncio.run(cf_solver.solve_page_cf_clearance(page, "https://mailhub.pigeonw.com/wallet"))
        self.assertEqual(out.status, "skipped")
        self.assertIn("http/https", out.detail)
        self.assertEqual(solve_mock.await_count, 0)

    def test_post_click_wait_returns_interactive_when_lazy_modal_times_out(self):
        """2027-01-01/02 cron 实证: New API 懒加载 Turnstile 弹窗 captcha_blocking=False,
        超时退出时旧逻辑只看 captcha_blocking → 假报已清除(None + ok=True), 引致
        engine 重复点击 CTA 撞 120s timeout 或误报 no_confirm。"""
        import asyncio
        from unittest import mock
        from checkin_runner import confirm

        page = _HookPage()
        clock = {"now": 0.0}
        skipped = cf_solver.SolverOutcome("skipped", "turnstile", "breaker open (pigeonw_http_error)")

        async def _sleep(_s):
            clock["now"] += 2.0

        with (
            solver_env(CF_SOLVER_PROXY="http://same-exit:1", CF_SOLVER_PASSIVE_WAIT_S=0.0),
            _modal_not_blocking(),
            mock.patch.object(confirm, "page_text", mock.AsyncMock(return_value="")),
            mock.patch.object(cf_solver, "solve_page_turnstile", mock.AsyncMock(return_value=skipped)),
            mock.patch.object(cf_solver, "settle_if_pending", mock.AsyncMock()) as settle,
            mock.patch.object(confirm.time, "monotonic", side_effect=lambda: clock["now"]),
            mock.patch("asyncio.sleep", _sleep),
        ):
            asyncio.run(cf_solver.note_cta_click(page))
            page.state["widgets"].append(_widget(seq=1))
            result = asyncio.run(confirm.wait_out_captcha(page, max_s=3.0, after_click=True))
        self.assertEqual(result, "INTERACTIVE")
        settle.assert_any_await(page, ok=False)

    def test_wait_cta_ready_returns_interactive_when_awaiting_token_remains(self):
        """dom_helpers.wait_cta_ready_if_disabled 在 wait_out_captcha 返回后仍 awaiting_token
        时必须返回 INTERACTIVE, 不能只看 captcha_blocking 放行点击。"""
        import asyncio
        from unittest import mock
        from checkin_runner import dom_helpers

        class _Btn:
            async def is_disabled(self):
                return True

        page = _HookPage(widgets=[_widget(seq=1)])
        with (
            solver_env(CF_SOLVER_PROXY="http://same-exit:1"),
            mock.patch.object(dom_helpers, "already_done", mock.AsyncMock(return_value="")),
            mock.patch.object(dom_helpers, "captcha_blocking", mock.AsyncMock(return_value=False)),
            mock.patch.object(dom_helpers, "wait_out_captcha", mock.AsyncMock(return_value=None)),
            mock.patch.object(dom_helpers.cf_solver, "awaiting_token", mock.AsyncMock(return_value="widget")),
            mock.patch.object(page, "evaluate", mock.AsyncMock(return_value="none")),
        ):
            res = asyncio.run(dom_helpers.wait_cta_ready_if_disabled(page, _Btn(), []))
        self.assertEqual(res, "INTERACTIVE")

    def test_postclick_recovery_returns_interactive_when_lazy_modal_still_awaiting(self):
        """engine._click_cta_and_confirm 在 wait_out_captcha 返回 INTERACTIVE 后
        应立即返回 FAIL:interactive(带 cf-solver 备注), 不应重载或重试 CTA 拖满 120s。"""
        import asyncio
        from unittest import mock
        from checkin_core.models import ActionEvidence

        page = _HookPage()
        adapter = engine.SiteAdapter(
            "guxiaomo", "https://api.guxiaomo.site/wallet", kind="browser",
            sign_selectors=['button:has-text("立即签到")'], already_selectors=[],
        )

        class _Btn:
            async def click(self, **_k):
                return None

        async def _sleep(_s):
            return None

        with (
            solver_env(CF_SOLVER_PROXY="http://same-exit:1"),
            mock.patch.object(engine, "wait_turnstile_token", mock.AsyncMock(return_value=True)),
            mock.patch.object(engine, "dismiss_obstructing_dialogs", mock.AsyncMock()),
            mock.patch.object(engine, "arm_checkin_response_watcher", mock.AsyncMock(return_value=None)),
            mock.patch.object(engine, "disarm_checkin_response_watcher"),
            mock.patch.object(engine, "page_text", mock.AsyncMock(return_value="每日签到")),
            mock.patch.object(engine, "already_done", mock.AsyncMock(return_value="")),
            mock.patch.object(engine, "_postclick_blocked", mock.AsyncMock(return_value=True)),
            mock.patch.object(engine, "wait_out_captcha", mock.AsyncMock(return_value="INTERACTIVE")),
            mock.patch.object(engine, "wait_for_any_visible", mock.AsyncMock(return_value=(None, ""))) as rescan,
            mock.patch("asyncio.sleep", _sleep),
        ):
            cf_solver._note(page, "skipped: breaker open (pigeonw_http_error)")
            res = asyncio.run(
                engine._click_cta_and_confirm(
                    page, _Btn(), 'button:has-text("立即签到")', adapter,
                    ActionEvidence(kind="dom_click", target="btn"),
                )
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "interactive")
        self.assertIn("breaker open", res.detail)
        rescan.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
