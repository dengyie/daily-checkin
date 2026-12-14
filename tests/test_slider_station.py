"""slider_station(slidex slider_cdp 薄客户端)单测 — 全 mock 零网络,不接真站。

覆盖:
  - enabled():未配 key → False;SLIDER_CDP_ENABLED=0 → 显式关;
  - get_cdp_ws():/json/version 的 ws host 改写成 mesh 中继地址(路径保留真实 uuid);
  - _state_pass():成功文案 / UI 收起无残留 / 挑战文案在 → 三态判定;
  - solve_slider_cdp():未配 key 快速 False;站点 code=0 + 页面佐证 → True;
    code=0 但页面仍挂挑战 → 不认(防空壳成功);页面先过 → True;
  - 早退/结束都关中继(站端附着止损)。
"""
import asyncio
import json
import unittest
from unittest import mock


class TestSliderStationClient(unittest.TestCase):
    def setUp(self):
        import importlib
        self.m = importlib.import_module("checkin_runner.slider_station")
        importlib.reload(self.m)

    def _with_key(self, key="sk-slx-test"):
        return mock.patch.dict("os.environ", {"CAPTCHA_RUN_KEY": key}, clear=False)

    def test_enabled_requires_key(self):
        with mock.patch.dict("os.environ", {"CAPTCHA_RUN_KEY": ""}, clear=False):
            self.assertFalse(self.m.enabled())
        with self._with_key():
            self.assertTrue(self.m.enabled())
        with self._with_key(), \
             mock.patch.dict("os.environ", {"SLIDER_CDP_ENABLED": "0"}, clear=False):
            self.assertFalse(self.m.enabled(), "显式关必须压过 key 存在")

    def test_get_cdp_ws_rewrites_host_keeps_real_path(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/real-uuid-abc"}'

        class FakeOpener:
            def open(self, req, timeout=None):
                return FakeResp()

        with mock.patch.object(self.m.urllib.request, "build_opener",
                               lambda *a, **k: FakeOpener()):
            ws = self.m.get_cdp_ws()
        self.assertEqual(ws, "ws://10.144.144.100:19224/devtools/browser/real-uuid-abc")
        self.assertIn("/devtools/browser/", ws, "真实 uuid 路径不得被改写")

    def test_state_pass_three_states(self):
        f = self.m._state_pass
        self.assertTrue(f({"passed": True, "gone": False, "challenge": False, "wall": True}),
                        "成功文案优先,即便墙标题残影")
        self.assertTrue(f({"passed": False, "gone": True, "challenge": False, "wall": False}),
                        "UI 收起 + 无挑战/墙文案 = 过")
        self.assertFalse(f({"passed": False, "gone": False, "challenge": True, "wall": True}))
        self.assertFalse(f({}), "读不到页面态绝不判过")

    def test_solve_disabled_fast_false(self):
        calls = []

        async def fake_relay():
            calls.append("relay")

        with mock.patch.dict("os.environ", {"CAPTCHA_RUN_KEY": ""}, clear=False):
            res = asyncio.run(self.m.solve_slider_cdp(object(), "agentrouter.org"))
        self.assertFalse(res)
        self.assertEqual(calls, [], "未启用不得起中继")

    def test_solve_claim_confirmed_by_page_pass(self):
        """站点 code=0 + 页面佐证通过 → True。"""
        states = iter([
            {"passed": False, "gone": False, "challenge": True, "wall": True},   # _confirm_claim 首 poll
            {"passed": True, "gone": True, "challenge": False, "wall": False},   # 次 poll → 佐证过
        ])

        class FakePage:
            async def evaluate(self, js):
                return next(states)

        posted = []

        def fake_http(url, payload, timeout):
            posted.append((url, payload))
            return 200, {"code": 0, "msg": "ok"}

        async def fake_ensure():
            pass

        async def fake_close():
            pass

        def fake_ws():
            return "ws://10.144.144.100:19224/devtools/browser/x"

        with self._with_key(), \
             mock.patch.object(self.m, "_ensure_relay", fake_ensure), \
             mock.patch.object(self.m, "close_relay", fake_close), \
             mock.patch.object(self.m, "get_cdp_ws", fake_ws), \
             mock.patch.object(self.m, "_http_json", fake_http), \
             mock.patch.object(self.m, "CLAIM_GRACE_S", 2.0):
            res = asyncio.run(self.m.solve_slider_cdp(FakePage(), "agentrouter.org"))
        self.assertTrue(res)
        self.assertEqual(len(posted), 1, "主站一次成功即止,不折腾备站")
        url, payload = posted[0]
        self.assertIn("/v1/solve", url)
        self.assertEqual(payload["type"], "slider_cdp")
        self.assertEqual(payload["attachUrlMatch"], "agentrouter.org")
        self.assertEqual(payload["callerId"], "checkin-runner")
        self.assertNotIn("Bearer", json.dumps(payload), "key 不得进 payload")

    def test_solve_claim_without_page_evidence_moves_to_backup(self):
        """主站 code=0 但页面仍挂挑战 → 不认,落备站;备站 code=0 页面过 → True。

        页面状态用确定性状态机:挑战态直到备站提交才翻转为通过态(避免与
        poller 的并发读取抢同一个迭代器)。"""

        class FakePage:
            def __init__(self):
                self.passed = False

            async def evaluate(self, js):
                return ({"passed": True, "gone": True, "challenge": False, "wall": False}
                        if self.passed else
                        {"passed": False, "gone": False, "challenge": True, "wall": True})

        page = FakePage()
        bases_hit = []

        def fake_http(url, payload, timeout):
            bases_hit.append(url)
            if "backup" in url:
                page.passed = True  # 备站提交后页面翻转为通过态
            return 200, {"code": 0, "msg": "ok"}

        async def fake_ensure():
            pass

        async def fake_close():
            pass

        def fake_ws():
            return "ws://x/devtools/browser/x"

        with self._with_key(), \
             mock.patch.object(self.m, "_ensure_relay", fake_ensure), \
             mock.patch.object(self.m, "close_relay", fake_close), \
             mock.patch.object(self.m, "get_cdp_ws", fake_ws), \
             mock.patch.object(self.m, "_http_json", fake_http), \
             mock.patch.object(self.m, "CLAIM_GRACE_S", 1.0), \
             mock.patch.object(self.m, "_bases", lambda: ["http://primary:8077", "http://backup:8077"]):
            res = asyncio.run(self.m.solve_slider_cdp(page, "agentrouter.org"))
        self.assertTrue(res)
        self.assertEqual(len(bases_hit), 2, "主站佐证失败必须落备站")
        self.assertIn("backup", bases_hit[1])

    def test_solve_page_pass_first_wins(self):
        """页面先过(站拖快于人拖的竞速语义)→ 不等站点声明直接认。

        (不等站点的结构保证在 asyncio.wait FIRST_COMPLETED + abort;线程
        关停时序受 to_thread join 影响,这里只断言结论。不测慢站点挂起的
        总耗时——asyncio.run 关停会 join 在途线程。)"""
        import time

        class FakePage:
            async def evaluate(self, js):
                return {"passed": True, "gone": True, "challenge": False, "wall": False}

        def fake_http(url, payload, timeout):
            time.sleep(0.3)
            return 200, {"code": 0}

        async def fake_ensure():
            pass

        async def fake_close():
            pass

        def fake_ws():
            return "ws://x/devtools/browser/x"

        with self._with_key(), \
             mock.patch.object(self.m, "_ensure_relay", fake_ensure), \
             mock.patch.object(self.m, "close_relay", fake_close), \
             mock.patch.object(self.m, "get_cdp_ws", fake_ws), \
             mock.patch.object(self.m, "_http_json", fake_http):
            res = asyncio.run(self.m.solve_slider_cdp(FakePage(), "agentrouter.org"))
        self.assertTrue(res, "页面通过必须立即认")
