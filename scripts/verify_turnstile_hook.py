#!/usr/bin/env python3
"""Turnstile 挂钩 × 官方 api.js 兼容性复验 — 可选、零额度、不碰任何真实站点。

背景(2026-12-13):cf_solver 的 render 记录挂钩首版把 window.turnstile 预先做成 accessor,
官方 api.js 见到 window 上已有该属性就**不暴露 API**(window.turnstile 始终 undefined,
整页 widget 失效)。单测里的 api.js 桩模拟不出这个行为——所以 Cloudflare 改 api.js、
或改动 TURNSTILE_HOOK_JS 之后,必须用真库复验。本脚本就是那把尺子:

  页面经 page.route 本地提供(零站点),api.js 用官方真库,sitekey 用 Cloudflare 官方
  「永远通过」测试 key。逐个验证页面落地 api.js 的几种时序下:挂钩装上后
  window.turnstile 照常就位、widget 正常出 token、widget 被记录、runner 的回填脚本能把
  token 经应用回调送进去且 getResponse 读得到 / reset 后读不到、页面无报错;另跑一组
  无挂钩基线作对照。

不调打码站 / 白鸽(不花额度),不连 9222 常驻 Chrome(自起临时 profile 无头浏览器)。
CAPTCHA_RUN_KEY 只为让 arm_turnstile_hook 走真实路径而临时占位,本脚本没有任何调站代码。
(文件名别叫 probe_*.py:.gitignore 用那条规则挡临时探针脚本。)

用法(需外网加载官方 api.js + playwright):
  python scripts/verify_turnstile_hook.py
退出码:0 全绿 / 1 有失败或场景跑不起来。输出不含 token 明文。
"""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("CAPTCHA_RUN_KEY", "probe-placeholder-not-a-real-key")
from checkin_runner import cf_solver  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

API = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
TEST_SITEKEY = "1x00000000000000000000AA"  # Cloudflare 官方测试 key:永远通过
INJECTED = "injected-by-probe"

HEAD = """<!doctype html><html><head></head><body><div id="w" style="width:300px;height:65px"></div>
<script>
  window.__probe = { token: null, widgetId: null, turnstileType: null, errors: [], beforeScriptHas: 'turnstile' in window };
  window.addEventListener('error', (e) => window.__probe.errors.push(String(e.message)));
  window.__render = () => {
    try {
      window.__probe.turnstileType = typeof window.turnstile;
      window.__probe.widgetId = window.turnstile.render(document.getElementById('w'), {
        sitekey: '%s',
        callback: (t) => { window.__probe.token = t; window.__probe.tokens = (window.__probe.tokens || []).concat([t]); },
        'error-callback': (code) => { window.__probe.errors.push('error-callback:' + code); },
      });
    } catch (e) { window.__probe.errors.push('render threw: ' + e); }
  };
</script>""" % TEST_SITEKEY

# 场景名 → 页面 HTML。第二个元素是挂钩时序:True = arm 早于导航(runner 的真实时序:
# about:blank 标签页 → arm → 导航);"late" = 页面加载后才 arm;False = 无挂钩对照。
SCENARIOS = [
    ("无挂钩基线(对照)", False, HEAD + """
<script>
  const s = document.createElement('script');
  s.src = '%s';
  s.onload = () => window.__render();
  s.onerror = () => window.__probe.errors.push('script load failed');
  document.head.appendChild(s);
</script></body></html>""" % API),
    ("动态插入 + onload 回调里 render(New API 写法)", True, HEAD + """
<script>
  const s = document.createElement('script');
  s.src = '%s';
  s.async = true; s.defer = true;
  s.onload = () => window.__render();
  s.onerror = () => window.__probe.errors.push('script load failed');
  document.head.appendChild(s);
</script></body></html>""" % API),
    ("HTML 静态 <script defer> + DOMContentLoaded 里 render", True, HEAD + """
<script>
  document.addEventListener('DOMContentLoaded', () => window.__render());
</script>
<script src="%s" defer></script></body></html>""" % API),
    ("脚本先插入、src 后赋值", True, HEAD + """
<script>
  const s = document.createElement('script');
  s.onload = () => window.__render();
  s.onerror = () => window.__probe.errors.push('script load failed');
  document.head.appendChild(s);
  s.src = '%s';
</script></body></html>""" % API),
    ("挂钩晚于页面加载才装(3 秒后页面才插入 api.js)", "late", HEAD + """
<script>
  setTimeout(() => {
    const s = document.createElement('script');
    s.src = '%s';
    s.onload = () => window.__render();
    s.onerror = () => window.__probe.errors.push('script load failed');
    document.head.appendChild(s);
  }, 3000);
</script></body></html>""" % API),
]

