"""Auto-extracted Phase 1 module: checkin_runner.adapters.spin_and_web."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from checkin_core.models import ActionEvidence, BalanceEvidence

from checkin_runner.config import (
    CF_WAIT_S,
    CheckinResult,
    GOTO_TIMEOUT_MS,
    SSO_TIMEOUT_S,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    pending_result,
    result_from_page_block,
)
from checkin_runner.predicates import (
    is_lucky_flip_site,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.confirm import (
    _CHECKIN_EXHAUSTED_RE,
    _neutralize_weak_checkin_noise,
    classify_page_block,
    confirm_signal,
    dom_confirmation,
    first_visible,
    is_valid_checkin_confirm,
    looks_logged_out,
    page_text,
    page_url,
    wait_for_any_visible,
    wait_text_ready,
)
from checkin_runner.balance import (
    _postclick_enriched_done_result,
    confirmed_done_result,
)
from checkin_runner.dom_helpers import (
    dismiss_obstructing_dialogs,
)
from checkin_runner.sso import (
    _approve_linuxdo_authorize,
    _ensure_account_logged_in,
    bypass_chrome_interstitial_if_needed,
    is_linuxdo_authorize_url,
    is_terminal_sso_failure,
    maybe_sso_if_needed,
    result_from_sso_failure,
    sso_fail_msg,
    try_account_login_if_needed,
    try_linuxdo_sso,
    wait_out_cloudflare,
)
from checkin_runner import cf_solver
from checkin_runner import config as _cfg

async def bohe_click_spin(page) -> CheckinResult:
    """
    薄荷站第二步: 必须点击「开始转动」才算签到。
    Success requires business confirm text — never OK on guess.
    """
    text0 = await page_text(page, 700)
    if "开始转动" not in text0 and is_valid_checkin_confirm(text0):
        return confirmed_done_result(
            confirm_signal(text0) or "text-confirm", adapter="bohe"
        )

    spin_selectors = [
        'button:has-text("开始转动")',
        'button:has-text("转动")',
        "text=开始转动",
    ]
    btn, used = await wait_for_any_visible(page, spin_selectors, 12.0)
    if used == "CLOUDFLARE":
        cf = await wait_out_cloudflare(page, CF_WAIT_S)
        if cf:
            return fail_result("cloudflare", adapter="bohe")
        btn, used = await wait_for_any_visible(page, spin_selectors, 8.0)

    if btn is None:
        text = await page_text(page, 700)
        if is_valid_checkin_confirm(text):
            return confirmed_done_result(
                confirm_signal(text) or "text-confirm", adapter="bohe"
            )
        return fail_result("no_spin", detail=text[:80], adapter="bohe")

    print(f"  薄荷 spin click: {used}", flush=True)
    await btn.click(timeout=3000, force=True)
    await asyncio.sleep(4.0)

    for _ in range(8):
        text2 = await page_text(page, 800)
        if is_valid_checkin_confirm(text2):
            return await _postclick_enriched_done_result(
                page,
                confirm_signal(text2) or "text-confirm",
                kind="bohe",
                action=ActionEvidence(
                    kind="dom_click", target=str(used or "spin"),
                    attempted_at=datetime.now().isoformat(timespec="seconds"),
                ),
            )
        await asyncio.sleep(1.0)

    text3 = await page_text(page, 800)
    if "开始转动" in text3:
        btn2, used2 = await first_visible(page, spin_selectors, timeout_each=800)
        if btn2 is not None:
            print(f"  薄荷 spin re-click: {used2}", flush=True)
            await btn2.click(timeout=3000, force=True)
            await asyncio.sleep(4.0)
            text4 = await page_text(page, 800)
            if is_valid_checkin_confirm(text4):
                return await _postclick_enriched_done_result(
                    page,
                    confirm_signal(text4) or "text-confirm",
                    kind="bohe",
                    action=ActionEvidence(
                        kind="dom_click", target=str(used2 or "spin"),
                        attempted_at=datetime.now().isoformat(timespec="seconds"),
                    ),
                )
            return fail_result("no_confirm", detail="spin clicked but no success text", adapter="bohe")
        return fail_result("no_spin", detail="开始转动 still visible after click", adapter="bohe")

    # spin button gone but no success text → still not confirmed
    if is_valid_checkin_confirm(text3):
        return await _postclick_enriched_done_result(
            page,
            confirm_signal(text3) or "text-confirm",
            kind="bohe",
            action=ActionEvidence(
                kind="dom_click", target=str(used or "spin"),
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    return fail_result("no_confirm", detail=text3[:80], adapter="bohe")


_MENGMA_DRAW_SELECTORS = [
    # 2026-12-11 站方改版：按钮文案「开启幸运盲盒」→「开启盲盒」，补精确词
    # （宽词「盲盒」会命中奖池说明等非按钮元素，用 has-text 整词锚定）。
    'button:has-text("开启盲盒")',
    'button:has-text("开启幸运盲盒")',
    'button:has-text("幸运盲盒")',
]


_MENGMA_ALREADY_MARKERS = ("今日盲盒已开启", "已签到")


def _mengmaai_manual_verify_result(text: str, kind: str) -> CheckinResult | None:
    if "使用前随机验证" in text and any(
        k in text for k in ("继续验证", "群聊发一句口令", "发一句口令")
    ):
        return fail_result(
            "interactive",
            detail="mengmaai 需要人工群聊口令验证（使用前随机验证），请在 Chrome 9222 手动完成后签到",
            adapter=kind,
            stage="auth",
        )
    return None


async def mengmaai_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """MengMa AI 二步签到（2026-12-06 用户指正：签到只发开盒机会，必须再点
    「开启幸运盲盒」消耗机会才算拿完当日奖励）。
      1) /checkin 页主按钮「签到并开启盲盒」→ 成功后变「今日盲盒已开启」(disabled)。
      2) 盲盒区独立按钮「开启幸运盲盒」→ 消耗 1 次机会，结果「谢谢参与」或中奖
         文案，余额实时入账。有可用机会时必须点掉，否则当日奖励没拿全。
    ALREADY 语义：签到按钮 disabled **且** 无可用盲盒机会（按钮不可点）才算
    双步完成；仅签到 done 但盲盒机会还在时要继续开盒。
    """
    kind = adapter.kind or "browser"
    site_url = adapter.url
    print(f"  mengmaai flow: {adapter.name}", flush=True)

    def _sign_done(text: str) -> bool:
        # 2026-12-11 站方改版：已签态从「今日盲盒已开启」翻成「已签到」+
        # 独立卡片「今日已开启 / 每日开盒次数 N」——旧判定只认「今日盲盒已
        # 开启」/confirm_signal，已签页两处都判 False → no_button/no_confirm
        # 误报（当日实签成功、盲盒步被跳过）。认齐已签态文案族：「已签到」
        # 是按钮翻态词（未签页无），「今日已开启」是卡片 done 词；均以
        # mengmaai 站文本为域，无跨站假阳性风险（mengmaai 专属 flow）。
        if "今日盲盒已开启" in text or bool(confirm_signal(text)):
            return True
        return bool(re.search(r"已签到|今日已开启", text))

    # --- 导航（整流程 dispatch 在 goto 之前被调用,同 arkengine）---
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as goto_err:
        print(f"  ! mengmaai goto note: {goto_err}", flush=True)
    await wait_text_ready(page, 40, max(adapter.ready_rounds, 12))
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)
    cur_text = await page_text(page, 900)
    cur_url = await page_url(page)
    block = classify_page_block(cur_text, cur_url)
    if block:
        return result_from_page_block(block[0], block[1], adapter=kind)
    # 站点重启/会话失效会跳 /login?redirect=/checkin；SPA 可能在 sleep(2.0) 甚至
    # wait_for_any_visible 期间才完成跳转。
    sso_attempted = False

    async def _try_sso_if_login() -> tuple[bool, CheckinResult | None]:
        nonlocal sso_attempted
        if sso_attempted:
            return False, None
        u_now = await page_url(page)
        t_now = await page_text(page, 900)
        if "/login" not in (u_now or "").lower() and not looks_logged_out(t_now):
            return False, None
        sso_attempted = True
        sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
        if sso_status == "OK":
            await asyncio.sleep(2.5)
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            except Exception as goto_err:
                print(f"  ! mengmaai post-sso goto note: {goto_err}", flush=True)
            await wait_text_ready(page, 40, max(adapter.ready_rounds, 12))
            if await wait_out_cloudflare(page, CF_WAIT_S):
                return True, fail_result("cloudflare", adapter=kind)
            post_block = classify_page_block(await page_text(page, 900), await page_url(page))
            if post_block:
                return True, result_from_page_block(post_block[0], post_block[1], adapter=kind)
            return True, None
        if is_terminal_sso_failure(sso_status):
            return True, result_from_sso_failure(sso_status, kind)
        return True, fail_result(
            "auth_required",
            detail=sso_fail_msg(sso_status or "logged out"),
            adapter=kind,
            stage="auth",
        )

    _, sso_res = await _try_sso_if_login()
    if sso_res is not None:
        return sso_res
    # 2026-12-14 站方新增「站点公告」模态(「关于余额少的问题…」+「知道了」),
    # 盖住签到卡 → 按钮点击被遮罩吞掉 → no_confirm(当日晨批两连实证; 探针
    # 实证通用 dismiss 可关: dismissed=1, 公告含显式「知道了」dismiss 词)。
    # 专属 flow 自带点击,不走引擎通用 pre_click dismiss,必须在这里补关。
    await dismiss_obstructing_dialogs(page, stage="mengmaai_pre_click")

    # --- 第 1 步：签到（若未签）---
    # SPA 水合分两拍：侧栏文本 1s 就绪（wait_text_ready 即返），签到卡片
    # 再晚 1s 才挂上。首采样立刻读会把过渡态误判为「未签」，随后拿已签态
    # 找「签到并开启盲盒」按钮必然 no_button（已签页没有该按钮）。先 settle
    # 再采样；按钮等不到时复采样一次文本认 done，而不是报 no_button。
    await asyncio.sleep(2.0)
    await dismiss_obstructing_dialogs(page, stage="mengmaai_post_settle")
    _, sso_res = await _try_sso_if_login()
    if sso_res is not None:
        return sso_res
    verify_probe = await page_text(page, 2500)
    text = verify_probe[:900]
    vres = _mengmaai_manual_verify_result(verify_probe, kind)
    if vres is not None:
        return vres
    action: ActionEvidence | None = None
    if not _sign_done(text):
        btn, used = await wait_for_any_visible(
            page, adapter.sign_selectors, 12.0,
            allow_generic_sign_cta=False,
            trusted_sign=adapter.trusted_sign_selectors,
        )
        if btn is None:
            # 2026-12-23 win 实证: 慢网下 SPA 在 12s 等待期间才跳 /login?redirect=/checkin,
            # 导致按钮等不到却没走 SSO。此处补判一次 _try_sso_if_login()，登录后重找按钮。
            did_sso, sso_res = await _try_sso_if_login()
            if sso_res is not None:
                return sso_res
            if did_sso:
                await asyncio.sleep(2.0)
                await dismiss_obstructing_dialogs(page, stage="mengmaai_post_late_sso")
                verify_probe = await page_text(page, 2500)
                text = verify_probe[:900]
                vres = _mengmaai_manual_verify_result(verify_probe, kind)
                if vres is not None:
                    return vres
                if not _sign_done(text):
                    btn, used = await wait_for_any_visible(
                        page, adapter.sign_selectors, 12.0,
                        allow_generic_sign_cta=False,
                        trusted_sign=adapter.trusted_sign_selectors,
                    )
        if btn is None:
            # 已签页没有未签态按钮：等不到按钮时重新认文本，命中 done 态
            # 就继续走盲盒步（2026-12-07 win 实证：水合后直接「今日盲盒已开启」）。
            await asyncio.sleep(1.0)
            text = await page_text(page, 900)
            if _sign_done(text):
                print("  mengmaai 签到已 done（按钮等待超时后文本确认）", flush=True)
            else:
                return fail_result("no_button", detail=text[:80], adapter=kind)
        else:
            print(f"  mengmaai 点击签到: {used}", flush=True)
            try:
                await btn.click(timeout=3000)
            except Exception:
                await btn.click(timeout=3000, force=True)
            action = ActionEvidence(
                kind="dom_click", target=str(used or "mengma-cta")[:160],
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            sign_ok = False
            for _ in range(10):
                await asyncio.sleep(1.0)
                text = await page_text(page, 900)
                if _sign_done(text):
                    sign_ok = True
                    break
            if not sign_ok:
                verify_probe = await page_text(page, 2500)
                if "使用前随机验证" in verify_probe and any(
                    k in verify_probe for k in ("继续验证", "群聊发一句口令", "发一句口令")
                ):
                    return fail_result(
                        "interactive",
                        detail="mengmaai 需要人工群聊口令验证（使用前随机验证），请在 Chrome 9222 手动完成后签到",
                        adapter=kind,
                        stage="auth",
                        action=action,
                    )
                return fail_result("no_confirm", detail=text[:100], adapter=kind, action=action)
            print("  mengmaai 签到确认: 今日盲盒已开启", flush=True)
    else:
        print("  mengmaai 签到已 done（按钮 disabled）", flush=True)

    # --- 第 2 步：开幸运盲盒（若有可用机会）---
    draw_btn, draw_used = await first_visible(page, _MENGMA_DRAW_SELECTORS, timeout_each=1200)
    draw_disabled = False
    if draw_btn is not None:
        try:
            draw_disabled = await draw_btn.is_disabled()
        except Exception:
            draw_disabled = False
    # disabled（「先签到领开盒机会」/「开启中…」）≠ 可点机会：跳过，不算双步完成失败。
    if draw_btn is None or draw_disabled or not await draw_btn.is_visible():
        # 无可点盲盒按钮：若签到步刚发生 → 双步完成；否则纯 ALREADY。
        return confirmed_done_result(
            "盲盒无可用机会（已开完/今日未签发）", adapter=kind, action=action,
        )
    print(f"  mengmaai 开启盲盒: {draw_used}", flush=True)
    try:
        await draw_btn.click(timeout=3000)
    except Exception:
        await draw_btn.click(timeout=3000, force=True)
    draw_action = ActionEvidence(
        kind="dom_click", target=str(draw_used or "mengma-draw")[:160],
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    # 开盒结果：等「谢谢参与」/「开盒记录」出现新行 / 按钮消失 / 次数归零。
    # 页面文案两态实证：中奖「盲盒开出 +$X」、未中「谢谢参与 · 这次没有掉落」。
    for _ in range(10):
        await asyncio.sleep(1.0)
        text2 = await page_text(page, 1200)
        if "谢谢参与" in text2 or re.search(r"开出\s*\+\s*\$?[\d.]+", text2):
            sig = "盲盒:谢谢参与" if "谢谢参与" in text2 else (
                re.search(r"开出\s*\+\s*\$?[\d.]+", text2).group(0))
            print(f"  mengmaai 盲盒结果: {sig}", flush=True)
            result = confirmed_done_result(
                f"签到+盲盒 {sig}", adapter=kind, action=draw_action,
            )
            # 签到步的 action 归并到最终结果（首点证据不丢）。
            if action is not None and result.action is not None:
                result.action = action
            return result
        if not await draw_btn.is_visible():
            break
    # 点击后按钮消失但没抓到结果文案：仍以签到 done 态兜底（签到已确认）。
    return confirmed_done_result("签到done+盲盒已点(结果未捕获)", adapter=kind, action=draw_action)


async def cross_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """cross (newapi-checkin.keungliang.dpdns.org) 专用签到流程.
    流程:
    1. 访问首页, 检查是否需要 LinuxDO 登录
    2. 若已登录, 读取 /api/info 状态 (can_checkin, quota, threshold, captcha, pow)
    3. 若不可签到或已签到, 直接返回 ALREADY / business_ineligible
    4. 若可签到, 检查是否启用了 Turnstile/Captcha:
       - 若启用, 确保 Turnstile 渲染并等待获取 token
    5. 调用 /api/checkin/task 获取 PoW 任务
    6. 执行页面内 window.solvePoW 完成算力求解 (难度约 18bit, 1-2秒)
    7. 提交 /api/checkin 完成打卡并验证响应
    """
    site_url = adapter.url
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    # 检查是否需要登录
    login_btn = page.locator('a[data-role="login-button"]:not(.hidden), a:has-text("使用 Linux Do 登录"):not(.hidden)').first
    if await login_btn.count() > 0 and await login_btn.is_visible(timeout=1000):
        print("  cross: unauthenticated, starting LinuxDO SSO...", flush=True)
        sso_res = await try_linuxdo_sso(page, origin_host="keungliang.dpdns.org", browser=browser)
        if sso_res not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {sso_res}", adapter="cross")
        await wait_text_ready(page, 30, adapter.ready_rounds)

    # 通过 API 与 DOM 综合判定
    info = await page.evaluate('''async () => {
        try {
            const r = await fetch('/api/info');
            return await r.json();
        } catch (e) {
            return {error: String(e)};
        }
    }''')
    if not isinstance(info, dict):
        return fail_result("bad_response", detail="cannot fetch /api/info", adapter="cross")

    if not info.get("logged_in"):
        return fail_result("not_logged_in", detail=str(info.get("error") or "not logged in"), adapter="cross")

    if not info.get("can_checkin"):
        if info.get("last_checkin") or "已签到" in str(info.get("error") or ""):
            return confirmed_done_result("今日已签到", adapter="cross")
        if info.get("quota", 0) >= info.get("quota_threshold", 0):
            return fail_result("business_ineligible", detail="余额充足无需签到", adapter="cross")
        return confirmed_done_result("明天再来签到吧", adapter="cross")

    print(f"  cross eligible: user={info.get('username')}, quota={info.get('quota')}, threshold={info.get('quota_threshold')}", flush=True)

    # 执行签到流程 (Captcha + PoW)
    checkin_script = """async () => {
        const info = await (await fetch('/api/info')).json();
        if (!info.can_checkin) return {already: true, info};

        let captchaToken = '';
        const captcha = info.captcha || {};
        if (captcha.enabled) {
            // Ensure turnstile widget is rendered and get response
            const widget = document.querySelector('[data-role="captcha-widget"]');
            if (widget && window.turnstile) {
                // If not yet rendered, render it
                if (!widget.innerHTML || !widget.querySelector('input')) {
                    widget.innerHTML = '';
                    window.turnstile.render(widget, {
                        sitekey: captcha.site_key,
                        action: 'checkin'
                    });
                }
            }
            // Wait up to 10s for turnstile token
            for (let i = 0; i < 20; i++) {
                if (window.turnstile) {
                    const t = window.turnstile.getResponse();
                    if (t) {
                        captchaToken = t;
                        break;
                    }
                }
                await new Promise(r => setTimeout(r, 500));
            }
        }

        let payload = '', signature = '', counter = '', hash = '';
        const pow = info.pow || {};
        if (pow.enabled) {
            const taskRes = await fetch('/api/checkin/task', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                body: JSON.stringify({captcha_token: captchaToken})
            });
            const task = await taskRes.json();
            if (!task.payload || !task.signature) {
                return {error: 'PoW task acquisition failed', task};
            }
            const solved = await window.solvePoW(task.payload, task.difficulty || pow.difficulty || 18, task.expires_at || 0, () => {});
            payload = task.payload;
            signature = task.signature;
            counter = String(solved.counter);
            hash = solved.hash;
        }

        const checkinRes = await fetch('/api/checkin', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
            body: JSON.stringify({
                pow_payload: payload,
                pow_signature: signature,
                pow_counter: counter,
                pow_hash: hash
            })
        });
        const checkinData = await checkinRes.json();
        return {success: true, checkinData};
    }"""

    # 若尚未打开验证码面板，先触发点击立即签到加载验证码与容器
    checkin_btn = page.locator('button[data-role="checkin-button"]').first
    if await checkin_btn.count() > 0:
        await checkin_btn.click()
        await asyncio.sleep(1.0)

    res = await page.evaluate(checkin_script)
    if not isinstance(res, dict):
        return fail_result("eval_failed", detail=str(res), adapter="cross")

    # 白鸽通道（Turnstile 卡死时）：脚本自带的 10s getResponse 轮询没拿到 token，请求被拒。
    # 被动路径失败后才介入——确保 widget 已渲染，求一枚 token 喂进去，再跑一遍脚本：
    # 它的轮询读得到喂进去的 token，PoW 与提交仍走站点自己的代码。
    captcha = info.get("captcha") if isinstance(info.get("captcha"), dict) else {}
    if (captcha.get("enabled") and res.get("error") and cf_solver.enabled()
            and await _cross_ensure_captcha_widget(page, str(captcha.get("site_key") or ""))):
        outcome = await cf_solver.solve_page_turnstile(page, stage="cross_precheckin")
        if outcome.ok:
            res = await page.evaluate(checkin_script)
            if not isinstance(res, dict):
                await cf_solver.settle_if_pending(page, ok=False)
                return fail_result("eval_failed", detail=str(res) + cf_solver.detail_suffix(page),
                                   adapter="cross")

    if res.get("already"):
        await cf_solver.settle_if_pending(page, ok=True)
        return confirmed_done_result("今日已签到" + cf_solver.detail_suffix(page), adapter="cross")

    if res.get("error"):
        await cf_solver.settle_if_pending(page, ok=False)
        return fail_result("checkin_failed", detail=str(res.get("error")) + cf_solver.detail_suffix(page),
                           adapter="cross")

    checkin_data = res.get("checkinData") or {}
    if checkin_data.get("error") and "已签到" in str(checkin_data.get("error")):
        await cf_solver.settle_if_pending(page, ok=True)
        return confirmed_done_result(str(checkin_data.get("error")), adapter="cross")

    if checkin_data.get("can_checkin") is False or checkin_data.get("leaderboard"):
        await cf_solver.settle_if_pending(page, ok=True)
        return confirmed_done_result("签到成功" + cf_solver.detail_suffix(page), adapter="cross", action=ActionEvidence(
            kind="pow_checkin", target="/api/checkin", attempted_at=datetime.now().isoformat(timespec="seconds")
        ))

    if await cf_solver.has_pending_verdict(page):
        # 弱兜底（既有的成功判定不动）只用于回报白鸽裁决：拿 /api/info 复核是否真落账，
        # 没落账就按「站点拒收」计，免得熔断器被假成功骗过去。
        landed = await page.evaluate("""async () => {
            try { return !(await (await fetch('/api/info')).json()).can_checkin; } catch (e) { return false; }
        }""")
        await cf_solver.settle_if_pending(page, ok=bool(landed))
    return confirmed_done_result("签到完成" + cf_solver.detail_suffix(page), adapter="cross")


async def _cross_ensure_captcha_widget(page, site_key: str) -> bool:
    """cross：确认码容器与 api.js 都在位且还没有 token，没渲染就按站点前端的写法渲染。

    返回「值不值得求一枚」：widget 上已经有 token，说明刚才的失败不是验证码造成的。
    """
    if not site_key:
        return False
    try:
        return bool(await page.evaluate("""(siteKey) => {
            const widget = document.querySelector('[data-role="captcha-widget"]');
            if (!widget || !window.turnstile) return false;
            if (!widget.innerHTML || !widget.querySelector('input')) {
                widget.innerHTML = '';
                window.turnstile.render(widget, { sitekey: siteKey, action: 'checkin' });
            }
            const input = widget.querySelector('input[name="cf-turnstile-response"]');
            if (input && input.value) return false;
            try { return !window.turnstile.getResponse(); } catch (e) { return true; }
        }""", site_key))
    except Exception:
        return False


async def darkforger_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """darkforger (welfare.darkforger.com) 专用签到流程.

    架构特征:
    1. React SPA + Hash 路由 (/#/checkin)。
    2. 基于 Cookie 驱动 POST /api/user/auth/refresh 获取短效 JWT 鉴权。
    3. 签到包含双重前端人机校验:
       - Cloudflare Turnstile 验证码
       - Web Worker SHA-256 PoW (难度动态计算)
    4. 流程:
       - 访问 /#/checkin，检查是否已登录 (未登录走 LinuxDO SSO)
       - 检查是否今日已签 (按钮显示「今日已签到」或页面文案「今天的探索额度，已到账」)
       - 点击主 CTA「验证并签到」，弹出 dialog.verification-modal
       - 轮询等待 Turnstile + Web Worker PoW 求解完毕 (button.verification-submit disabled -> false)
       - 点击「确认签到」，等待接口提交与提示落账 (toast「签到成功！已获得...」或主按钮变「今日已签到」)
       - 校验落账状态并返回 CheckinResult。
    严格遵守 P0: 复用共享 9222 profile 登录态，禁止全清 Cookie。
    """
    kind = adapter.kind or "darkforger"
    site_url = adapter.url or "https://welfare.darkforger.com/#/checkin"
    print(f"  darkforger flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    initial_text = await page_text(page, 2000)
    block = classify_page_block(initial_text, page.url or "")
    if block:
        reason, detail = block
        return result_from_page_block(reason, detail, adapter=kind)

    # 1. 检查是否未登录
    login_btn = page.locator('button:has-text("使用 Linux.do 登录"), a:has-text("使用 Linux.do 登录"), button:has-text("使用 Linux.do 开始")').first
    if await login_btn.count() > 0 and await login_btn.is_visible(timeout=1000):
        print("  darkforger: unauthenticated, attempting LinuxDO SSO...", flush=True)
        try:
            await login_btn.click()
            await asyncio.sleep(1)
        except Exception:
            pass
        status = await try_linuxdo_sso(page, origin_host="welfare.darkforger.com", browser=browser)
        if status not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {status}", adapter=kind)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 30, adapter.ready_rounds)

    # 2. 检查是否今日已签到 (DOM 判定)
    body_text = await page_text(page, 2000)
    already_btn = page.locator('button:has-text("今日已签到")').first
    if (await already_btn.count() > 0 and await already_btn.is_visible(timeout=1000)) or (
        "今日已签到" in body_text or "今天的探索额度，已到账" in body_text
    ):
        return confirmed_done_result("今日已签到", adapter=kind)

    # 3. 寻找主 CTA 按钮「验证并签到」
    checkin_btn = page.locator('button.button.primary.wide:has-text("验证并签到"), button:has-text("验证并签到")').first
    if await checkin_btn.count() == 0 or not await checkin_btn.is_visible(timeout=2000):
        # 再次兜底检查是否已签
        body_text_fresh = await page_text(page, 2000)
        if "今日已签到" in body_text_fresh or "今天的探索额度，已到账" in body_text_fresh:
            return confirmed_done_result("今日已签到", adapter=kind)
        return fail_result("no_button", detail="验证并签到 button not found", adapter=kind, stage="action")

    # 4. 点击「验证并签到」，唤起验证对话框
    print("  darkforger: clicking 验证并签到 CTA...", flush=True)
    try:
        await checkin_btn.click()
    except Exception as e:
        return fail_result("click_failed", detail=f"click 验证并签到 failed: {e}", adapter=kind, stage="action")

    # 5. 等待验证弹窗加载与 Turnstile + PoW 求解
    dialog = page.locator("dialog.verification-modal, dialog.modal").first
    try:
        await dialog.wait_for(state="visible", timeout=6000)
    except Exception:
        pass

    submit_loc = page.locator("dialog.verification-modal .verification-submit, .verification-submit, button:has-text(\"确认签到\")").first

    started = time.monotonic()
    deadline = started + 45.0
    ready = False
    probe = {}
    solve_tried = False

    while time.monotonic() < deadline:
        try:
            probe = await page.evaluate('''() => {
                const btn = document.querySelector("dialog.verification-modal .verification-submit, .verification-submit");
                if (!btn) return {found: false};
                return {
                    found: true,
                    disabled: Boolean(btn.disabled),
                    text: (btn.innerText || "").trim()
                };
            }''')
        except Exception:
            probe = {"found": False}

        if probe.get("found") and not probe.get("disabled") and "确认签到" in probe.get("text", ""):
            ready = True
            break
        # 白鸽通道（Turnstile 卡死时）：先给本机 widget 一个自愈窗口，仍没就绪才求一枚
        # token 喂进应用；PoW 与提交还是走站点自己的前端代码。喂入后再等 15s。
        if (not solve_tried and cf_solver.enabled()
                and time.monotonic() - started >= _cfg.CF_SOLVER_PASSIVE_WAIT_S):
            solve_tried = True
            outcome = await cf_solver.solve_page_turnstile(page, stage="darkforger_modal")
            if outcome.ok:
                deadline = max(deadline, time.monotonic() + 15.0)
                await asyncio.sleep(1.0)
                continue
        await asyncio.sleep(0.5)

    if not ready:
        await cf_solver.settle_if_pending(page, ok=False)
        detail_msg = probe.get("text") if probe.get("found") else "submit button not found in modal"
        return fail_result("verification_timeout",
                           detail=f"Turnstile/PoW timeout ({detail_msg}){cf_solver.detail_suffix(page)}",
                           adapter=kind, stage="action")

    print(f"  darkforger: verification ready in {time.monotonic() - started:.1f}s, submitting...", flush=True)

    # 6. 点击「确认签到」
    action = ActionEvidence(
        kind="dom_click",
        target="button.verification-submit",
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    try:
        await submit_loc.click()
    except Exception as e:
        return fail_result("click_failed", detail=f"click 确认签到 failed: {e}", adapter=kind, action=action, stage="action")

    # 7. 轮询确认落账状态 (15s)
    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""

    while time.monotonic() - confirm_started < 15.0:
        await asyncio.sleep(0.8)
        # 检查 toast 提示
        try:
            toast_text = await page.evaluate('''() => {
                const toasts = document.querySelectorAll(".toast, [role='status'], .alert, [class*='notification'], [class*='message']");
                return Array.from(toasts).map(t => t.innerText || "").join(" ");
            }''')
        except Exception:
            toast_text = ""
        if "签到成功" in toast_text or "已获得" in toast_text:
            confirmed = True
            confirm_detail = toast_text[:120]
            break

        # 检查主页面按钮与状态文案
        card_text = await page_text(page, 2000)
        if "今日已签到" in card_text or "今天的探索额度，已到账" in card_text:
            confirmed = True
            confirm_detail = "今日已签到"
            break

    if not confirmed:
        await cf_solver.settle_if_pending(page, ok=False)
        after_text = await page_text(page, 500)
        return fail_result("no_confirm",
                           detail=f"submit clicked but no confirm text: {after_text[:100]}{cf_solver.detail_suffix(page)}",
                           adapter=kind, action=action, stage="confirm")

    await cf_solver.settle_if_pending(page, ok=True)
    return confirmed_done_result(
        f"darkforger 签到成功 ({confirm_detail}){cf_solver.detail_suffix(page)}",
        adapter=kind,
        action=action,
    )


async def xiebanle_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """xiebanle.xyz (Image Studio) 专用签到流程.

    自研图像生成 SPA（LinuxDO 登录）。签到入口不在页面 CTA：顶栏「积分 N」
    (button.nav-pill) 点击弹出 .modal「每日签到」浮层，浮层内
    button.modal-primary「签到领取积分」→ POST /api/checkin
    → {checkedIn:true, awarded:N, credits:M}（首次取证 +13，50→63）。
    已签态按钮翻成「今日已签到」disabled；重复 POST /api/checkin 幂等安全
    （200 {checkedIn:false, awarded:0, credits 不变}，不重复发积分）。
    严格遵守 P0: 复用共享 9222 profile 登录态,禁止全清 Cookie。
    """
    kind = adapter.kind or "xiebanle"
    site_url = adapter.url or "https://xiebanle.xyz/"
    print(f"  xiebanle flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    # 未登录 → LinuxDO SSO（本站 OAuth 落地邮箱形如 linuxdo_<uid>@id.xiebanle.xyz）
    # 2026-12-09 修复：SPA 水合两拍——wait_text_ready 侧栏 ~1s 即返，body_probe
    # 采样过早时「登录」在、登出态「积分」水合后才消失（登录态 t+2s 才渲染
    # 「积分 102」），即时判定误把已登录页当登出页走 SSO（12-09 实弹复现：
    # probe600 含「登录」不含「积分」→ SSO NO_BUTTON）。settle 2s 后复采样判定。
    await asyncio.sleep(2.0)
    body_probe = await page_text(page, 1200)
    login_btn = page.locator(
        'button:has-text("LinuxDO"), a:has-text("LinuxDO"), '
        'button:has-text("登录"), a:has-text("登录")'
    ).first
    if await login_btn.count() > 0 and await login_btn.is_visible(timeout=1000) and "积分" not in body_probe:
        print("  xiebanle: unauthenticated, attempting LinuxDO SSO...", flush=True)
        try:
            await login_btn.click()
            await asyncio.sleep(1)
        except Exception:
            pass
        status = await try_linuxdo_sso(page, origin_host="xiebanle.xyz", browser=browser)
        if status not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {status}", adapter=kind)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 30, adapter.ready_rounds)
        # 2026-12-09 修复：12-08/12-09 连日实证 SSO 返回 OK/TIMEOUT 后会话仍可能
        # 未建立（页面残留「登录」）。回站后复查登录态，未建立如实报 auth_failed，
        # 防止滑向 no_button 掩盖真实根因。
        post_sso_body = await page_text(page, 800)
        if "积分" not in post_sso_body and "登录" in post_sso_body:
            return fail_result(
                "auth_failed",
                detail=f"SSO returned {status} but session not established: {post_sso_body[:120]}",
                adapter=kind, stage="auth",
            )

    # 第一步：点顶栏「积分 N」按钮打开每日签到弹层
    # 2026-12-09 修复：SPA 水合后「积分」按钮 ~2s 才渲染（逐秒采样实证 t+1s 无、
    # t+2s 在位），即时 count()==0 判定在晨批水合慢时误报 no_button。
    # 改 wait_for_any_visible 等待窗口，等不到再复采样文本判 modal 已开/未登录。
    points_btn = page.locator(
        'button.nav-pill:has-text("积分"), button:has-text("积分")'
    ).first
    points_visible = await points_btn.count() > 0 and await points_btn.is_visible(timeout=1000)
    if not points_visible:
        _, points_found = await wait_for_any_visible(
            page,
            ['button.nav-pill:has-text("积分"), button:has-text("积分")'],
            8.0,
        )
        points_visible = points_found is not None
    if not points_visible:
        body = await page_text(page, 800)
        if "每日签到" in body:
            print("  xiebanle: modal already open, skip points click", flush=True)
        elif "登录" in body and "积分" not in body:
            return fail_result(
                "auth_required", detail=f"points entry absent, page logged out: {body[:120]}",
                adapter=kind, stage="action",
            )
        else:
            return fail_result(
                "no_button", detail=f"积分 entry not found after 8s wait: {body[:120]}",
                adapter=kind, stage="action",
            )
    else:
        print("  xiebanle: clicking 积分 entry...", flush=True)
        action_open = ActionEvidence(
            kind="dom_click",
            target='button.nav-pill:has-text("积分")',
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        try:
            await points_btn.click()
        except Exception as e:
            return fail_result(
                "click_failed", detail=f"click 积分 failed: {e}",
                adapter=kind, action=action_open, stage="action",
            )
        await asyncio.sleep(0.8)

    # 第二步：弹层内已签判定 → 未签则点「签到领取积分」
    modal = page.locator("text=每日签到").first
    if await modal.count() == 0 or not await modal.is_visible(timeout=4000):
        body = await page_text(page, 800)
        return fail_result(
            "no_button", detail=f"每日签到 modal not open after 积分 click: {body[:120]}",
            adapter=kind, stage="action",
        )

    already_btn = page.locator(
        'button.modal-primary:has-text("今日已签到"), button:has-text("今日已签到")'
    ).first
    if await already_btn.count() > 0 and await already_btn.is_visible(timeout=1000):
        return confirmed_done_result("今日已签到 (modal)", adapter=kind)

    sign_btn = page.locator(
        'button.modal-primary:has-text("签到领取积分"), button:has-text("签到领取积分")'
    ).first
    if await sign_btn.count() == 0 or not await sign_btn.is_visible(timeout=3000):
        # 弹层开着但既无「签到领取积分」也无「今日已签到」——按弹层文案兜底判已签
        modal_text = ""
        try:
            modal_text = await page.evaluate(
                "() => Array.from(document.querySelectorAll('.modal')).map(m=>m.innerText||'').join(' ')"
            )
        except Exception:
            pass
        if "今日已签到" in (modal_text or ""):
            return confirmed_done_result("今日已签到 (modal text)", adapter=kind)
        return fail_result(
            "no_button", detail=f"签到领取积分 not found in modal: {(modal_text or '')[:120]}",
            adapter=kind, stage="action",
        )

    print("  xiebanle: clicking 签到领取积分...", flush=True)
    action = ActionEvidence(
        kind="dom_click",
        target='button.modal-primary:has-text("签到领取积分")',
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    try:
        await sign_btn.click()
    except Exception as e:
        return fail_result(
            "click_failed", detail=f"click 签到领取积分 failed: {e}",
            adapter=kind, action=action, stage="action",
        )

    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""
    while time.monotonic() - confirm_started < 12.0:
        await asyncio.sleep(0.5)
        modal_text = ""
        try:
            modal_text = await page.evaluate(
                "() => Array.from(document.querySelectorAll('.modal')).map(m=>m.innerText||'').join(' ')"
            )
        except Exception:
            modal_text = ""
        if "今日已签到" in (modal_text or ""):
            confirmed = True
            confirm_detail = (modal_text or "").strip().replace("\n", " ")[:120]
            break
        body_text = await page_text(page, 1200)
        if "签到成功" in body_text or "今日已签到" in body_text:
            confirmed = True
            confirm_detail = "签到成功" if "签到成功" in body_text else "今日已签到"
            break

    if not confirmed:
        after_text = await page_text(page, 500)
        return fail_result(
            "no_confirm", detail=f"clicked 签到领取积分 but no confirm: {after_text[:100]}",
            adapter=kind, action=action, stage="confirm",
        )

    return confirmed_done_result(
        f"xiebanle 签到成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


async def switched_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """switched.cloud panel Cloud Tokens 每日 Claim — 2026-12-02 接入。

    Filament/Laravel 面板(英文 UI),session 登录复用 9222 共享 profile
    (已登录 qp2625451)。签到 = /tokens 页「Claim today's Cloud Tokens」
    按钮,type=submit 整页 form POST(非 Livewire AJAX)→ 回跳 /tokens。
    已签态 Claim 按钮整体从 DOM 消失,streak 文案翻
    「Day N · claimed · come back tomorrow for X Cloud Tokens」且
    .ph-streak-dot-done 出现 —— 「Claim once a day...」说明文案常驻,
    绝不能当已签锚点。奖励 Day1~7 递增(0.25/日起步),<1 token 不入
    Balance,攒到整数才进账。首签实证 2026-12-02: Day 1 · claimed (+0.25)。
    """
    kind = adapter.kind or "switched"
    site_url = adapter.url or "https://panel.switched.cloud/tokens"
    print(f"  switched flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    # 未登录 → Laravel 登录页(无账密注册,直接失败交人工)
    cur_url = (await page_url(page) or "").lower()
    has_login_form = await page.locator("input[type='password']").count() > 0
    user_menu = await page.locator(".fi-user-menu-trigger").count()
    if "/login" in cur_url or (has_login_form and user_menu == 0):
        return fail_result(
            "auth_required",
            detail=f"switched: not logged in ({cur_url[:100]}); 9222 profile session lost",
            adapter=kind, stage="auth",
        )

    # 已签判定:Claim 按钮消失 + streak 文案含 claimed / done-dot 出现
    body = await page_text(page, 1200)
    claim_btn = page.locator('button:has-text("Claim today")').first
    claim_visible = await claim_btn.count() > 0 and await claim_btn.is_visible(timeout=1000)
    if not claim_visible:
        if "claimed" in body or "· claimed" in body:
            streak_line = next((l for l in body.split("\n") if "claimed" in l), "")[:120]
            await switched_add_runtime_if_enabled(page, kind)
            return confirmed_done_result(f"switched 今日已领取 ({streak_line})", adapter=kind)
        return fail_result(
            "no_button",
            detail=f"Claim button not found and no claimed marker: {body[:120]}",
            adapter=kind, stage="action",
        )

    # 未签 → 点击 Claim(form submit 整页导航,click 后页面会跳转)
    print("  switched: clicking Claim today's Cloud Tokens...", flush=True)
    action = ActionEvidence(
        kind="dom_click",
        target='button:has-text("Claim today\'s Cloud Tokens")',
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    try:
        await claim_btn.click()
    except Exception as e:
        return fail_result(
            "click_failed", detail=f"click Claim failed: {e}",
            adapter=kind, action=action, stage="action",
        )

    # 确认循环:整页 POST 回跳后按钮消失 + streak 文案出现 claimed
    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""
    while time.monotonic() - confirm_started < 20.0:
        await asyncio.sleep(1.0)
        body = await page_text(page, 1200)
        if "claimed" in body:
            still_btn = await page.locator('button:has-text("Claim today")').count() > 0
            if not still_btn:
                confirmed = True
                streak_line = next((l for l in body.split("\n") if "claimed" in l), "")[:120]
                confirm_detail = streak_line.strip().replace("\n", " ")
                break

    if not confirmed:
        after_text = await page_text(page, 500)
        return fail_result(
            "no_confirm", detail=f"clicked Claim but no claimed marker: {after_text[:100]}",
            adapter=kind, action=action, stage="confirm",
        )

    await switched_add_runtime_if_enabled(page, kind)
    return confirmed_done_result(
        f"switched Cloud Tokens 领取成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


async def switched_add_runtime_if_enabled(page, kind: str) -> str:
    """switched.cloud Add runtime 追加动作(2026-12-02 用户要求)。

    /tokens 页 Runtime 卡片的「Add runtime」按钮(Filament ac-btn-action):
    余额 0 token 时后端渲染 disabled(aria-disabled=true);攒够整数 token
    后启用,点击会把 token 兑换成 runtime(每 token +1 天,Plus +2)。
    签到确认后调用:enabled 才点,disabled 静默跳过(常态)。
    追加动作失败不反噬签到结果 —— 只记日志,不抛不 fail。
    """
    try:
        add_btn = page.locator('button:has-text("Add runtime")').first
        if await add_btn.count() == 0 or not await add_btn.is_visible(timeout=2000):
            return "absent"
        if await add_btn.is_disabled(timeout=1000):
            return "disabled"
        before = await page_text(page, 600)
        m = re.search(r"Runtime\n([\d.]+ ?d[^\n]*)", before)
        before_runtime = m.group(1).strip() if m else "?"
        print(f"  switched: Add runtime enabled (runtime was {before_runtime}), clicking...", flush=True)
        await add_btn.click()
        await asyncio.sleep(3)
        after = await page_text(page, 800)
        if "claimed" in after or "Add runtime" in after:
            # 点后可能跳 VPS 页(选择目标)或原地弹确认 —— 无论哪种,点击已发生,
            # 兑换语义由站点自身保证(token 余额 >= 1 才可点)。
            print("  switched: Add runtime clicked (post state unchanged detection skipped)", flush=True)
            return "clicked"
        return "clicked"
    except Exception as exc:
        print(f"  switched: Add runtime skipped ({str(exc)[:80]})", flush=True)
        return "error"


async def receler_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """receler(studio.receler.com, Receler Studio) 专用签到流程 — 2026-12-14 接入.

    自研 Next.js SPA(AI 视频/图像生成器,LinuxDO 登录),非 New API(/api/status
    返回 index.html)。签到入口不在页面 CTA:顶栏「积分 N」点击弹出「积分与
    账号中心」弹层,弹层内「每日签到」卡——未签「立即签到领 +20 积分」(enabled)
    → POST /api/nova/studio/checkin → 按钮翻「今日已签到」disabled=True +
    hint「签到成功！已获得 +20 积分」(首签实证 2026-12-14:+20,300→320,
    streak 1)。奖励 +20/天。与 xiebanle 同构(顶栏积分→弹层→签到),差异:
    弹层标题「积分与账号中心」、按钮含奖励数字(禁 text-is 钉死)。
    会话由共享 9222 profile 提供(LinuxDO 注册),登出态如实报 auth_required。
    严格遵守 P0: 复用共享 profile 登录态,禁止全清 Cookie。
    """
    kind = adapter.kind or "receler"
    site_url = adapter.url or "https://studio.receler.com/"
    print(f"  receler flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    # Next.js 水合:积分按钮 ~2s 后才渲染(同 xiebanle 12-09 教训,先 settle 再判)
    await asyncio.sleep(2.0)

    # 登出态判别:页内无「积分」入口且有「登录」→ 尝试 LinuxDO SSO 后重进一次
    body_probe = await page_text(page, 1200)
    if "积分" not in body_probe and "登录" in body_probe:
        sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
        if sso_status == "OK":
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            except Exception:
                pass
            await bypass_chrome_interstitial_if_needed(page)
            await wait_text_ready(page, 30, adapter.ready_rounds)
            await asyncio.sleep(2.0)
            body_probe = await page_text(page, 1200)
        if "积分" not in body_probe and "登录" in body_probe:
            return fail_result(
                "auth_required", detail=f"points entry absent, page logged out: {body_probe[:120]}",
                adapter=kind, stage="auth",
            )

    # 第一步:点顶栏「积分 N」按钮打开「积分与账号中心」弹层
    # 「积分」是「积分流水」等词的前缀,button 限定 + has-text 防误命中其它元素
    points_sel = 'button:has-text("积分")'
    points_btn = page.locator(points_sel).first
    points_visible = await points_btn.count() > 0 and await points_btn.is_visible(timeout=1000)
    if not points_visible:
        _, points_found = await wait_for_any_visible(page, [points_sel], 8.0)
        points_visible = points_found is not None
    if not points_visible:
        body = await page_text(page, 800)
        if "积分与账号中心" in body:
            print("  receler: modal already open, skip points click", flush=True)
        else:
            return fail_result(
                "no_button", detail=f"积分 entry not found after 8s wait: {body[:120]}",
                adapter=kind, stage="action",
            )
    else:
        print("  receler: clicking 积分 entry...", flush=True)
        action_open = ActionEvidence(
            kind="dom_click",
            target=points_sel,
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        try:
            await points_btn.click()
        except Exception as e:
            return fail_result(
                "click_failed", detail=f"click 积分 failed: {e}",
                adapter=kind, action=action_open, stage="action",
            )
        await asyncio.sleep(0.8)

    # 第二步:弹层开着 → 已签判定 → 未签则点「立即签到领 +N 积分」
    modal = page.locator("text=积分与账号中心").first
    if await modal.count() == 0 or not await modal.is_visible(timeout=4000):
        body = await page_text(page, 800)
        return fail_result(
            "no_button", detail=f"积分与账号中心 modal not open after 积分 click: {body[:120]}",
            adapter=kind, stage="action",
        )

    already_btn = page.locator('button:has-text("今日已签到")').first
    if await already_btn.count() > 0 and await already_btn.is_visible(timeout=1000):
        return confirmed_done_result("今日已签到 (modal)", adapter=kind)

    # 奖励数字随站点配置浮动,锚「立即签到」词根(禁 text-is 钉死 +20)
    sign_sel = 'button:has-text("立即签到")'
    sign_btn = page.locator(sign_sel).first
    if await sign_btn.count() == 0 or not await sign_btn.is_visible(timeout=3000):
        modal_text = ""
        try:
            modal_text = await page.evaluate(
                "() => document.body.innerText || ''"
            )
        except Exception:
            pass
        if "今日已签到" in (modal_text or ""):
            return confirmed_done_result("今日已签到 (modal text)", adapter=kind)
        return fail_result(
            "no_button", detail=f"立即签到 not found in modal: {(modal_text or '')[:120]}",
            adapter=kind, stage="action",
        )

    print("  receler: clicking 立即签到...", flush=True)
    action = ActionEvidence(
        kind="dom_click",
        target=sign_sel,
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    try:
        await sign_btn.click()
    except Exception as e:
        return fail_result(
            "click_failed", detail=f"click 立即签到 failed: {e}",
            adapter=kind, action=action, stage="action",
        )

    # 确认轮询:按钮翻「今日已签到」或弹层/页面出现「签到成功」
    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""
    while time.monotonic() - confirm_started < 12.0:
        await asyncio.sleep(0.5)
        try:
            body_text = await page_text(page, 1200)
        except Exception:
            continue
        if "今日已签到" in body_text or "签到成功" in body_text:
            confirmed = True
            confirm_detail = "签到成功" if "签到成功" in body_text else "今日已签到"
            break

    if not confirmed:
        after_text = await page_text(page, 500)
        return fail_result(
            "no_confirm", detail=f"clicked 立即签到 but no confirm: {after_text[:100]}",
            adapter=kind, action=action, stage="confirm",
        )

    return confirmed_done_result(
        f"receler 签到成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


async def pool_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """pool.983698.xyz 专用签到流程.

    React SPA,侧栏「我的信息」(subscriptions)是 in-app tab,URL 不改 hash/path。
    2026-10-01 站点改版:每日签到从「商店」Tab 迁移到「我的信息」Tab
    (紧跟手机绑定表单后);商店 Tab 的 reward 面板已改为「兑换邀请码」
    (POST /api/user/store/invites,消耗积分)——绝不可点击,选择器必须
    锚定「立即签到」文案。
    未签: button.primary「立即签到」→ POST /api/user/checkin → toast「签到成功，获得 10 积分」
         随后按钮翻成 disabled「今日已签到」。
    已签: button.primary disabled「今日已签到」。常驻「每日签到」标题绝不能当已签。
    登录: 未登录落 auth 页,点「LinuxDo 登录 / 注册」走 /api/auth/linuxdo/start。
    严格遵守 P0: 复用共享 9222 profile 登录态,禁止全清 Cookie。
    """
    kind = adapter.kind or "pool"
    site_url = adapter.url or "https://pool.983698.xyz/"
    print(f"  pool flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    login_btn = page.locator(
        'button:has-text("LinuxDo 登录 / 注册"), '
        'button:has-text("LinuxDo 登录"), '
        'a:has-text("LinuxDo 登录 / 注册")'
    ).first
    if await login_btn.count() > 0 and await login_btn.is_visible(timeout=1000):
        print("  pool: unauthenticated, attempting LinuxDO SSO...", flush=True)
        try:
            await login_btn.click()
            await asyncio.sleep(1)
        except Exception:
            pass
        status = await try_linuxdo_sso(page, origin_host="pool.983698.xyz", browser=browser)
        if status not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {status}", adapter=kind)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 30, adapter.ready_rounds)

    info_tab = page.locator('button:has-text("我的信息")').first
    if await info_tab.count() == 0 or not await info_tab.is_visible(timeout=2000):
        body = await page_text(page, 800)
        return fail_result("no_tab", detail=f"我的信息 tab not found: {body[:120]}", adapter=kind, stage="action")
    print("  pool: clicking 我的信息 tab...", flush=True)
    try:
        await info_tab.click()
    except Exception as e:
        return fail_result("click_failed", detail=f"click 我的信息 failed: {e}", adapter=kind, stage="action")
    await asyncio.sleep(0.8)
    await wait_text_ready(page, 20, max(adapter.ready_rounds or 8, 6))

    already_btn = page.locator(
        'button.primary:has-text("今日已签到"), button:has-text("今日已签到")'
    ).first
    if await already_btn.count() > 0 and await already_btn.is_visible(timeout=1000):
        return confirmed_done_result("今日已签到", adapter=kind)

    body_text = await page_text(page, 2000)
    if "今日已签到" in body_text and "立即签到" not in body_text:
        return confirmed_done_result("今日已签到", adapter=kind)

    checkin_btn = page.locator(
        'button.primary:has-text("立即签到"), button:has-text("立即签到")'
    ).first
    if await checkin_btn.count() == 0 or not await checkin_btn.is_visible(timeout=2000):
        body_fresh = await page_text(page, 800)
        if "今日已签到" in body_fresh:
            return confirmed_done_result("今日已签到", adapter=kind)
        return fail_result("no_button", detail=f"立即签到 not found after 我的信息: {body_fresh[:120]}", adapter=kind, stage="action")

    print("  pool: clicking 立即签到...", flush=True)
    action = ActionEvidence(
        kind="dom_click",
        target='button.primary:has-text("立即签到")',
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    try:
        await checkin_btn.click()
    except Exception as e:
        return fail_result("click_failed", detail=f"click 立即签到 failed: {e}", adapter=kind, action=action, stage="action")

    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""
    while time.monotonic() - confirm_started < 12.0:
        await asyncio.sleep(0.5)
        toast_text = ""
        try:
            toast_text = await page.evaluate('''() => {
                const toasts = document.querySelectorAll(".toast, [role='status'], .alert, [class*='notification'], [class*='message'], [class*='toast']");
                return Array.from(toasts).map(t => t.innerText || "").join(" ");
            }''')
        except Exception:
            toast_text = ""
        if "签到成功" in toast_text:
            confirmed = True
            confirm_detail = toast_text[:120]
            break
        card_text = await page_text(page, 2000)
        if "签到成功" in card_text or "今日已签到" in card_text:
            confirmed = True
            confirm_detail = "签到成功" if "签到成功" in card_text else "今日已签到"
            break
        done_btn = page.locator('button:has-text("今日已签到")').first
        if await done_btn.count() > 0 and await done_btn.is_visible(timeout=400):
            confirmed = True
            confirm_detail = "今日已签到"
            break

    if not confirmed:
        after_text = await page_text(page, 500)
        return fail_result("no_confirm", detail=f"clicked 立即签到 but no confirm: {after_text[:100]}", adapter=kind, action=action, stage="confirm")

    return confirmed_done_result(
        f"pool 签到成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


def _sub2api_done_state(
    badge_text: str,
    btn_text: str,
    *,
    disabled: bool = False,
    include_badge_claimed: bool = False,
) -> bool:
    """Detect done state on sub2api badge/button labels while rejecting exhausted pools."""
    badge_clean = "" if _CHECKIN_EXHAUSTED_RE.search(badge_text or "") else _neutralize_weak_checkin_noise(badge_text or "")
    btn_clean = "" if _CHECKIN_EXHAUSTED_RE.search(btn_text or "") else _neutralize_weak_checkin_noise(btn_text or "")
    if "今日已签" in badge_clean or "今日已签到" in btn_clean or "已领取" in btn_clean:
        return True
    if include_badge_claimed and "已领取" in badge_clean:
        return True
    return bool(disabled and ("已签" in btn_clean or "已领取" in btn_clean or "今日已签" in btn_clean))


async def sub2api_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """sub2api (sub2api.0api.me) 专属签到流程.

    2026-09-25 接入:
    纯账号密码站(在 签到公益站账密.md 注册)。
    签到入口从 /profile 迁移至 /custom/activity，主页面通过 iframe 嵌入 /operations-ui/。
    Playwright 顶层 locator 无法穿透 child iframe，因此必须:
      1) 确保登录态(若未登录去 /login 执行纯账密登录，再前往 /custom/activity)。
      2) 轮询等待 operations-ui iframe 加载完毕。
      3) 在 iframe 内部定位 #checkin-badge 与 #checkin 按钮。
      4) 判定已签态：badge 为「今日已签」或 #checkin 为 disabled 且文本含「今日已签到」-> ALREADY。
      5) 未签：点击 #checkin「立即签到」，等待 toast 出现「签到成功」或 badge/button 状态变为「今日已签」-> OK。
    严格遵守 P0: 复用 9222 共享 profile 登录态，禁止全清 Cookie。
    """
    kind = adapter.kind or "sub2api"
    site_url = adapter.url or "https://sub2api.0api.me/custom/activity"
    # iframe 参数化(chatflowsai 同构站):缺省回落 sub2api.0api.me 原值。
    iframe_hint = adapter.iframe_url_hint or "operations-ui"
    btn_id = adapter.iframe_btn_id or "checkin"
    print(f"  sub2api flow: {adapter.name} (iframe_hint={iframe_hint}, btn=#{btn_id})", flush=True)

    # 1. 确保登录态
    if get_account_credential(adapter.name):
        await _ensure_account_logged_in(page, adapter)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    await dismiss_obstructing_dialogs(page, stage="sub2api_init")

    cur_url = (await page_url(page) or "").lower()
    if "/login" in cur_url or await page.locator("input[type='password']").count() > 0:
        print("  sub2api: redirected to login or password input visible, attempting login...", flush=True)
        login_status = await try_account_login_if_needed(page, adapter)
        if login_status != "OK":
            return fail_result("auth_required", detail=f"sub2api login {login_status}", adapter=kind, stage="login")
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 30, adapter.ready_rounds)
        await dismiss_obstructing_dialogs(page, stage="sub2api_post_login")

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # 2. 定位签到 iframe(特征参数化:sub2api=operations-ui, chatflowsai=/checkin/)
    # deadline 40s:chatflowsai SPA 新 tab 冷启动水合实测 ~25-30s 才挂 iframe
    # (2026-11-25 真机取证,15s 窗口必超时 no_frame);sub2api 原 iframe 快速
    # 出现,不受影响。
    target_frame = None
    deadline = time.monotonic() + 40.0
    while time.monotonic() < deadline:
        for f in page.frames:
            if iframe_hint in (f.url or "").lower():
                target_frame = f
                break
        if target_frame is not None:
            break
        await asyncio.sleep(0.5)

    if target_frame is None:
        return fail_result("no_frame", detail=f"sub2api-family iframe ({iframe_hint}) not found", adapter=kind, stage="action")

    # 等待 iframe 内签到按钮元素就绪
    btn = target_frame.locator(f"#{btn_id}").first
    badge = target_frame.locator(f"#{btn_id}-badge").first

    try:
        await btn.wait_for(state="attached", timeout=10000)
    except Exception as e:
        return fail_result("no_button", detail=f"#{btn_id} button not attached: {e}", adapter=kind, stage="action")

    # 3. 判定已签态 (幂等)。chatflowsai 已签文案是「已领取，等待下次 12:00」
    # (2026-11-24 真机取证),与 sub2api 的「今日已签到」共用 disabled 判定。
    btn_text = ""
    badge_text = ""
    try:
        btn_text = (await btn.inner_text(timeout=2000) or "").strip()
        badge_text = (await badge.inner_text(timeout=2000) or "").strip() if await badge.count() > 0 else ""
    except Exception:
        pass

    # openminds(openminds.one /claim/ iframe)—— 2026-12-21 接入分支。
    # ①已领确认:load() 渲染的 #avail 大字「余额已满」= 今天已补满无需动作;
    #   toast「已到账 $X.XX」= 本次点击刚到账。都是正常完成态,不算 exhausted。
    # ②#b1 disabled + 「用掉一些再来领」= balance≈target 且今日没用量(可领额
    #   只剩差额 $0.05 级),站方业务语义就是「今天无事可做」→ keep_pending
    #   (FAIL+pending_result 语义:不标 done 防误判已签,不标 failed 防不再重试)。
    #   这与 sub2api/chatflowsai 的「disabled=已签」完全不同,不能走旧判定。
    is_openminds = "openminds.one" in (site_url or "").lower()

    async def _openminds_state(frame, button, b_text: str):
        if not is_openminds:
            return None
        frame_txt = ""
        try:
            frame_txt = await frame.evaluate("() => document.body ? document.body.innerText : ''") or ""
        except Exception:
            pass
        if "已到账" in frame_txt:
            sig = re.search(r"已到账\s*\$?[\d.]+", frame_txt)
            return confirmed_done_result(f"openminds 已到账 ({sig.group(0) if sig else 'toast'})", adapter=kind)
        if (
            ("余额已满" in frame_txt or "用掉一些再来领" in (b_text or ""))
            and await button.count() > 0
            and not await button.is_enabled()
        ):
            return pending_result(
                "not_due",
                detail="openminds 余额已满且今日无用量,#b1 业务性 disabled(差额可领后自然解锁)",
                adapter=kind,
            )
        return None

    if is_openminds:
        om_state = await _openminds_state(target_frame, btn, btn_text)
        if om_state is not None:
            return om_state
        # 未满或 iframe 尚未水合完成:进入下方 enable 等待 / 点击流程
    else:
        if _sub2api_done_state(badge_text, btn_text):
            return confirmed_done_result(f"sub2api 已签到 (badge={badge_text}, btn={btn_text})", adapter=kind)
        try:
            if await btn.count() > 0 and not await btn.is_enabled() and _sub2api_done_state("", btn_text, disabled=True):
                return confirmed_done_result(f"sub2api 已签到 (btn disabled: {btn_text})", adapter=kind)
        except Exception:
            pass

    if "未开放" in badge_text:
        return fail_result("not_enabled", detail=f"sub2api 签到未开放 (badge={badge_text})", adapter=kind, stage="action")

    # 3.5 disabled 兜底 (2026-12-09 chatflowsai_win 晨批取证): 已领轮次里按钮可能
    # 保持 disabled 但文本仍是默认「签到领取」(badge 滞后/组件水合残留),旧逻辑会
    # 直接 click disabled 按钮 → Playwright 等 actionability 30s 超时 click_failed。
    # 处置: 先等 enable 窗口 (SPA/iframe 水合后按钮才 enable,真机实测 ~5-8s,
    # 2026-12-09 20:26 二次实弹: 2s+reload 重读仍 disabled,8s 窗口探测同刻可点);
    # 窗口内变 enabled → 直接掉出分支去 click; 仍 disabled 且文案含已领/已签 →
    # confirmed_done; 仍 disabled 且无状态 → reload 父页取新 iframe 重读一次;
    # 依旧 disabled → 明确 button_disabled 失败, 绝不带 disabled 按钮进 click。
    try:
        if not await btn.is_enabled():
            enable_deadline = time.monotonic() + 10.0
            while time.monotonic() < enable_deadline:
                await asyncio.sleep(1.0)
                if await btn.count() == 0 or await btn.is_enabled():
                    break
                btn_text = (await btn.inner_text(timeout=1000) or "").strip()
                if is_openminds:
                    om_state = await _openminds_state(target_frame, btn, btn_text)
                    if om_state is not None:
                        return om_state
                elif _sub2api_done_state("", btn_text, disabled=True):
                    return confirmed_done_result(f"sub2api 已签到 (btn disabled wait: {btn_text})", adapter=kind)
                badge_text = (await badge.inner_text(timeout=500) or "").strip() if await badge.count() > 0 else ""
                if not is_openminds and _sub2api_done_state(badge_text, "", include_badge_claimed=True):
                    return confirmed_done_result(f"sub2api 已签到 (badge during wait: {badge_text})", adapter=kind)
            if not await btn.is_enabled():
                btn_text = (await btn.inner_text(timeout=2000) or "").strip()
                badge_text = (await badge.inner_text(timeout=2000) or "").strip() if await badge.count() > 0 else ""
                if is_openminds:
                    om_state = await _openminds_state(target_frame, btn, btn_text)
                    if om_state is not None:
                        return om_state
                elif _sub2api_done_state(badge_text, btn_text, disabled=True):
                    return confirmed_done_result(f"sub2api 已签到 (btn disabled late-read: {btn_text})", adapter=kind)
                if "未开放" in badge_text:
                    return fail_result("not_enabled", detail=f"sub2api 签到未开放 (badge={badge_text})", adapter=kind, stage="action")
                try:
                    await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                except Exception:
                    pass
                await wait_text_ready(page, 30, adapter.ready_rounds)
                reloaded = None
                reload_deadline = time.monotonic() + 20.0
                while time.monotonic() < reload_deadline:
                    for f in page.frames:
                        if iframe_hint in (f.url or "").lower():
                            reloaded = f
                            break
                    if reloaded is not None:
                        break
                    await asyncio.sleep(0.5)
                if reloaded is None:
                    return fail_result("no_frame", detail=f"iframe ({iframe_hint}) lost after disabled-reload", adapter=kind, stage="action")
                target_frame = reloaded
                btn = target_frame.locator(f"#{btn_id}").first
                badge = target_frame.locator(f"#{btn_id}-badge").first
                await btn.wait_for(state="attached", timeout=10000)
                btn_text = (await btn.inner_text(timeout=2000) or "").strip()
                badge_text = (await badge.inner_text(timeout=2000) or "").strip() if await badge.count() > 0 else ""
                if is_openminds:
                    om_state = await _openminds_state(target_frame, btn, btn_text)
                    if om_state is not None:
                        return om_state
                elif _sub2api_done_state(badge_text, btn_text, disabled=True):
                    return confirmed_done_result(f"sub2api 已签到 (disabled+reload re-read: {btn_text})", adapter=kind)
                if not await btn.is_enabled():
                    return fail_result(
                        "button_disabled",
                        detail=f"#{btn_id} still disabled after reload (btn='{btn_text}', badge='{badge_text}')",
                        adapter=kind, stage="action",
                    )
    except Exception as e:
        return fail_result("button_disabled", detail=f"disabled-state handling failed: {e}", adapter=kind, stage="action")

    # 4. 点击「立即签到」
    action = ActionEvidence(
        kind="dom_click",
        target=f"iframe#{btn_id}",
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    print(f"  sub2api: clicking #{btn_id} (current btn='{btn_text}', badge='{badge_text}')...", flush=True)
    try:
        await btn.click()
    except Exception as e:
        return fail_result("click_failed", detail=f"click #{btn_id} failed: {e}", adapter=kind, action=action, stage="action")

    # 5. 轮询确认签到回执 (15s)
    confirm_started = time.monotonic()
    confirmed = False
    confirm_detail = ""

    while time.monotonic() - confirm_started < 15.0:
        await asyncio.sleep(0.8)
        # 检查 toast 提示
        try:
            toast_text = await target_frame.evaluate('''() => {
                const el = document.querySelector("#toast");
                return el ? (el.textContent || "") : "";
            }''')
        except Exception:
            toast_text = ""

        if "今天已经签到过了" in toast_text:
            return confirmed_done_result(f"sub2api 今天已经签到过了 ({toast_text})", adapter=kind)
        if "签到成功" in toast_text:
            confirmed = True
            confirm_detail = toast_text[:120]
            break

        # openminds:go() 把回执写进 #m1(无 #toast):「领取中…」→
        # 「已到账 $X.XX，可以在「兑换记录」里看到」或错误 <span class="bad">。
        # 401 文案「登录已过期」= 会话失效,归 auth_required 而非 no_confirm。
        if "openminds.one" in (site_url or "").lower():
            try:
                m1_text = await target_frame.evaluate('''() => {
                    const el = document.querySelector("#m1");
                    return el ? (el.textContent || "") : "";
                }''')
            except Exception:
                m1_text = ""
            m1_text = (m1_text or "").strip()
            if "已到账" in m1_text:
                confirmed = True
                sig = re.search(r"已到账\s*\$?[\d.]+", m1_text)
                confirm_detail = sig.group(0) if sig else m1_text[:120]
                break
            if "登录已过期" in m1_text or "登录已过期" in (btn_text or ""):
                return fail_result("auth_required", detail=f"openminds JWT 过期: {m1_text[:80]}", adapter=kind, action=action, stage="confirm")
            continue

        # 检查 badge 与 button(sub2api:今日已签/今日已签到; chatflowsai:已领取)
        try:
            cur_badge = (await badge.inner_text(timeout=500) or "").strip() if await badge.count() > 0 else ""
            cur_btn = (await btn.inner_text(timeout=500) or "").strip()
            if "今日已签" in cur_badge or "今日已签到" in cur_btn or "已领取" in cur_btn:
                confirmed = True
                confirm_detail = f"badge={cur_badge}, btn={cur_btn}"
                break
        except Exception:
            pass

    if not confirmed:
        return fail_result("no_confirm", detail=f"clicked #{btn_id} but no confirm (toast={toast_text})", adapter=kind, action=action, stage="confirm")

    return confirmed_done_result(
        f"sub2api 签到成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


async def nailao_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """nailao (nailao.biz 奶酪公益站) 签到 — 2026-10-27 改版后的专用流程。

    改版后的会话模型决定了通用 newapi_profile 流程必然失败:
    - 登录响应只发 new_api_refresh cookie,access_token 是纯 Bearer 模式、
      只存在于 SPA 内存,整页 reload 即丢——「goto /profile」必然回到 /sign-in
      (auth_required 假象,实为会话模型变更,非凭据失效);
    - refresh cookie 被服务端单会话策略吊销(AUTH_SESSION_REVOKED),跨页不可依赖;
    - 登录后的 UI 无「立即签到」CTA,真签到入口是 POST /api/user/checkin
      (需 Authorization: Bearer <token>)。

    流程(全部在同一个 page 内,token 不出页面、不落日志):
      1) 打开 /sign-in;已有会话则页面自带 token,直接跳到步骤 3 的探测
      2) 凭据填写(账密来自 签到公益站账密.md)→ 勾选协议 → 提交
      3) 从页面后续 /api/user/* 请求头里拦截 Bearer token
      4) 同页 fetch POST /api/user/checkin:success:true → OK(带 quota_awarded);
         「今日已签到」→ ALREADY;401 → auth_required;其他 → no_grant
    严格遵守 P0: 复用 9222 会话,禁止 clear_cookies;token 不写日志/不入库。
    """
    kind = adapter.kind or "nailao"
    site_url = adapter.url or "https://nailao.biz/sign-in"
    print(f"  nailao flow: {adapter.name}", flush=True)

    creds = get_account_credential(adapter.name)
    if not creds:
        return fail_result("auth_required", detail="nailao: no registered credential", adapter=kind, stage="auth")

    try:
        await page.goto(site_url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
    except Exception as exc:
        return fail_result("upstream_unavailable", detail=f"goto sign-in: {str(exc)[:80]}", adapter=kind)
    await asyncio.sleep(3)

    # 拦截页面自己发出的 Bearer(nailao 的 token 只活在 SPA 内存,唯一可靠
    # 的获取方式是监听它自己的 /api/user/* 请求)。
    bearer_box: dict[str, str] = {}

    async def _capture_bearer(req):
        try:
            if "nailao.biz/api/user/" in req.url and "login" not in req.url and "refresh" not in req.url:
                h = await req.all_headers()
                auth = (h or {}).get("authorization", "")
                if auth.startswith("Bearer "):
                    bearer_box["token"] = auth[len("Bearer "):]
        except Exception:
            pass

    page.on("request", lambda req: asyncio.ensure_future(_capture_bearer(req)))

    login_ok = False
    try:
        pw_count = await page.locator("input[type='password']").count()
    except Exception:
        pw_count = 0

    if pw_count:
        try:
            await page.locator("input[name='username']").first.click(timeout=3000)
            await page.keyboard.type(creds[0], delay=30)
            await page.locator("input[type='password']").first.click(timeout=3000)
            await page.keyboard.type(creds[1], delay=30)
            # 协议复选框是 aria-hidden 的原生 checkbox(id=legal-consent),
            # 点击其 label / force 点本体都点不到,只能 JS click 同步 React state
            await page.evaluate(
                "() => { const el = document.getElementById('legal-consent'); if (el) el.click(); }"
            )
            await asyncio.sleep(2)
            btns = page.locator("button:has-text('登录')")
            submitted = False
            for i in range(await btns.count()):
                b = btns.nth(i)
                if (await b.get_attribute("type")) == "submit" and not await b.is_disabled():
                    await b.click(timeout=5000)
                    submitted = True
                    break
            if not submitted:
                return fail_result("no_button", detail="nailao: 登录按钮未启用(协议勾选/表单校验未过)", adapter=kind, stage="auth")
            for _ in range(12):
                await asyncio.sleep(1)
                if "/sign-in" not in (page.url or ""):
                    break
            await asyncio.sleep(5)  # 等 SPA 首屏 API(user/models 等)发出,带出 Bearer
            login_ok = "/sign-in" not in (page.url or "")
            if not login_ok:
                return fail_result("auth_required", detail="nailao: 登录后未离开 /sign-in(账密错误或站点变更)", adapter=kind, stage="auth")
            print("  nailao: account login OK", flush=True)
        except Exception as exc:
            return fail_result("auth_required", detail=f"nailao login error: {str(exc)[:80]}", adapter=kind, stage="auth")
    else:
        print("  nailao: no password form (maybe logged in)", flush=True)

    await asyncio.sleep(2)
    token = bearer_box.get("token", "")
    if not token:
        # 未捕获到页面请求的 token:可能已登录但 SPA 静默。触发一次客户端导航
        # 让它发 API,再等一轮。
        try:
            await page.evaluate("() => { window.history.pushState({}, '', '/dashboard/overview'); window.dispatchEvent(new PopStateEvent('popstate')); }")
            await asyncio.sleep(4)
        except Exception:
            pass
        token = bearer_box.get("token", "")
    if not token:
        return fail_result("auth_required", detail="nailao: 未拦截到 Bearer token(会话未建立或站点再改版)", adapter=kind, stage="auth")

    # 同页带 Bearer 调签到 API。quota 数字只回传格式化文本,token 绝不落日志。
    checkin = await page.evaluate(
        """async (t) => {
            const r = await fetch('/api/user/checkin', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + t },
                body: '{}',
            });
            let body = null; try { body = await r.json(); } catch (e) {}
            const d = (body && body.data) || {};
            return {
                status: r.status,
                success: !!(body && body.success === true),
                message: (body && body.message) || '',
                quota_awarded: typeof d.quota_awarded_display === 'number' ? d.quota_awarded_display : null,
            };
        }""",
        token,
    )
    status = (checkin or {}).get("status")
    message = str((checkin or {}).get("message", ""))[:80]
    print(f"  nailao checkin api -> status={status} message={message}", flush=True)

    if status == 401 or status == 403:
        return fail_result("auth_required", detail=f"nailao checkin api 401 ({message})", adapter=kind, stage="auth")
    if (checkin or {}).get("success"):
        quota = (checkin or {}).get("quota_awarded")
        detail = f"nailao 签到成功 (+{quota} 🧀)" if quota is not None else "nailao 签到成功"
        action = ActionEvidence(
            kind="api_post",
            target="/api/user/checkin",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        return ok_result(
            "OK",
            adapter=kind,
            detail=detail,
            action=action,
            confirmation=dom_confirmation(f"签到成功 +{quota} 🧀" if quota is not None else "签到成功", done_state=True),
            pre_state="PENDING",
            post_state="DONE",
            transition="PENDING_TO_DONE",
            attribution="runner",
        )
    if re.search(r"今日已签到|今天已经签到|already", message, re.I):
        return ok_result(
            "ALREADY", adapter=kind, detail=f"nailao {message}",
            action=ActionEvidence(kind="none"),
            confirmation=dom_confirmation(message, done_state=True),
            pre_state="DONE", post_state="DONE", transition="NONE", attribution="site",
        )
    return fail_result("no_grant", detail=f"nailao checkin api: {message}", adapter=kind, stage="confirm")


_LUCKY_LEAF_FIRST = 'button[aria-label="翻开第 1 片四叶草"], button[aria-label="第 1 片四叶草"], button[aria-label*="第 1 片四叶草"]'


_LUCKY_LEAF_ALL = 'button[aria-label*="第 "][aria-label*="片四叶草"], button.site-draw-button'


async def lucky_flip_first_leaf(page) -> CheckinResult | None:
    """lucky0625 福利小站:签到成功后翻开「第 1 片四叶草」卡片.

    签到完成页面出现一排卡片(第 1..N 片四叶草),需点第一片才算翻完。
    今日已翻过(全部 disabled)-> 幂等 ALREADY;签到态未就绪 -> None;
    翻卡后按完成态返回 OK。
    """
    kind = "browser"
    text0 = await page_text(page, 900)
    if not is_valid_checkin_confirm(text0) and "翻开一片四叶草" not in text0:
        return None

    all_leaves = page.locator(_LUCKY_LEAF_ALL)
    try:
        n = await all_leaves.count()
    except Exception:
        n = 0
    if n > 0:
        dl = []
        for i in range(n):
            try:
                dl.append(bool(await all_leaves.nth(i).is_disabled()))
            except Exception:
                dl.append(False)
        if dl and all(dl):
            print("  lucky flip: all leaves disabled -> already flipped today", flush=True)
            return ok_result(
                "ALREADY", adapter=kind, detail="已翻过今日四叶草",
                action=ActionEvidence(kind="none"),
                confirmation=dom_confirmation("已翻开四叶草", done_state=True),
            )

    first = page.locator(_LUCKY_LEAF_FIRST).first
    try:
        if not await first.is_visible(timeout=1500):
            return None
    except Exception:
        return None
    print("  lucky flip: click 第 1 片四叶草", flush=True)
    try:
        await first.click(timeout=3000, force=True)
    except Exception as e:
        print(f"  lucky flip click failed: {e}", flush=True)
        return None
    # 整合后轮询验证:所有卡片应变为 disabled(今日已抽完),或出现「明天」文案。
    for _ in range(6):
        await asyncio.sleep(0.8)
        try:
            leaves = page.locator(_LUCKY_LEAF_ALL)
            cnt = await leaves.count()
            dl = []
            for i in range(cnt):
                try:
                    dl.append(bool(await leaves.nth(i).is_disabled()))
                except Exception:
                    dl.append(False)
            if cnt > 0 and all(dl):
                break
            txt = await page_text(page, 600)
            if "明天" in txt and "翻" not in txt:
                break
        except Exception:
            break
    print("  lucky flip: confirmed(第一片已翻开)", flush=True)
    return confirmed_done_result(
        "翻开一片四叶草",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target="第 1 片四叶草",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def lucky_flip_if_needed(page, site_url: str) -> CheckinResult | None:
    """签到成功后(含已签到未翻卡)补播翻第一片四叶草。

    flip 命中 OK 时返回该结果;否则返回 None 让上层按原始确认处理。
    供 _click_cta_and_confirm 与 legacy_checkin_on_page 两处复用。
    """
    if not is_lucky_flip_site(site_url):
        return None
    flip = await lucky_flip_first_leaf(page)
    if flip is not None and flip.status == "OK":
        flip.pre_state = "PENDING"
        flip.post_state = "DONE"
        return flip
    return None


_PIPI_CONSOLE_CTA_SELECTORS = (
    "#checkinBtn",
    "#mpCheckinBtn",
    'button[data-act="checkin"]',
)


async def _pipiwangcom_console_ready(page) -> bool:
    """签到按钮只在登录后的 /app/ 控制台可见;未登录落地页 showcase 卡片也含「签到」字样。"""
    try:
        btn, _ = await first_visible(page, _PIPI_CONSOLE_CTA_SELECTORS, timeout_each=700)
    except Exception:
        return False
    if btn is not None:
        return True
    try:
        has_token = bool(await page.evaluate("() => !!localStorage.getItem('pipi_pc_token')"))
    except Exception:
        has_token = False
    if not has_token:
        return False
    for _ in range(8):
        await asyncio.sleep(0.5)
        try:
            btn, _ = await first_visible(page, _PIPI_CONSOLE_CTA_SELECTORS, timeout_each=400)
        except Exception:
            return False
        if btn is not None:
            return True
    return False


async def _pipiwangcom_login(page) -> str:
    """皮皮智绘 2026-10-25 / 2026-12-17 改版后的登录入口。

    未登录落地页含「进入控制台」「登录 / 注册」和 showcase 展卡;
    点击「进入控制台」打开遮罩层 →「Linux.do 登录」→ connect.linux.do 授权 → /app/。
    """
    # 遮罩层可能已由站点自己弹开;此时「进入控制台」被盖住,别再点,否则宽泛的
    # 「登录」选择器会命中遮罩层里的「账号密码登录」并提交空表单。
    try:
        overlay_open = await page.locator(
            'button.btn-linux:has-text("Linux.do")'
        ).first.is_visible(timeout=400)
    except Exception:
        overlay_open = False
    if not overlay_open:
        for sel in (
            'button.btn-primary:has-text("进入控制台")',
            'button.ion-login',
            'button:has-text("进入控制台")',
            'button.btn-ghost:has-text("登录")',
        ):
            try:
                await page.click(sel, timeout=3000)
                break
            except Exception:
                continue
        else:
            print("  pipiwangcom login: NO_BUTTON at opener", flush=True)
            return "NO_BUTTON"
        await asyncio.sleep(0.8)
    try:
        linux_sel = 'button.btn-linux:has-text("Linux.do")'
        btn_linux = page.locator(linux_sel).first if hasattr(page, "locator") else None
        if btn_linux is not None and hasattr(btn_linux, "wait_for") and hasattr(btn_linux, "click"):
            await btn_linux.wait_for(state="visible", timeout=6000)
            await btn_linux.click(timeout=4000, no_wait_after=True)
        else:
            await page.click(linux_sel, timeout=6000)
    except Exception as exc:
        print(f"  pipiwangcom login: NO_BUTTON at linuxdo_btn ({exc})", flush=True)
        return "NO_BUTTON"
    for _ in range(max(1, int(SSO_TIMEOUT_S))):
        await asyncio.sleep(1.0)
        try:
            url = await page_url(page)
        except Exception:
            continue
        if is_linuxdo_authorize_url(url):
            await _approve_linuxdo_authorize(page)
            continue
        if "pipiwangcom.com" in url and await _pipiwangcom_console_ready(page):
            return "OK"
    return "TIMEOUT"


_TIANJI_URL = "https://api.tianji.cc.cd/games/"


async def _tianji_probe_state(page) -> dict:
    """Inspect both daily check-ins on api.tianji.cc.cd/games/."""
    try:
        res = await page.evaluate(
            """() => {
              const ck = document.getElementById('gCheckin');
              const ckMsg = document.getElementById('gCkMsg');
              const memBtn = document.getElementById('gMemStart');
              const memBadge = document.getElementById('gMemBadge');
              const memOut = document.getElementById('gMemOut');
              const tip = document.getElementById('gLoginTip');
              const user = document.getElementById('gUser');
              const bal = document.getElementById('gBal');
              const tipShown = !!tip && getComputedStyle(tip).display !== 'none';
              return {
                loggedOut: tipShown || ((user?.innerText || '').trim() === '未登录'),
                loading: (user?.innerText || '').includes('检测登录状态中'),
                userText: (user?.innerText || '').trim(),
                ckText: (ck?.innerText || '').trim(),
                ckDisabled: !!ck?.disabled,
                ckMsg: (ckMsg?.innerText || '').trim(),
                memBtnText: (memBtn?.innerText || '').trim(),
                memDisabled: !!memBtn?.disabled,
                memBadge: (memBadge?.innerText || '').trim(),
                memOut: (memOut?.innerText || '').trim(),
                bal: (bal?.innerText || '').trim(),
              };
            }"""
        )
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


async def _tianji_read_memory_deck(page) -> list[str]:
    """Return the data-sym list for the 12 memory cards inside #gMemGrid."""
    try:
        syms = await page.evaluate(
            "() => [...document.querySelectorAll('#gMemGrid .mcard')].map(el => el.dataset?.sym || '')"
        )
        return list(syms) if isinstance(syms, list) else []
    except Exception:
        return []


async def _tianji_click(locator) -> bool:
    """Click a /games/ control reliably even when 3D .tilt CSS animation shifts layout."""
    try:
        await locator.click(timeout=3000)
        return True
    except Exception:
        try:
            await locator.evaluate("(el) => el.click()")
            return True
        except Exception:
            return False


async def _tianji_wait_settled(page, ready_rounds: int) -> None:
    """Wait for static HTML and async loadAcc() on /games/ to finish."""
    await wait_text_ready(page, 40, max(int(ready_rounds or 15), 15))
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        st = await _tianji_probe_state(page)
        if st and not st.get("loading"):
            return
        body = await page_text(page, 800)
        if body and "检测登录状态中" not in body:
            return
        await asyncio.sleep(0.5)


def _tianji_primary_done(st: dict) -> bool:
    ck_text = st.get("ckText") or ""
    return bool(st.get("ckDisabled")) or ("今日已签到" in ck_text)


def _tianji_memory_done(st: dict) -> bool:
    badge = st.get("memBadge") or ""
    btn_text = st.get("memBtnText") or ""
    mem_out = st.get("memOut") or ""
    return (
        ("今日已领" in badge)
        or (bool(st.get("memDisabled")) and "今日挑战已完成" in btn_text)
        or ("挑战完成" in mem_out)
    )


def _tianji_extract_amount(text: str) -> str:
    m = re.search(r"\+\$?\s*(\d+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


async def _tianji_complete_primary(page) -> tuple[str, ActionEvidence | None, str]:
    st = await _tianji_probe_state(page)
    if _tianji_primary_done(st):
        return "ALREADY", None, st.get("ckMsg") or st.get("ckText") or "今日已签到"
    if not st.get("ckText"):
        return "NO_BUTTON", None, "#gCheckin missing"
    action = ActionEvidence(
        kind="dom_click",
        target="#gCheckin",
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    if not await _tianji_click(page.locator("#gCheckin").first):
        return "CLICK_FAILED", action, "click #gCheckin failed"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        await asyncio.sleep(0.5)
        st = await _tianji_probe_state(page)
        msg = st.get("ckMsg") or ""
        if _tianji_primary_done(st) or "签到成功" in msg:
            return "OK", action, msg or "签到成功"
        if any(err in msg for err in ("签到失败", "过期")):
            return "NO_CONFIRM", action, msg
    return "NO_CONFIRM", action, st.get("ckMsg") or st.get("ckText") or "primary no confirm"


async def _tianji_complete_memory(page) -> tuple[str, ActionEvidence | None, str]:
    st = await _tianji_probe_state(page)
    if _tianji_memory_done(st):
        return "ALREADY", None, st.get("memBadge") or st.get("memBtnText") or "今日挑战已完成"
    if not st.get("memBtnText"):
        return "NO_BUTTON", None, "#gMemStart missing"
    action = ActionEvidence(
        kind="dom_click",
        target="#gMemStart",
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    if not await _tianji_click(page.locator("#gMemStart").first):
        return "CLICK_FAILED", action, "click #gMemStart failed"

    deck: list[str] = []
    start_deadline = time.monotonic() + 8.0
    while time.monotonic() < start_deadline:
        await asyncio.sleep(0.35)
        st = await _tianji_probe_state(page)
        mem_out = st.get("memOut") or ""
        if _tianji_memory_done(st) or "已领取" in mem_out:
            return "ALREADY", None, st.get("memBadge") or mem_out or "今日已领"
        if any(err in mem_out for err in ("开启失败", "请先登录")):
            return "NO_CONFIRM", action, mem_out
        deck = await _tianji_read_memory_deck(page)
        if len(deck) >= 12 and all(deck):
            break
    if len(deck) < 12:
        return "NO_CONFIRM", action, f"memory deck size={len(deck)} ({st.get('memOut', '')})"

    by_sym: dict[str, list[int]] = {}
    for idx, sym in enumerate(deck):
        by_sym.setdefault(sym, []).append(idx)
    pairs = [idxs for idxs in by_sym.values() if len(idxs) == 2]
    if len(pairs) * 2 != len(deck):
        return "NO_CONFIRM", action, f"unexpected deck layout: {len(deck)} cards"

    # Pace card flips naturally: server enforces a stricter minimum elapsed time
    # than games.js?v=5's 3200ms client timer ("完成过快，请正常翻牌").
    cards = page.locator("#gMemGrid .mcard")
    for idx1, idx2 in pairs:
        if not await _tianji_click(cards.nth(idx1)):
            return "CLICK_FAILED", action, f"click card {idx1} failed"
        await asyncio.sleep(0.4)
        if not await _tianji_click(cards.nth(idx2)):
            return "CLICK_FAILED", action, f"click card {idx2} failed"
        await asyncio.sleep(0.95)

    # games.js sleeps max(0, 3200 - elapsed) before POST /tianji-api/challenge/memory
    confirm_deadline = time.monotonic() + 14.0
    while time.monotonic() < confirm_deadline:
        await asyncio.sleep(0.5)
        st = await _tianji_probe_state(page)
        mem_out = st.get("memOut") or ""
        if _tianji_memory_done(st):
            return "OK", action, st.get("memBadge") or mem_out or "今日挑战已完成"
        if any(err in mem_out for err in ("领取失败", "请先登录", "完成过快")):
            return "NO_CONFIRM", action, mem_out
    return "NO_CONFIRM", action, st.get("memOut") or st.get("memBadge") or "memory challenge no confirm"


async def tianji_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """tianji(天机 AI / api.tianji.cc.cd/games/) 每日双签专用流程.

    1) 主签到: #gCheckin「立即签到（0.10–0.50）」→ POST /tianji-api/checkin。
    2) 二次签到: #gMemStart「开始今日记忆挑战（灵韵记忆翻牌）」→ POST /tianji-api/challenge/start
       → 12 张 6 对符号翻牌配对（6 步 ≤10 步获最高 1.00）→ POST /tianji-api/challenge/memory。
    任一步未完成则返回 FAIL,两步均完成方为 DONE;全已领返 ALREADY,本次任一步新领返 OK。
    """
    kind = adapter.kind or "tianji"
    site_url = adapter.url or _TIANJI_URL
    print(f"  tianji flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await _tianji_wait_settled(page, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    cur_url = await page_url(page)
    body = await page_text(page, 1200)
    block = classify_page_block(body, cur_url)
    if block:
        return result_from_page_block(block[0], block[1], adapter=kind)

    st = await _tianji_probe_state(page)
    if st.get("loggedOut") or looks_logged_out(body):
        sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
        if sso_status == "OK":
            await asyncio.sleep(2.5)
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            except Exception:
                pass
            await _tianji_wait_settled(page, adapter.ready_rounds)
            st = await _tianji_probe_state(page)
            body = await page_text(page, 1200)
        elif is_terminal_sso_failure(sso_status):
            return result_from_sso_failure(sso_status, kind)
        else:
            return fail_result(
                "auth_required",
                detail=sso_fail_msg(sso_status or "logged out"),
                adapter=kind,
                stage="auth",
            )
    if st.get("loggedOut") or looks_logged_out(body):
        return fail_result(
            "auth_required",
            detail="tianji /games/ still logged out after SSO",
            adapter=kind,
            stage="auth",
        )

    p_status, p_action, p_detail = await _tianji_complete_primary(page)
    if p_status not in ("OK", "ALREADY"):
        reason = {"NO_BUTTON": "no_button", "CLICK_FAILED": "click_failed"}.get(p_status, "no_confirm")
        stage = "action" if reason != "no_confirm" else "confirm"
        return fail_result(reason, detail=p_detail, adapter=kind, action=p_action, stage=stage)

    m_status, m_action, m_detail = await _tianji_complete_memory(page)
    if m_status not in ("OK", "ALREADY"):
        reason = {"NO_BUTTON": "no_button", "CLICK_FAILED": "click_failed"}.get(m_status, "no_confirm")
        stage = "action" if reason != "no_confirm" else "confirm"
        return fail_result(reason, detail=m_detail, adapter=kind, action=m_action or p_action, stage=stage)

    final_st = await _tianji_probe_state(page)
    bal = final_st.get("bal") or ""
    actions = [a for a in (p_action, m_action) if a is not None]
    last_action = actions[-1] if actions else None
    gained = []
    if p_status == "OK":
        amt = _tianji_extract_amount(p_detail)
        if amt:
            gained.append(f"+{amt}")
    if m_status == "OK":
        amt = _tianji_extract_amount(m_detail)
        if amt:
            gained.append(f"+{amt}")
    summary = f"主签({p_detail}) | 翻牌({m_detail})"
    if gained:
        summary = f"新增{' '.join(gained)} | {summary}"
    if bal:
        summary = f"{summary} | 余额 {bal}"
    return confirmed_done_result(summary, adapter=kind, action=last_action)


def _fmt_cny_num(val) -> str:
    if isinstance(val, (int, float)):
        s = f"{float(val):.2f}".rstrip("0").rstrip(".")
        return s or "0"
    return ""


def _novalyte_unwrap(data) -> dict:
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, dict):
            return inner
        return data
    return {}


def _novalyte_balance_evidence(balance, reward=None) -> BalanceEvidence | None:
    bal_num = float(balance) if isinstance(balance, (int, float)) else None
    rew_txt = None
    if isinstance(reward, (int, float)) and reward > 0:
        rew_txt = f"+¥{_fmt_cny_num(reward)}"
    if bal_num is None and rew_txt is None:
        return None
    raw = f"余额 ¥{_fmt_cny_num(bal_num)}" if bal_num is not None else ""
    return BalanceEvidence(
        amount=bal_num,
        raw_text=raw,
        currency="CNY",
        reward_text=rew_txt,
        source="api",
        captured_at=datetime.now().isoformat(timespec="seconds"),
    )


async def _novalyte_api(page, method: str, path: str) -> dict:
    """In-page Bearer fetch against api.novalyte.cn using localStorage.auth_token."""
    try:
        res = await page.evaluate(
            """async ({method, path}) => {
              const tok = localStorage.getItem('auth_token') || '';
              if (!tok) return {hasToken: false, status: 0, data: null, text: 'missing auth_token'};
              try {
                const headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + tok};
                if (method !== 'GET') headers['Content-Type'] = 'application/json';
                const r = await fetch(path, {method, headers, body: method === 'POST' ? '{}' : undefined});
                const text = await r.text();
                let data = null;
                try { data = JSON.parse(text); } catch (_) {}
                return {hasToken: true, status: r.status, data, text: text.slice(0, 300)};
              } catch (e) {
                return {hasToken: true, status: 0, data: null, text: String(e).slice(0, 200)};
              }
            }""",
            {"method": method, "path": path},
        )
        return res if isinstance(res, dict) else {"hasToken": False, "status": 0, "data": None, "text": ""}
    except Exception as exc:
        return {"hasToken": False, "status": 0, "data": None, "text": str(exc)[:200]}


async def novalyte_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """novalyte (Huan api / api.novalyte.cn) UI + Bearer API 双通道签到。

    2026-12-19 上游 Vue 前端升级出现 mount 异常 (`Cannot read properties of null
    (reading 'nextSibling')`) 且 `/custom/checkin.js` 404，导致 /dashboard 整页白屏；
    浏览器会话 `localStorage.auth_token` 与后端 `GET /api/checkin/status`、
    `POST /api/checkin` 仍健康可用。优先走 UI（前端恢复后无缝兼容），UI 未渲染时
    通过同源 Bearer API 签到并用 `/api/checkin/status` 二次核账。
    """
    kind = adapter.kind or "browser"
    site_url = adapter.url or "https://api.novalyte.cn/dashboard"
    print(f"  novalyte flow: {adapter.name}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 40, min(adapter.ready_rounds, 4))
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)
    body = await page_text(page, 900)
    cur_url = await page_url(page)
    block = classify_page_block(body, cur_url)
    if block:
        return result_from_page_block(block[0], block[1], adapter=kind)

    ui_action: ActionEvidence | None = None
    if body.strip():
        await dismiss_obstructing_dialogs(page, stage="novalyte_pre_check")
        already_btn, _ = await first_visible(page, adapter.already_selectors, timeout_each=500)
        if already_btn is not None:
            st = await _novalyte_api(page, "GET", "/api/checkin/status")
            bal = _novalyte_unwrap(st.get("data")).get("balance")
            res = confirmed_done_result("今日已签到", adapter=kind)
            res.balance = _novalyte_balance_evidence(bal)
            return res
        sign_btn, sign_sel = await first_visible(page, adapter.sign_selectors, timeout_each=500)
        if sign_btn is not None:
            pre_st = await _novalyte_api(page, "GET", "/api/checkin/status")
            pre_bal = _novalyte_unwrap(pre_st.get("data")).get("balance")
            try:
                await sign_btn.click(timeout=3000)
            except Exception:
                await sign_btn.click(timeout=3000, force=True)
            ui_action = ActionEvidence(
                kind="dom_click",
                target=str(sign_sel or "novalyte-cta")[:160],
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            for _ in range(8):
                await asyncio.sleep(1.0)
                text_now = await page_text(page, 900)
                if "今日已签到" in text_now or confirm_signal(text_now):
                    st_after = await _novalyte_api(page, "GET", "/api/checkin/status")
                    after_data = _novalyte_unwrap(st_after.get("data"))
                    bal_after = after_data.get("balance")
                    rew = after_data.get("reward")
                    if not rew and isinstance(bal_after, (int, float)) and isinstance(pre_bal, (int, float)) and bal_after > pre_bal:
                        rew = round(bal_after - pre_bal, 4)
                    return ok_result(
                        "OK",
                        adapter=kind,
                        detail=f"签到成功 +¥{_fmt_cny_num(rew)}" if isinstance(rew, (int, float)) and rew > 0 else "今日已签到",
                        action=ui_action,
                        confirmation=dom_confirmation("今日已签到", done_state=True),
                        pre_state="PENDING",
                        post_state="DONE",
                        transition="PENDING_TO_DONE",
                        attribution="runner",
                        balance=_novalyte_balance_evidence(bal_after, reward=rew),
                    )

    async def _reload_and_probe() -> tuple[str, str, CheckinResult | None]:
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 40, min(adapter.ready_rounds, 4))
        await asyncio.sleep(2.5)
        if await wait_out_cloudflare(page, CF_WAIT_S):
            return "", "", fail_result("cloudflare", adapter=kind)
        b = await page_text(page, 900)
        u = await page_url(page)
        blk = classify_page_block(b, u)
        if blk:
            return b, u, result_from_page_block(blk[0], blk[1], adapter=kind)
        return b, u, None

    # SPA 空白/未渲染 .s2c-check 浮窗 → 走同源 localStorage.auth_token Bearer API
    st = await _novalyte_api(page, "GET", "/api/checkin/status")
    if st.get("hasToken") and st.get("status") == 401:
        # 2026-12-28 实证: localStorage.auth_token 过期但 refresh_token 仍在,
        # 首次进 /dashboard 会返回 401,重载一次待 SPA 静默续期即可恢复 200。
        print("  novalyte: auth_token returned 401, reloading once for silent refresh...", flush=True)
        body, cur_url, reload_res = await _reload_and_probe()
        if reload_res is not None:
            return reload_res
        st = await _novalyte_api(page, "GET", "/api/checkin/status")
    if not st.get("hasToken") or st.get("status") in (401, 403):
        if body.strip() and (looks_logged_out(body) or "login" in cur_url.lower()):
            sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
            if sso_status == "OK":
                body, cur_url, reload_res = await _reload_and_probe()
                if reload_res is not None:
                    return reload_res
                st = await _novalyte_api(page, "GET", "/api/checkin/status")
            elif is_terminal_sso_failure(sso_status):
                return result_from_sso_failure(sso_status, kind)
        if not st.get("hasToken") or st.get("status") in (401, 403):
            return fail_result(
                "auth_required",
                detail=f"novalyte auth_token invalid/missing (HTTP {st.get('status')})",
                adapter=kind,
                stage="auth",
            )

    if st.get("status") != 200 or not isinstance(st.get("data"), dict):
        return fail_result(
            "upstream_unavailable",
            detail=f"novalyte /api/checkin/status HTTP {st.get('status')}: {st.get('text', '')[:120]}",
            adapter=kind,
        )

    pre = _novalyte_unwrap(st.get("data"))
    pre_bal = pre.get("balance")
    if pre.get("checked_in_today"):
        bal_str = f" (api 余额 ¥{_fmt_cny_num(pre_bal)})" if pre_bal is not None else " (api)"
        res = confirmed_done_result(f"今日已签到{bal_str}", adapter=kind)
        res.balance = _novalyte_balance_evidence(pre_bal)
        return res

    if ui_action is not None:
        return fail_result("no_confirm", detail="UI clicked without check-in confirmation", adapter=kind, action=ui_action, stage="confirm")

    post = await _novalyte_api(page, "POST", "/api/checkin")
    post_status = int(post.get("status") or 0)
    action = ActionEvidence(
        kind="api_post",
        target="/api/checkin",
        request_seen=True,
        response_status=post_status or None,
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    if post_status in (401, 403):
        return fail_result("auth_required", detail=f"POST /api/checkin HTTP {post_status}", adapter=kind, action=action, stage="auth")
    if post_status not in (200, 201, 409):
        return fail_result(
            "no_confirm",
            detail=f"POST /api/checkin HTTP {post_status}: {post.get('text', '')[:120]}",
            adapter=kind,
            action=action,
            stage="confirm",
        )

    verify = await _novalyte_api(page, "GET", "/api/checkin/status")
    vdata = _novalyte_unwrap(verify.get("data"))
    if verify.get("status") != 200 or not vdata.get("checked_in_today"):
        return fail_result(
            "no_confirm",
            detail=f"POST /api/checkin HTTP {post_status} 但 /api/checkin/status 未落账",
            adapter=kind,
            action=action,
            stage="confirm",
        )

    post_data = _novalyte_unwrap(post.get("data"))
    v_bal = vdata.get("balance") if vdata.get("balance") is not None else post_data.get("balance")
    if v_bal is None:
        v_bal = pre_bal
    if post_status == 409:
        bal_str = f" (409 幂等 余额 ¥{_fmt_cny_num(v_bal)})" if v_bal is not None else " (409 幂等)"
        res = confirmed_done_result(f"今日已签到{bal_str}", adapter=kind)
        res.action = action
        res.balance = _novalyte_balance_evidence(v_bal)
        return res

    rew = post_data.get("reward") if isinstance(post_data.get("reward"), (int, float)) else vdata.get("reward")
    if (not rew or rew <= 0) and isinstance(v_bal, (int, float)) and isinstance(pre_bal, (int, float)) and v_bal > pre_bal:
        rew = round(v_bal - pre_bal, 4)
    rew_txt = f"+¥{_fmt_cny_num(rew)}" if isinstance(rew, (int, float)) and rew > 0 else ""
    bal_part = f" (余额 ¥{_fmt_cny_num(v_bal)})" if v_bal is not None else ""
    detail = f"签到成功 {rew_txt}{bal_part}".strip() if rew_txt else f"签到成功{bal_part}"
    return ok_result(
        "OK",
        adapter=kind,
        detail=detail,
        action=action,
        confirmation=dom_confirmation(f"今日已签到 {rew_txt}".strip(), done_state=True),
        pre_state="PENDING",
        post_state="DONE",
        transition="PENDING_TO_DONE",
        attribution="runner",
        balance=_novalyte_balance_evidence(v_bal, reward=rew),
    )


from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