READ = """() => ({
  p: window.__probe,
  apiSeen: window.__cfSolverHook ? window.__cfSolverHook.apiSeen : null,
  widgets: window.__cfSolverHook
    ? window.__cfSolverHook.widgets.map((w) => ({ sitekey: w.sitekey, cb: typeof w.callback })) : null,
})"""


async def _launch(playwright):
    """与单测同款:bundled chromium → msedge → chrome。"""
    for channel in (None, "msedge", "chrome"):
        try:
            if channel is None:
                return await playwright.chromium.launch(headless=True)
            return await playwright.chromium.launch(headless=True, channel=channel)
        except Exception:
            continue
    return None


async def _run(browser, html, armed):
    page = await browser.new_page()
    page_errors = []
    page.on("pageerror", lambda e: page_errors.append(str(e)[:160]))
    try:
        if armed is True:
            await cf_solver.arm_turnstile_hook(page)  # 与 runner 同一条 arm 路径

        async def fulfill(route):
            await route.fulfill(status=200, content_type="text/html", body=html)
        await page.route("https://probe.test/**", fulfill)
        await page.goto("https://probe.test/profile")
        if armed == "late":
            await asyncio.sleep(1.5)
            await cf_solver.arm_turnstile_hook(page)
        try:
            await page.wait_for_function("() => window.__probe.token !== null", timeout=25000)
        except Exception:
            pass  # 没出 token:留给判定环节报出来
        result = await page.evaluate(READ)
        result["pageerrors"] = page_errors
        widget_id = result["p"]["widgetId"]
        get_response = "(id) => window.turnstile.getResponse(id)"
        if isinstance(widget_id, str):
            # 包装之后的透传:读到的就是官方实现给出的真 token
            result["getResponseReal"] = await page.evaluate(get_response, widget_id)
        # runner 的真实回填路径:token 经(被包装过的)应用回调送进应用
        result["delivery"] = await page.evaluate(cf_solver.TURNSTILE_DELIVER_JS, [INJECTED, 1])
        result["tokens"] = await page.evaluate("() => window.__probe.tokens || []")  # 回填之后再读
        if isinstance(widget_id, str):
            # 应用轮询 getResponse 取 token 的写法:喂进去的 token 读得到;reset 后读不到
            result["getResponseAfterInject"] = await page.evaluate(get_response, widget_id)
            await page.evaluate("(id) => window.turnstile.reset(id)", widget_id)
            result["getResponseAfterReset"] = await page.evaluate(get_response, widget_id)
        return result
    finally:
        await page.close()


def _problems(result, armed):
    probe, problems = result["p"], []
    if probe["turnstileType"] != "object":
        problems.append(f"window.turnstile 是 {probe['turnstileType']}")
    if probe["widgetId"] is None:
        problems.append("render 没返回 widget id")
    if not probe["token"]:
        problems.append("widget 没出 token")
    problems += list(probe["errors"]) + list(result["pageerrors"])
    if "getResponseReal" in result and result["getResponseReal"] != probe["token"]:
        problems.append("包装后 getResponse 读不到真 token")
    if armed:
        if probe["beforeScriptHas"]:
            problems.append("挂钩预先定义了 window.turnstile")
        if not result["widgets"]:
            problems.append("widget 没被记录")
        elif any(w["cb"] != "function" for w in result["widgets"]):
            problems.append("记录到的 widget 没带回调")
        if result["delivery"]["via"] != "callback":
            problems.append(f"回填 via={result['delivery']['via']}")
        elif result["tokens"][-1:] != [INJECTED]:
            problems.append("token 没经应用回调送达")
        if result.get("getResponseAfterInject") != INJECTED:
            problems.append("getResponse 读不到喂进去的 token")
        if result.get("getResponseAfterReset") not in ("", None):
            problems.append("reset 之后还能读到喂进去的 token")
    return problems


async def main() -> int:
    async with async_playwright() as playwright:
        browser = await _launch(playwright)
        if browser is None:
            print("没有可用的浏览器(bundled chromium / msedge / chrome)")
            return 1
        try:
            failed = 0
            for name, armed, html in SCENARIOS:
                try:
                    problems = _problems(await _run(browser, html, armed), armed)
                except Exception as exc:
                    problems = [f"场景跑不起来: {type(exc).__name__}: {str(exc)[:120]}"]
                failed += bool(problems)
                print(f"{'FAIL' if problems else 'OK  '}  {name}" + (f"  ← {'; '.join(problems)}" if problems else ""))
            print(f"{'全部通过' if not failed else f'{failed} 个场景失败'}({len(SCENARIOS) - failed}/{len(SCENARIOS)})")
            return 1 if failed else 0
        finally:
            await browser.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
