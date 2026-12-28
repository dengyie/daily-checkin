"""Auto-extracted Phase 1 module: checkin_runner.adapters.direct_api."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import json
import random
import re
import time
from datetime import datetime
from datetime import timezone
from datetime import timedelta
from pathlib import Path
from checkin_core.models import ActionEvidence
from checkin_core.models import BalanceEvidence

from checkin_runner.config import (
    CF_WAIT_S,
    CheckinResult,
    GOTO_TIMEOUT_MS,
    PMCAT_CAPTCHA_MAX_TRIES,
    PMCAT_HOST,
    PMCAT_LOGIN_URL,
    PMCAT_SSO_GOTO_TIMEOUT_MS,
    SSO_TIMEOUT_S,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    pending_result,
)
from checkin_runner.predicates import (
    is_fengwind_site,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.confirm import (
    dom_confirmation,
    is_auth_page_url,
    is_cloudflare,
    looks_logged_out,
    page_text,
    page_url,
    wait_text_ready,
)
from checkin_runner.balance import (
    confirmed_done_result,
)
from checkin_runner import cf_solver
from checkin_runner.dom_helpers import (
    dismiss_obstructing_dialogs,
    wait_turnstile_token,
)
from checkin_runner.sso import (
    _approve_linuxdo_authorize,
    _ensure_account_logged_in,
    bypass_chrome_interstitial_if_needed,
    check_terms,
    is_linuxdo_authorize_url,
    try_linuxdo_sso,
    wait_out_cloudflare,
)

def _glados_points_has_today_checkin(points_data: dict | None, today_str: str | None = None) -> bool:
    """检查 /api/user/points 返回的 history 中是否已有今日 system:checkin 记录."""
    if not isinstance(points_data, dict) or points_data.get("code") != 0:
        return False
    beijing_tz = timezone(timedelta(hours=8))
    day = today_str or datetime.now(beijing_tz).strftime("%Y-%m-%d")
    history = points_data.get("history")
    if not isinstance(history, list):
        return False
    for item in history:
        if not isinstance(item, dict):
            continue
        biz = str(item.get("business") or "").lower()
        if "checkin" not in biz:
            continue
        detail = str(item.get("detail") or "").strip()
        if detail == day:
            return True
        ts = item.get("time")
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                dt_str = datetime.fromtimestamp(ts / 1000.0, tz=beijing_tz).strftime("%Y-%m-%d")
                if dt_str == day:
                    return True
            except Exception:
                pass
    return False


async def _glados_fetch_points(page) -> dict | None:
    """在 glados 页面内拉取 /api/user/points JSON."""
    try:
        data = await page.evaluate(
            """async () => {
                try {
                    const r = await fetch('/api/user/points', { credentials: 'include' });
                    if (!r.ok) return { _http_status: r.status };
                    return await r.json();
                } catch (e) {
                    return { _err: String(e) };
                }
            }"""
        )
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def glados_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """GLaDOS (https://glados.rocks/console/checkin) 专属签到流程.

    2026-09-30 接入:
    1. 复用 9222 共享 profile 的 gld:sess 会话 Cookie，严守 P0 禁止全清 Cookie。
    2. 页面内含慢速第三方统计脚本 (deepshark.net)，必须使用 wait_until="commit" 导航并轮询等待主组件渲染。
    3. Daily Punch 卡片下方的 30 天日历图例常驻 "Checked in" 与 "Missed" 静态说明，
       不可用泛文本 "Checked in" 直接判已签；本函数结合：
       - 签到按钮 is-done 完成态及按钮内反馈文案 (Checkin! Got / Please Try Tomorrow)
       - 按钮点击触发 POST /api/user/checkin ({token: window.location.hostname})
       - /api/user/points 历史记录中的今日 checkin 明细 (business="system:checkin", detail=YYYY-MM-DD)
       需要注意的是，GLaDOS 前端刷新页面后 state.checkin 重置为 false，按钮恢复显示「签到」，
       若 /api/user/points 已含今日签到记录，仍点击一次按钮让前端变为 is-done ("Please Try Tomorrow")，
       并按 pre_done 状态准确返回 ALREADY（首次当日签成则返回 OK）。

    2026-11-06 前端改版适配（9222 实机 DOM 取证）:
    - 签到按钮由 button.checkin-cute-btn 改为 button.ckb（内嵌 SVG 勾图标 + 文案
      "Checkin"），完成态 class 为 "ckb is-done"，文案 "Checkin! Got N Points"；
      旧版 button.checkin-cute-btn 选择器保留双兼容。
    - 点击后按钮 DOM 可能被 React 重挂载（文本短暂找不到 Checkin 按钮），状态判定
      以 is-done 按钮与 /api/user/points 今日记录为准，不要求按钮文本恒定存在。
    """
    kind = adapter.kind or "glados"
    site_url = adapter.url or "https://glados.rocks/console/checkin"
    # 新版 button.ckb 优先，旧版 checkin-cute-btn 兜底（:not(.is-done) 只匹配待签态）
    pending_btn_sel = "button.ckb:not(.is-done), button.checkin-cute-btn:not(.is-done)"
    done_btn_sel = "button.ckb.is-done, button.checkin-cute-btn.is-done"
    print(f"  glados flow: {adapter.name} -> {site_url}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as e:
        print(f"  glados goto warning (continuing): {e}", flush=True)

    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    cur_url = (await page_url(page) or "").lower()
    body_init = await page_text(page, 1200)
    if "/login" in cur_url or "login to glados" in body_init.lower():
        return fail_result("auth_required", detail="redirected to /login (session expired)", adapter=kind, stage="auth")

    # 等待签到按钮挂载 (SPA 异步加载组件)
    btn_loc = page.locator(pending_btn_sel).first
    for _ in range(16):
        try:
            if await btn_loc.count() > 0 and await btn_loc.is_visible(timeout=500):
                break
        except Exception:
            pass
        cur_url = (await page_url(page) or "").lower()
        if "/login" in cur_url:
            return fail_result("auth_required", detail="redirected to /login", adapter=kind, stage="auth")
        await asyncio.sleep(0.6)

    # 先通过 /api/user/points 判断今日是否已有签到落账记录
    pts_before = await _glados_fetch_points(page)
    if isinstance(pts_before, dict) and pts_before.get("_http_status") in (401, 403):
        return fail_result("auth_required", detail=f"/api/user/points HTTP {pts_before.get('_http_status')}", adapter=kind, stage="auth")
    if isinstance(pts_before, dict) and pts_before.get("code") in (-1, -2):
        msg = str(pts_before.get("message") or "unauthenticated")
        if "login" in msg.lower() or "auth" in msg.lower() or "session" in msg.lower():
            return fail_result("auth_required", detail=f"/api/user/points: {msg}", adapter=kind, stage="auth")

    pre_checked_today = _glados_points_has_today_checkin(pts_before)

    # 检查按钮是否已处于 is-done 状态
    done_btn = page.locator(done_btn_sel).first
    try:
        if await done_btn.count() > 0 and await done_btn.is_visible(timeout=500):
            done_txt = (await done_btn.inner_text(timeout=500) or "").strip()
            return confirmed_done_result(done_txt or "checkin button is-done", adapter=kind)
    except Exception:
        pass

    if await btn_loc.count() == 0 or not await btn_loc.is_visible(timeout=1500):
        if pre_checked_today:
            return confirmed_done_result("api/user/points history confirmed today", adapter=kind)
        return fail_result("no_button", detail=f"{pending_btn_sel} not visible", adapter=kind, stage="action")

    # 2026-12-16 实证: GLaDOS 新增 Cloudflare Turnstile 验证门禁,按钮初始为
    # button.ckb.is-locked (disabled=true, 文案 "Verification required")。
    # 绝不强点 disabled 按钮; 先走 wait_turnstile_token(6s 被动自愈 → 白鸽求解),
    # 再轮询解锁或已签翻态; 若 widget 晚于按钮才挂载, 最多等 5s 挂载后仍调求解。
    async def _glados_done_if_visible():
        try:
            if await done_btn.count() > 0 and await done_btn.is_visible(timeout=300):
                done_txt = (await done_btn.inner_text(timeout=300) or "").strip()
                return confirmed_done_result(done_txt or "checkin button is-done", adapter=kind)
        except Exception:
            pass
        return None

    async def _glados_btn_unlocked() -> bool:
        try:
            cur_cls = str(await btn_loc.get_attribute("class", timeout=1000) or "")
            cur_dis = bool(await btn_loc.is_disabled(timeout=1000))
            return not cur_dis and "is-locked" not in cur_cls
        except Exception:
            return False

    try:
        btn_cls = str(await btn_loc.get_attribute("class", timeout=1000) or "")
    except Exception:
        btn_cls = ""
    try:
        is_dis = bool(await btn_loc.is_disabled(timeout=1000))
    except Exception:
        is_dis = False
    has_ts = False
    try:
        has_ts = await page.locator('[name="cf-turnstile-response"]').count() > 0
    except Exception:
        has_ts = False
    if "is-locked" in btn_cls or is_dis or has_ts:
        ts_ok = False
        unlocked = False
        if not has_ts:
            for _ in range(10):
                done_res = await _glados_done_if_visible()
                if done_res is not None:
                    return done_res
                if await _glados_btn_unlocked():
                    unlocked = True
                    break
                try:
                    has_ts = await page.locator('[name="cf-turnstile-response"]').count() > 0
                except Exception:
                    has_ts = False
                if has_ts:
                    break
                await asyncio.sleep(0.5)
        if not unlocked and has_ts:
            ts_ok = await wait_turnstile_token(page)
            for _ in range(20):
                done_res = await _glados_done_if_visible()
                if done_res is not None:
                    return done_res
                if await _glados_btn_unlocked():
                    unlocked = True
                    break
                await asyncio.sleep(0.5)
        if not unlocked:
            return fail_result(
                "interactive",
                detail=f"glados verification locked (ts_ok={ts_ok}){cf_solver.detail_suffix(page)}",
                adapter=kind,
                stage="protection",
            )

    # 点击签到按钮触发签到 (或触发前端切换为 is-done / Please Try Tomorrow)
    action = ActionEvidence(
        kind="dom_click",
        target=pending_btn_sel,
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    print(f"  glados: clicking {pending_btn_sel}...", flush=True)
    try:
        await btn_loc.click(timeout=3000)
    except Exception as click_err:
        print(f"  glados click fallback force: {click_err}", flush=True)
        await btn_loc.click(timeout=3000, force=True)

    # 轮询等待前端状态更新。新版前端点击后可能重挂载按钮 DOM（text 短暂消失），
    # 所以除按钮态外，每轮都复查 /api/user/points 今日落账作为硬确认。
    ok_text_seen = False
    for _ in range(15):
        await asyncio.sleep(0.7)
        text_poll = await page_text(page, 1200)
        if "device-mismatch" in text_poll.lower() or "login device" in text_poll.lower():
            return fail_result("auth_required", detail="GLaDOS checkin device-mismatch; relogin required", adapter=kind, action=action, stage="auth")

        # 硬确认: 今日 checkin 已落账（OK 或 ALREADY 均从此放行）
        pts_poll = await _glados_fetch_points(page)
        posted_today = _glados_points_has_today_checkin(pts_poll)

        try:
            if await done_btn.count() > 0 and await done_btn.is_visible(timeout=400):
                btn_msg = (await done_btn.inner_text(timeout=400) or "").strip()
                print(f"  glados button is-done: {btn_msg!r}", flush=True)
                msg_low = btn_msg.lower()
                if (
                    "try tomorrow" in msg_low
                    or "return tomorrow" in msg_low
                    or "repeat" in msg_low
                    or pre_checked_today
                ):
                    return ok_result(
                        "ALREADY",
                        adapter=kind,
                        detail=btn_msg or "Return tomorrow for more points",
                        action=action,
                        confirmation=dom_confirmation(btn_msg or "Return tomorrow", done_state=True),
                        pre_state="DONE",
                        post_state="DONE",
                        transition="NONE",
                        attribution="precheck",
                    )
                if "checkin! got" in msg_low or "got" in msg_low or "points" in msg_low or posted_today:
                    status_val = "ALREADY" if pre_checked_today else "OK"
                    return ok_result(
                        status_val,
                        adapter=kind,
                        detail=btn_msg or "glados checked in today",
                        action=action,
                        confirmation=dom_confirmation(btn_msg or "glados checked in today", done_state=True),
                        pre_state="DONE" if pre_checked_today else "PENDING",
                        post_state="DONE",
                        transition="NONE" if pre_checked_today else "PENDING_TO_DONE",
                        attribution="precheck" if pre_checked_today else "runner",
                    )
                # 其它 is-done 消息，复查 /api/user/points 今日记录
                if posted_today:
                    return ok_result(
                        "ALREADY" if pre_checked_today else "OK",
                        adapter=kind,
                        detail=btn_msg or "glados checked in today",
                        action=action,
                        confirmation=dom_confirmation(btn_msg or "glados checked in today", done_state=True),
                        pre_state="DONE" if pre_checked_today else "PENDING",
                        post_state="DONE",
                        transition="NONE" if pre_checked_today else "PENDING_TO_DONE",
                        attribution="precheck" if pre_checked_today else "runner",
                    )
        except Exception:
            pass

        # 按钮尚未变 is-done：若 API 已落账（新版前端重挂载窗口期），直接确认
        if posted_today:
            ok_text_seen = True
            break

    # 兜底核对 /api/user/points 今日是否已落账
    pts_final = await _glados_fetch_points(page)
    if _glados_points_has_today_checkin(pts_final):
        status_val = "ALREADY" if pre_checked_today else "OK"
        detail_msg = "api/user/points confirmed today checkin"
        return ok_result(
            status_val,
            adapter=kind,
            detail=detail_msg,
            action=action,
            confirmation=dom_confirmation(detail_msg, done_state=True),
            pre_state="DONE" if pre_checked_today else "PENDING",
            post_state="DONE",
            transition="NONE" if pre_checked_today else "PENDING_TO_DONE",
            attribution="precheck" if pre_checked_today else "runner",
        )

    if ok_text_seen:
        # 极端窗口: API 曾落账但最终复查又查不到（网络瞬断），按无确认处理重试由外层负责
        print("  glados: ok_text_seen but final points recheck failed", flush=True)

    text_final = await page_text(page, 600)
    return fail_result("no_confirm", detail=text_final[:100], adapter=kind, action=action, stage="confirm")


async def _pmcat_api(page, path: str, method: str = "GET", payload=None) -> dict:
    """在页面内(同源 + 会话 Cookie)调用 PM-Plan API;非 GET 带 CSRF 头。"""
    try:
        data = await page.evaluate(
            """async ([path, method, payload]) => {
                const headers = { Accept: 'application/json' };
                if (payload !== null && payload !== undefined) headers['Content-Type'] = 'application/json';
                if (method !== 'GET' && method !== 'HEAD') headers['X-PMPlan-CSRF'] = '1';
                try {
                    const r = await fetch(path, {
                        method,
                        headers,
                        credentials: 'same-origin',
                        body: (payload === null || payload === undefined) ? undefined : JSON.stringify(payload),
                    });
                    const text = await r.text();
                    let body = null;
                    try { body = text ? JSON.parse(text) : null; } catch (e) { body = { _raw: text.slice(0, 200) }; }
                    return { _http_status: r.status, body };
                } catch (e) {
                    return { _err: String(e) };
                }
            }""",
            [path, method, payload],
        )
        return data if isinstance(data, dict) else {"_err": "bad evaluate result"}
    except Exception as e:
        return {"_err": str(e)}


def _pmcat_payload(resp: dict) -> dict:
    body = (resp or {}).get("body")
    if isinstance(body, dict):
        data = body.get("data")
        return data if isinstance(data, dict) else body
    return {}


def _pmcat_month(day: str) -> int:
    try:
        return int(str(day or "").split("-")[1])
    except (IndexError, ValueError):
        return 0


def _pmcat_streak_text(checkin: dict) -> str:
    """streak 缺失/非整数时不渲染成「连续 None 天」。"""
    streak = checkin.get("streak")
    return f"连续 {streak} 天" if isinstance(streak, int) else ""


def _pmcat_already_result(kind: str, me: dict) -> CheckinResult:
    """今日已签(或落账复查确认已签)的 ALREADY 结果.

    只由 /api/me 判定;必须自带 confirming evidence,否则无 action 的
    ALREADY 会被 apply_attribution 判成 unattributed_success。
    """
    checkin = me.get("checkin") if isinstance(me.get("checkin"), dict) else {}
    user = me.get("user") if isinstance(me.get("user"), dict) else {}
    who = user.get("username") or user.get("display_name") or ""
    streak_txt = _pmcat_streak_text(checkin)
    detail = "今日已签到"
    if streak_txt:
        detail += f"({streak_txt})"
    if who:
        detail += f" {who}"
    return ok_result(
        "ALREADY",
        adapter=kind,
        detail=detail,
        confirmation=dom_confirmation(
            "/api/me checked_in_today=true" + (f" ({streak_txt})" if streak_txt else ""),
            done_state=True,
        ),
        pre_state="DONE",
        post_state="DONE",
        transition="NONE",
        attribution="precheck",
        business_status="already",
        business_reason="checked_in_today",
    )


def _pmcat_tries_detail(tries) -> str:
    """把一轮 tries 压成一行诊断(结构化字段,不猜文案)."""
    parts = []
    for t in tries or []:
        if not isinstance(t, dict):
            continue
        s = str(t.get("stage") or "step")
        if t.get("status") is not None:
            s += f" HTTP {t.get('status')}"
        if t.get("x") is not None:
            s += f" x={t.get('x')}"
        if t.get("reason"):
            s += f" reason={t.get('reason')}"
        parts.append(s)
    return "; ".join(parts)[:180]


def _pmcat_auth_lost(tries) -> bool:
    """会话在签到途中失效(401/403):按状态码判定,不靠文案里有没有 auth."""
    return any(
        isinstance(t, dict) and t.get("status") in (401, 403) for t in tries or []
    )


def _pmcat_cf_edge_error(status_code, text: str) -> bool:
    """Cloudflare 边缘错误页(实测 530/Error 1033 隧道不可达)→ 归因 cloudflare.

    这是站点源站/隧道故障,不是登录或签到问题;与可等待的 CF 挑战页不同,
    等也没用,直接记 cloudflare 让日志一望即知,而不是含糊的 api_unavailable。
    """
    if status_code in (520, 521, 522, 523, 524, 525, 526, 527, 530):
        return True
    t = (text or "").lower()
    return ("error code:" in t and "1033" in t) or (
        "ray id:" in t and "cloudflare" in t
    )


async def _pmcat_open(page, site_url: str, adapter: SiteAdapter) -> bool:
    """打开站点并等到可交互;False = 被 Cloudflare 挡住.

    首屏与 OAuth 回调后共用:自愈回来也可能是 CF 挑战页,不统一判定会把
    cloudflare 错报成 api_unavailable,失败归因就漂了。
    """
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as e:
        print(f"  pmcat goto warning (continuing): {e}", flush=True)
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    return not await wait_out_cloudflare(page, CF_WAIT_S)


async def _pmcat_ensure_sso(page) -> str:
    """会话失效后走站点自己的 LINUX DO OAuth 入口重授权.

    plan.pmcat.top 只有 OAuth、没有账密入口,所以不能像 nailao 那样填表登录。
    共享 9222 profile 里 connect.linux.do 的登录态通常仍在(30 天),此时
    整条链路只是「点一次允许」;真掉到 linux.do 的登录页则返回 AUTH_REQUIRED
    让操作者人工登一次。

    P0:只导航 + 点授权页按钮,绝不 clear_cookies / 绝不碰其它域 Cookie。
    返回 "OK" / "ALREADY" / "AUTH_REQUIRED" / "CLOUDFLARE" / "TIMEOUT"。
    """
    # 入口导航与轮询共用同一份预算:站点 wall clock 60s 时 SSO 段封顶 30s,
    # 且 goto 单独压到 8s —— 只有轮询封顶的话,login 页挂起就能单吃 30s。
    deadline = time.monotonic() + max(12.0, min(float(SSO_TIMEOUT_S), 30.0))
    try:
        await page.goto(
            PMCAT_LOGIN_URL,
            wait_until="commit",
            timeout=PMCAT_SSO_GOTO_TIMEOUT_MS,
        )
    except Exception as e:
        print(f"  pmcat sso goto warning (continuing): {e}", flush=True)

    approved = False
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        try:
            url = await page_url(page)
        except Exception:
            continue
        if is_linuxdo_authorize_url(url):
            # 只点一次:授权成功后回调在途时 URL 仍可能是 authorize 页,
            # 重复点会重复发 grant(无害但浪费 4s/次)。
            if not approved:
                used = await _approve_linuxdo_authorize(page)
                if used:
                    approved = True
                    print(f"  pmcat linuxdo 授权: {used}", flush=True)
                elif looks_logged_out(await page_text(page, 600)):
                    # 授权页要你先登录 linux.do → 人工介入,别空转到超时。
                    return "AUTH_REQUIRED"
            continue
        # linux.do 自己的登录页:profile 里 linux.do 会话也过期了,只能人工。
        if "linux.do" in url and not is_linuxdo_authorize_url(url):
            text = await page_text(page, 500)
            if looks_logged_out(text) or "login" in url.lower() or "sign" in url.lower():
                return "AUTH_REQUIRED"
        if PMCAT_HOST in url:
            me_resp = await _pmcat_api(page, "/api/me")
            if me_resp.get("_http_status") == 200:
                return "OK" if approved else "ALREADY"
            if is_cloudflare(url, await page_text(page, 400)):
                return "CLOUDFLARE"
    return "TIMEOUT"


async def pmcat_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """PM-Plan(plan.pmcat.top) 滑块验证码签到流程."""
    kind = adapter.kind or "pmcat"
    site_url = adapter.url or "https://plan.pmcat.top/#/"
    print(f"  pmcat flow: {adapter.name} -> {site_url}", flush=True)

    if not await _pmcat_open(page, site_url, adapter):
        return fail_result("cloudflare", adapter=kind)

    # 登录态 + 今日状态(/api/me 是唯一可靠来源:签到卡片文案依赖它)
    me_resp = await _pmcat_api(page, "/api/me")
    status_code = me_resp.get("_http_status")
    api_err = str(me_resp.get("_err") or "")
    sso = ""

    if status_code in (401, 403):
        # 会话过期(2026-11-01 实测 401):先尝试站内 OAuth 自愈,再决定是否要人工。
        # pmplan_session 30 天到期后,若 connect.linux.do 的会话仍在,这里只是一次
        # 「点允许」的往返;linux.do 也掉登录才落到 auth_required。
        print(f"  pmcat: /api/me HTTP {status_code}, trying LINUX DO re-auth", flush=True)
        try:
            sso = await _pmcat_ensure_sso(page)
        except Exception as e:
            # 自愈失败不能把整站打成异常:退回可诊断的 auth_required。
            sso = f"ERROR:{type(e).__name__}"
        print(f"  pmcat: re-auth -> {sso}", flush=True)
        if sso in ("OK", "ALREADY"):
            if not await _pmcat_open(page, site_url, adapter):
                return fail_result("cloudflare", adapter=kind)
            me_resp = await _pmcat_api(page, "/api/me")
            status_code = me_resp.get("_http_status")
            api_err = str(me_resp.get("_err") or "")
        if status_code in (401, 403):
            return fail_result(
                "auth_required",
                detail=f"/api/me HTTP {status_code}(LINUX DO 会话失效,重授权 {sso})",
                adapter=kind,
                stage="auth",
            )

    if status_code is None:
        # fetch 自己抛错时没有状态码,真因在 _err 里 —— 别再报成 "HTTP None"
        page_txt = (await page_text(page, 300) or "").replace("\n", " ")
        if is_cloudflare(await page_url(page), page_txt) or _pmcat_cf_edge_error(
            None, page_txt
        ):
            return fail_result("cloudflare", adapter=kind)
        return fail_result(
            "api_unavailable",
            detail=f"/api/me 请求失败:{(api_err or page_txt or 'unknown')[:100]}",
            adapter=kind,
            stage="precheck",
        )
    if status_code != 200:
        text = (await page_text(page, 300) or "").replace("\n", " ")
        # 530/52x 是 CF 边缘错误页(源站/隧道故障),不是站点业务失败
        if _pmcat_cf_edge_error(status_code, text):
            return fail_result(
                "cloudflare",
                detail=f"/api/me HTTP {status_code} {text[:70]}".strip(),
                adapter=kind,
                stage="precheck",
            )
        return fail_result(
            "api_unavailable",
            detail=f"/api/me HTTP {status_code}{api_err} {text[:70]}".strip(),
            adapter=kind,
            stage="precheck",
        )

    me = _pmcat_payload(me_resp)
    checkin = me.get("checkin") if isinstance(me.get("checkin"), dict) else {}
    if checkin.get("checked_in_today"):
        return _pmcat_already_result(kind, me)
    if checkin.get("can_checkin") is False:
        return pending_result(
            "not_ready",
            detail=f"checkin.can_checkin=false(today={checkin.get('today')})",
            adapter=kind,
            stage="precheck",
        )

    last_err = ""
    all_tries = []
    need_reauth = False
    for attempt in range(1, PMCAT_CAPTCHA_MAX_TRIES + 1):
        # 上一轮 challenge/verify 撞到 401:先补授权再继续这一轮,而不是把
        # 「会话中途失效」直接记成 captcha_failed。
        if need_reauth:
            need_reauth = False
            print("  pmcat: auth lost mid-flow, retrying LINUX DO re-auth", flush=True)
            try:
                sso = await _pmcat_ensure_sso(page)
            except Exception as e:
                sso = f"ERROR:{type(e).__name__}"
            print(f"  pmcat: re-auth -> {sso}", flush=True)
            if sso not in ("OK", "ALREADY"):
                if sso == "CLOUDFLARE":
                    return fail_result("cloudflare", adapter=kind)
                break
            if not await _pmcat_open(page, site_url, adapter):
                # 自愈回来被 CF 挡住:归因 cloudflare,别落到 auth_required
                return fail_result("cloudflare", adapter=kind)
            # 会话已刷新:清掉旧轮的 401/403,否则「已自愈的历史」会让后续
            # 纯滑块失败也被兜底判成 auth_required(把运维引去无谓重登)。
            all_tries.clear()
        solved = await page.evaluate(
            """async () => {
                const apicall = async (path, opt) => {
                    const headers = { Accept: 'application/json' };
                    if (opt && opt.body) headers['Content-Type'] = 'application/json';
                    if (opt && opt.method && opt.method !== 'GET') headers['X-PMPlan-CSRF'] = '1';
                    const r = await fetch(path, {
                        method: (opt && opt.method) || 'GET',
                        headers,
                        credentials: 'same-origin',
                        body: opt && opt.body ? JSON.stringify(opt.body) : undefined,
                    });
                    let body = null;
                    try { body = await r.json(); } catch (e) { body = null; }
                    return { status: r.status, body };
                };
                const loadImg = (src) => new Promise((res, rej) => {
                    const im = new Image(); im.onload = () => res(im); im.onerror = rej; im.src = src;
                });
                const pixels = (im) => {
                    const c = document.createElement('canvas');
                    c.width = im.naturalWidth; c.height = im.naturalHeight;
                    const ctx = c.getContext('2d', { willReadFrequently: true });
                    ctx.drawImage(im, 0, 0);
                    return { w: c.width, h: c.height, d: ctx.getImageData(0, 0, c.width, c.height).data };
                };
                // 缺口 = 带内最暗的 slider_w 宽窗口(缺口是暗块,不透明拼图块不含坐标)
                const solveX = (bg, SW, SH, TY) => {
                    let best = { x: 0, s: 1e9 };
                    for (let x = 0; x + SW <= bg.w; x++) {
                        let sum = 0, n = 0;
                        for (let y = TY; y < Math.min(TY + SH, bg.h); y += 2) {
                            for (let p = 0; p < SW; p += 2) {
                                const i = (y * bg.w + (x + p)) * 4;
                                sum += bg.d[i] * 0.299 + bg.d[i + 1] * 0.587 + bg.d[i + 2] * 0.114;
                                n++;
                            }
                        }
                        const s = n ? sum / n : 1e9;
                        if (s < best.s) best = { x: x, s: s };
                    }
                    return best.x;
                };
                // 单轮 evaluate 只做一次 challenge→verify→checkin;重试在 Python 侧
                // (PMCAT_CAPTCHA_MAX_TRIES),别在这里再套循环,否则重试会变 N×N。
                // 拟人轨迹:带缓动 + 抖动 + 总时长 480-780ms(服务端会拒绝直线/过快)
                const mkTrack = (target) => {
                    const steps = 24 + Math.floor(Math.random() * 8);
                    const tr = [];
                    for (let i = 0; i <= steps; i++) {
                        const t = i / steps;
                        const ease = t < 0.45 ? 2.2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
                        const clamped = Math.max(0, Math.min(1, ease));
                        tr.push({
                            x: Math.round(target * clamped * 10) / 10,
                            y: Math.round((Math.random() * 2 - 1) * 1.8 * 10) / 10,
                            t: Math.round(t * (480 + Math.random() * 300)),
                        });
                    }
                    tr[tr.length - 1].x = target;
                    return tr;
                };
                const tries = [];
                const chR = await apicall('/api/captcha/challenge');
                const ch = chR.body && (chR.body.data || chR.body);
                if (!ch || !ch.id || !ch.image) {
                    tries.push({ stage: 'challenge', status: chR.status });
                    return { ok: false, tries: tries };
                }
                const SW = ch.slider_w || 50, SH = ch.slider_h || 80, TY = ch.target_y || 0;
                const bg = pixels(await loadImg(ch.image));
                const x = solveX(bg, SW, SH, TY);
                const vr = await apicall('/api/captcha/verify', {
                    method: 'POST',
                    body: { id: ch.id, x: x, track: mkTrack(x) },
                });
                const vbody = vr.body || {};
                const token = vbody.token || (vbody.data && vbody.data.token);
                tries.push({ stage: 'verify', status: vr.status, x: x, reason: vbody.reason || null, ok: !!token });
                if (!token) return { ok: false, tries: tries };
                const ck = await apicall('/api/checkin', { method: 'POST', body: { captcha_token: token } });
                const cbody = ck.body || {};
                const cdata = cbody.data || cbody;
                const msg = (cbody.message || cdata.message || (cbody.error && cbody.error.message) || '').toString();
                tries.push({ stage: 'checkin', status: ck.status, message: msg });
                return { ok: ck.status === 200, tries: tries };
            }""",
        )
        tries = (solved or {}).get("tries") or []
        all_tries.extend(tries)
        if solved and solved.get("ok"):
            ck = {}
            for item in tries:
                if isinstance(item, dict) and item.get("stage") == "checkin":
                    ck = item
            msg = str(ck.get("message") or "签到成功")
            # 落账复查:以 /api/me 的 checked_in_today 为准,不信单次响应文案
            verify = _pmcat_payload(await _pmcat_api(page, "/api/me"))
            v_checkin = verify.get("checkin") if isinstance(verify.get("checkin"), dict) else {}
            if not v_checkin.get("checked_in_today"):
                last_err = f"checkin HTTP 200 但 /api/me 未落账: {msg}"
                print(f"  pmcat: {last_err}", flush=True)
                continue
            streak_txt = _pmcat_streak_text(v_checkin)
            month = _pmcat_month(v_checkin.get("today"))
            month_txt = (
                f"{month} 月签到 {len(v_checkin.get('recent') or [])} 天" if month else ""
            )
            tail = ",".join(b for b in (streak_txt, month_txt) if b)
            return ok_result(
                "OK",
                adapter=kind,
                detail=f"{msg}({tail})" if tail else msg,
                action=ActionEvidence(
                    kind="api_post",
                    target="/api/checkin",
                    request_seen=True,
                    response_status=200,
                    attempted_at=datetime.now().isoformat(timespec="seconds"),
                ),
                confirmation=dom_confirmation(msg, done_state=True),
                pre_state="PENDING",
                post_state="DONE",
                transition="PENDING_TO_DONE",
                attribution="runner",
            )
        last_err = _pmcat_tries_detail(tries)
        print(f"  pmcat attempt {attempt}/{PMCAT_CAPTCHA_MAX_TRIES} failed: {last_err}", flush=True)
        if _pmcat_auth_lost(tries):
            need_reauth = True
        await asyncio.sleep(1.2)

    # 落账兜底:签到可能已经成功,只是当轮回读抖动、或第二轮被「今日已签」
    # 打回 —— 判失败前以 /api/me 为准再确认一次,别把已签的一天记成失败。
    final_me = _pmcat_payload(await _pmcat_api(page, "/api/me"))
    final_checkin = final_me.get("checkin") if isinstance(final_me.get("checkin"), dict) else {}
    if final_checkin.get("checked_in_today"):
        return _pmcat_already_result(kind, final_me)

    if _pmcat_auth_lost(all_tries):
        return fail_result(
            "auth_required",
            detail=last_err or "签到过程中会话失效",
            adapter=kind,
            stage="auth",
        )
    return fail_result("captcha_failed", detail=last_err or "滑块验证未通过", adapter=kind, stage="captcha")


YUNZI_API_BASE = "https://yunzhi.new-gm.cn/yunzhi"


YUNZI_ENTRY_URL = "https://yunzhi.play.cn/ai/?channel_code=00000042"


YUNZI_BENEFIT_ID = "158"  # 云机空间服务（新开）


_YUNZI_SIGN_SALT = "7f9e2d08c1b5a3709e4f6d2a8c0e1b3f"


_YUNZI_HMAC_KEY = "8822FF81B6623e6f338d6F2A7F49DA83"


_YUNZI_VERSION = "10310"


_YUNZI_CHANNEL_CODE = "00000042"


# h5 axios 头签名排除表(与前端 bundle Qu 完全一致);这些头不参与 HMAC 输入。
_YUNZI_HMAC_EXCLUDED_HEADERS = frozenset({
    "content-length", "host", "connection", "accept-encoding", "user-agent",
    "sign", "content-type", "accept", "device_code", "model", "api_level",
    "cache-control",
})


# 页面内 fetch;CORS 由服务端对 yunzhi.play.cn / act.new-gm.cn 放行。
_YUNZI_FETCH_JS = """
async (p) => {
    try {
        const opt = { method: p.method, headers: p.headers, credentials: 'omit' };
        if (p.body !== null && p.body !== undefined) opt.body = p.body;
        const r = await fetch(p.url, opt);
        let data = null;
        try { data = await r.json(); } catch (e) { data = null; }
        let auth = '';
        try { auth = r.headers.get('authorization') || ''; } catch (e) {}
        return { _http_status: r.status, _authorization: auth, _data: data };
    } catch (e) {
        return { _http_status: 0, _authorization: '', _data: null, _err: String(e) };
    }
}
"""


# 从页面读取持久化登录态(勿写入任何笔记/日志,凭据只留在浏览器 profile 内)。
_YUNZI_CREDS_JS = """
() => {
    let token = '';
    try { token = localStorage.getItem('cloud_phone_token') || ''; } catch (e) {}
    if (!token) {
        try {
            const m = document.cookie.match(/(?:^|; )CG_CLINET_USER_TOKEN_YUN=([^;]*)/);
            if (m) token = decodeURIComponent(m[1]);
        } catch (e) {}
    }
    let deviceNo = '';
    try { deviceNo = localStorage.getItem('cloud_phone_device_no') || ''; } catch (e) {}
    return { token: token, deviceNo: deviceNo };
}
"""


def _yunzhi_request_id() -> str:
    """32 位无横线 hex(与前端模板 'xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx' 一致)."""
    tpl = "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx"
    hexch = "0123456789abcdef"
    out = []
    for ch in tpl:
        if ch == "x":
            out.append(random.choice(hexch))
        elif ch == "y":
            out.append(random.choice("89ab"))
        else:
            out.append(ch)
    return "".join(out)


def _yunzhi_md5_sign(params: dict) -> str:
    """体签名 = MD5(除 sign 外非 null 参数 key 升序 k=v & 拼接 + 盐).

    与前端 ua()/Le() 逐字节一致(2026-10-01 用 6 个抓包样本验证全通过)。
    """
    items = {k: v for k, v in (params or {}).items() if k != "sign" and v is not None}
    qs = "&".join(f"{k}={items[k]}" for k in sorted(items))
    return hashlib.md5((qs + _YUNZI_SIGN_SALT).encode("utf-8")).hexdigest()


def _yunzhi_canonical_headers(headers: dict) -> str:
    """头规范化:键小写、剔除 Qu 排除表、按 key 升序 'k=v' & 拼接."""
    n = {}
    for k, v in (headers or {}).items():
        if v is None:
            continue
        o = str(k).lower()
        if o in _YUNZI_HMAC_EXCLUDED_HEADERS:
            continue
        n[o] = str(v)
    return "&".join(f"{k}={n[k]}" for k in sorted(n))


def _yunzhi_hmac_sign(method: str, sign_path: str, params: dict | None,
                      body: dict | None, headers: dict) -> str:
    """头签名 = HMAC-SHA256("METHOD\\npath\\nparams\\nbody\\nheaders\\n", key).

    sign_path 必须以 /yunzhi 开头(如 /yunzhi/api/content/home-popups/init,
    漏 /api 段会被服务端判签名失败)。body 为 dict 时按 key 升序 k=v 拼接,
    dict/list 值 JSON 序列化(与前端 Xu() 一致)。
    """
    def zu(p):
        if not p:
            return ""
        return "&".join(f"{k}={p[k]}" for k in sorted(p) if p[k] is not None)

    def xu(d):
        if not d:
            return ""
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except Exception:
                return d
        if not isinstance(d, dict):
            return str(d)
        out = []
        for k in sorted(d.keys()):
            v = d[k]
            if v is None:
                continue
            if isinstance(v, (dict, list)):
                out.append(f"{k}={json.dumps(v, separators=(',', ':'), ensure_ascii=False)}")
            else:
                out.append(f"{k}={v}")
        return "&".join(out)

    raw = (
        f"{(method or 'get').upper()}\n{sign_path}\n{zu(params or {})}\n"
        f"{xu(body or {})}\n{_yunzhi_canonical_headers(headers)}\n"
    )
    return hmac.new(_YUNZI_HMAC_KEY.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def _yunzhi_build_headers(token: str, device_no: str, method: str,
                          api_path: str, body: dict | None) -> dict:
    """构造 h5 风格请求头并计算头签名.

    body 必须是「最终请求体」(业务参数 + timestamp + 体签名 sign),与前端一致:
    拦截器在 e.data 已含 sign 后才计算头签名(ed(..., o=e.data, ...))。
    """
    headers = {
        "authorization": token or "",
        "device_type": "3",
        "client_type": "h5",
        "channel_code": _YUNZI_CHANNEL_CODE,
        "version": _YUNZI_VERSION,
        "api_version": "1",
        "device_no": device_no or "0123456789abcdef",
        "accept": "application/json",
        "content-type": "application/json",
        "cache-control": "no-cache",
        "timestamp": str(int(time.time() * 1000)),
        "request_id": _yunzhi_request_id(),
    }
    headers["sign"] = _yunzhi_hmac_sign(method, "/yunzhi" + api_path, None, body, headers)
    return headers


async def _yunzhi_api(page, method: str, api_path: str, token: str, device_no: str,
                      body_params: dict | None = None) -> dict:
    """经 9222 页面内 fetch 调用 yunzhi API(直连会被 WAF 503).

    返回 {_http_status, _authorization, _data};_data 为业务 JSON {code,message,data}。
    有 body_params 时先拼最终请求体(业务参数 + timestamp + MD5 体签名),
    再对最终体计算头签名 —— 与前端「调用方先加 sign、拦截器后算头签名」时序一致。
    """
    body = None
    # 注意 `is not None`: lobster/pool/byUser 等新接口无体 POST 会「系统异常」,
    # 空参也必须带 timestamp+体签名(与前端一致, 2026-12-12)
    if body_params is not None:
        body = dict(body_params)
        body["timestamp"] = int(time.time() * 1000)
        body["sign"] = _yunzhi_md5_sign(body)
    headers = _yunzhi_build_headers(token, device_no, method, api_path, body)
    payload = {
        "method": (method or "GET").upper(),
        "url": YUNZI_API_BASE + api_path,
        "headers": headers,
        # 以 Python 预序列化 JSON 字符串直传 fetch,避免 Playwright→JS 序列化
        # 对 >2^53 大整型(如未来 16 位以上 userItemId)丢精度
        "body": json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body else None,
    }
    try:
        resp = await page.evaluate(_YUNZI_FETCH_JS, payload)
    except Exception as e:
        return {"_http_status": 0, "_authorization": "", "_data": None, "_err": str(e)}
    if not isinstance(resp, dict):
        return {"_http_status": 0, "_authorization": "", "_data": None}
    resp.setdefault("_authorization", "")
    resp.setdefault("_data", None)
    return resp


def _yunzhi_pick_running_device(devices: list) -> dict | None:
    """优先取运行中(status=2)云机;退化取首个."""
    if not isinstance(devices, list):
        return None
    for d in devices:
        if isinstance(d, dict) and d.get("status") == 2:
            return d
    for d in devices:
        if isinstance(d, dict):
            return d
    return None


def _yunzhi_is_auth_err(msg: str) -> bool:
    """错误信息是否指向登录态失效(引导 auth_required).

    只认语义关键词;HTTP 401/403 由调用点按状态码单独判断,
    此处不做数字子串匹配(避免命中「错误码 40102」之类误判)。
    """
    low = (msg or "").lower()
    return "登录" in msg or "login" in low or "token" in low or "auth" in low


def _yunzhi_check_business(resp: dict, what: str) -> tuple[dict, str]:
    """严格校验 _yunzhi_api 响应:HTTP 200 + 业务 code ∈ (0,200) 才放行.

    返回 (data, err);err 非空即失败。防御假 ALREADY(2026-10-01 review):
    evaluate 异常(_http_status=0)、WAF 503、业务错误码都必须显式失败,
    不允许 lenient 判定把异常穿透成「今日无可领项」。
    """
    if not isinstance(resp, dict):
        return {}, f"{what}: 响应类型异常"
    status = resp.get("_http_status")
    data = resp.get("_data") if isinstance(resp.get("_data"), dict) else {}
    if status == 0:
        return {}, f"{what}: 页面内 fetch 异常 {str(resp.get('_err') or '')[:120]}"
    if status != 200:
        return {}, f"{what}: HTTP {status}"
    code = data.get("code")
    # 新接口族(如 member/vendor/user/list)业务码是字符串形态 "0"/"200"
    code_norm = code.strip() if isinstance(code, str) else code
    try:
        code_ok = code_norm in (0, 200) or int(code_norm) in (0, 200)
    except (TypeError, ValueError):
        code_ok = False
    if not code_ok:
        msg = str(data.get("message") or f"code={code}")
        return data, f"{what}: {msg}"
    inner = data.get("data")
    # 双层包裹: data 仍是 {code,message,data} 时剥一层(2026-12-12 vendor/user/list 实测)
    if isinstance(inner, dict) and "code" in inner and "data" in inner and "message" in inner:
        inner_code = inner.get("code")
        inner_norm = inner_code.strip() if isinstance(inner_code, str) else inner_code
        try:
            inner_ok = inner_norm in (0, 200) or int(inner_norm) in (0, 200)
        except (TypeError, ValueError):
            inner_ok = False
        if inner_ok:
            return inner.get("data") or {}, ""
        return data, f"{what}: {inner.get('message') or f'code={inner_code}'}"
    return inner or {}, ""


def _yunzhi_device_balance_evidence(bd: dict) -> BalanceEvidence | None:
    """从 benefit/user/benefit 响应提取云机有效期,供站点卡片展示 (2026-12-05).

    取运行中(status=2)云机的 expireTime;无运行实例则退化取首个。
    挂 BalanceEvidence.raw_text 走 record_site_balance → sites.last_balance_text,
    面板站点卡片即显「有效期至 …」。无云机或响应异常返回 None(不落卡)。
    """
    if not isinstance(bd, dict):
        return None
    device = _yunzhi_pick_running_device(bd.get("cloudDevices") or [])
    if not device:
        return None
    exp = str(device.get("expireTime") or "").strip()
    if not exp:
        return None
    return BalanceEvidence(
        raw_text=f"有效期至 {exp}",
        source="api",
        captured_at=datetime.now().isoformat(timespec="seconds"),
    )


def _yunzhi_vendor_balance_evidence(ven: dict | list) -> BalanceEvidence | None:
    """从 member/vendor/user/list 响应提取云机会员有效期 (2026-12-12 接口退役降级).

    benefit/user/benefit 已于 2026-12-12 退役(全参数一律「权益不存在或已过期」码 1017),
    前端改查 member/vendor/user/list: data[] 各维度会员, vendorName=cloud-device 行
    即「云机会员」, memberId=云机编号, expireTime 为真实云机有效期。
    注意: lobster/pool/byUser 的 expireTime 是「龙虾会员」维度, 与云机无关, 勿用。
    _yunzhi_check_business 剥层后传入的是 data 数组(list), 兼容 dict 包裹两种形态。
    raw_text 格式与 _yunzhi_device_balance_evidence 一致, 面板卡片展示不变。
    """
    if isinstance(ven, dict):
        rows = ven.get("data") if isinstance(ven.get("data"), list) else ven.get("dataList") or []
    elif isinstance(ven, list):
        rows = ven
    else:
        return None
    for row in rows:
        if not isinstance(row, dict) or row.get("vendorName") != "cloud-device":
            continue
        if row.get("status") != 1:
            continue
        exp = str(row.get("expireTime") or "").strip()
        if not exp:
            continue
        return BalanceEvidence(
            raw_text=f"有效期至 {exp}",
            source="api",
            captured_at=datetime.now().isoformat(timespec="seconds"),
        )
    return None


def _yunzhi_load_external_token(site_name: str) -> tuple[str, str, Path | None]:
    """读取专属 Token 配置文件 (~/.config/daily-checkin/credentials/{site_name}.json).

    用于多账号场景(如 yunzhi_win),避免依赖或覆盖 9222 共享 profile 的登录态.
    返回 (token, device_no, file_path)。未找到或损坏返回 ("", "", None)。
    """
    safe_name = re.sub(r"[^a-zA-Z0-9_\-]", "", site_name or "")
    if not safe_name:
        return "", "", None
    candidates = [
        Path.home() / ".config" / "daily-checkin" / "credentials" / f"{safe_name}.json",
        Path.home() / ".hermes" / "checkin" / f"{safe_name}.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                # 防御式权限收紧: 凭据文件严禁 group/other 读写权限
                try:
                    st = p.stat()
                    if (st.st_mode & 0o077) != 0:
                        try:
                            p.chmod(0o600)
                        except OSError:
                            pass
                except OSError:
                    pass
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    tok = str(data.get("token") or "").strip()
                    dev = str(data.get("deviceNo") or "").strip()
                    if tok:
                        return tok, dev, p
            except Exception:
                pass
    return "", "", None


def _yunzhi_save_external_token(path: Path | None, new_token: str) -> None:
    """当接口返回轮换 _authorization 时安全写回配置文件,保障长期免登."""
    if not path or not new_token:
        return
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("token") != new_token:
                data["token"] = new_token
                data["updated_at"] = datetime.now().isoformat(timespec="seconds")
                payload = json.dumps(data, indent=2, ensure_ascii=False)
                # 原子写盘: 临时文件写盘 + 强制 0600 + os.replace 原子替换, 防进程异常退出截断文件
                tmp_path = path.with_suffix(f".tmp.{os.getpid()}")
                tmp_path.write_text(payload, encoding="utf-8")
                try:
                    tmp_path.chmod(0o600)
                except OSError:
                    pass
                os.replace(tmp_path, path)
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
                print(f"  yunzhi: 凭据文件已自动安全更新至新 Token ({path})", flush=True)
    except Exception as e:
        print(f"  yunzhi warning: 自动更新凭据文件失败 ({path}): {e}", flush=True)


async def yunzhi_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """云智手机(yunzhi.play.cn)「今日登录福利」纯 RPC 签到流程 (2026-10-01 接入).

    流程:领每日弹窗福利卡(如可领) → 查 benefit 158 待开通 userItems →
    对运行中云机(status=2)发起 benefit/claim → 轮询 claim/status 至成功。
    P0:主账号凭据只读自 9222 profile(localStorage/Cookie),多账号优先读专属
    credentials JSON 文件;严禁任何清空 Cookie/Storage 的操作;
    全部 API 走页面内 fetch,不做任何 UI 点击。
    """
    kind = adapter.kind or "yunzhi"
    site_url = adapter.url or YUNZI_ENTRY_URL
    print(f"  yunzhi flow: {adapter.name} -> {site_url}", flush=True)

    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as e:
        print(f"  yunzhi goto warning (continuing): {e}", flush=True)

    await bypass_chrome_interstitial_if_needed(page)

    ext_token, ext_device, token_path = _yunzhi_load_external_token(adapter.name)
    token = ext_token
    device_no = ext_device

    def _update_token(new_tok: str | None) -> None:
        nonlocal token
        if new_tok and new_tok != token:
            token = new_tok
            _yunzhi_save_external_token(token_path, token)

    if not token:
        # 轮询读取 localStorage 登录态(SPA commit 后立即可读)
        eval_errors = 0
        for _ in range(12):
            try:
                creds = await page.evaluate(_YUNZI_CREDS_JS)
            except Exception:
                creds = None
                eval_errors += 1
            if isinstance(creds, dict):
                token = str(creds.get("token") or "")
                device_no = str(creds.get("deviceNo") or "")
            if token:
                break
            try:
                cur_url = (await page_url(page) or "").lower()
            except Exception:
                cur_url = ""
            if "login" in cur_url:
                break
            await asyncio.sleep(0.8)
        if not token:
            # 区分「真未登录」与「页面持续异常」:后者不是登录态问题,
            # 报 auth_required 会误导排障方向(2026-10-01 review P3)
            if eval_errors >= 12:
                return fail_result(
                    "error",
                    detail=f"{adapter.name} 页面 evaluate 持续异常 {eval_errors} 次,登录态无法读取(页面可能已崩溃/被导航)",
                    adapter=kind, stage="auth",
                )
            return fail_result(
                "auth_required",
                detail=f"{adapter.name} 未登录(重要站，手机号验证码登录): 9222 profile 无 cloud_phone_token 且无本地凭据文件 (请在浏览器手机号验证码重登或配置 credentials)",
                adapter=kind, stage="auth",
            )
    else:
        print(f"  yunzhi: 使用外部专属凭据文件 ({token_path})", flush=True)

    # ---- Step 1: 每日弹窗福利(home-popups/init → {id}/claim) ----
    init = await _yunzhi_api(page, "GET", "/api/content/home-popups/init", token, device_no)
    _update_token(init.get("_authorization"))
    init_data, init_err = _yunzhi_check_business(init, "home-popups/init")
    if init_err:
        if _yunzhi_is_auth_err(init_err) or init.get("_http_status") in (401, 403):
            return fail_result("auth_required", detail=init_err, adapter=kind, stage="auth")
        return fail_result("error", detail=init_err, adapter=kind)

    popups = init_data.get("popups") or []
    claimable = [
        p for p in popups
        if isinstance(p, dict) and (p.get("canClaim") is True or str(p.get("state") or "") == "CAN_CLAIM")
    ]
    popup_note = ""
    if claimable:
        pid = claimable[0].get("popupId")
        if pid is not None:
            r = await _yunzhi_api(page, "POST", f"/api/content/home-popups/{pid}/claim", token, device_no)
            _update_token(r.get("_authorization"))
            rd, rd_err = _yunzhi_check_business(r, f"home-popups/{pid}/claim")
            if rd_err:
                popup_note = rd_err
            else:
                if rd.get("claimed") or rd.get("success"):
                    popup_note = f"弹窗{pid}福利卡领取成功"
                else:
                    popup_note = f"弹窗{pid}:{rd.get('failReason') or '未领取'}"
            print(f"  yunzhi popup claim: {popup_note}", flush=True)
        else:
            popup_note = "弹窗ID异常"
    else:
        popup_note = "今日弹窗无可领项"

    # ---- Step 2: 查询 benefit 158 待开通权益卡 ----
    async def _fetch_benefit():
        return await _yunzhi_api(
            page, "POST", "/api/benefit/user/benefit", token, device_no,
            body_params={"benefitConfigId": YUNZI_BENEFIT_ID},
        )

    # 弹窗刚领成功但卡片异步入账通常需 1~2s:
    # 异步入账期间服务端会返回「权益不存在或已过期」或 userItems 数组为空。
    # 刚领取成功时前置缓冲 1.5s，并在暂态错误/空卡时轮询重试。
    is_fresh_claimed = "领取成功" in popup_note
    if is_fresh_claimed:
        await asyncio.sleep(1.5)

    max_benefit_retries = 4 if is_fresh_claimed else 1
    bd = {}
    det_err = ""
    user_items = []
    devices = []

    for attempt in range(max_benefit_retries):
        if attempt > 0:
            await asyncio.sleep(1.5)
        det = await _fetch_benefit()
        _update_token(det.get("_authorization"))
        bd_curr, err_curr = _yunzhi_check_business(det, "benefit/user/benefit")
        if _yunzhi_is_auth_err(err_curr) or det.get("_http_status") in (401, 403):
            return fail_result("auth_required", detail=err_curr, adapter=kind, stage="auth")

        if err_curr:
            det_err = err_curr
            # 刚领完弹窗的异步入账窗口内，未入账可能返回「权益不存在或已过期」等暂态，继续重试
            if is_fresh_claimed and any(kw in err_curr for kw in ("不存在", "过期", "未找到")):
                continue
            break

        det_err = ""
        bd = bd_curr
        user_items = bd.get("userItems") or []
        devices = bd.get("cloudDevices") or []
        if user_items:
            break

    if det_err:
        # 2026-12-12 站方接口退役: benefit/user/benefit 全参数(含空参)一律
        # 「权益不存在或已过期」(业务码 1017), 前端 SPA 已改调新接口族。
        # 弹窗领取(签到本体)仍走旧链路且正常 → 降级: 从 member/vendor/user/list
        # 取 vendorName=cloud-device(云机会员)的 expireTime 作真实有效期证据。
        # 注意勿用 lobster/pool/byUser 的 expireTime——那是「龙虾会员」(cloud-lobster)
        # 的维度, 与云机有效期无关(实测双端差 3 天/相差悬殊, 2026-12-12 踩坑)。
        if "权益不存在或已过期" in det_err:
            ven = await _yunzhi_api(
                page, "POST", "/api/benefit/member/vendor/user/list", token, device_no,
                body_params={},
            )
            _update_token(ven.get("_authorization"))
            ven_data, ven_err = _yunzhi_check_business(ven, "benefit/member/vendor/user/list")
            if _yunzhi_is_auth_err(ven_err) or ven.get("_http_status") in (401, 403):
                return fail_result("auth_required", detail=ven_err or det_err, adapter=kind, stage="auth")
            balance = None if ven_err else _yunzhi_vendor_balance_evidence(ven_data)
            if balance is None:
                # 新接口也拿不到在保证据 → 才是真失败(服务端异常/云机掉保)
                return fail_result(
                    "error",
                    detail=f"{popup_note}; {det_err}; 降级查询云机会员也失败: {ven_err or '响应无 cloud-device expireTime'}",
                    adapter=kind,
                )
            # 新接口确认云机在保: 弹窗已领 → OK; 弹窗无可领 → ALREADY(带在保证据)
            detail = f"{popup_note}; 旧权益接口已退役, 云机会员在保({balance.raw_text})"
            if is_fresh_claimed:
                return ok_result(
                    "OK", adapter=kind, detail=detail, balance=balance,
                    confirmation=dom_confirmation(detail, done_state=True),
                    pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE",
                    attribution="runner",
                )
            return ok_result(
                "ALREADY", adapter=kind, detail=detail, balance=balance,
                confirmation=dom_confirmation(detail, done_state=True),
                pre_state="DONE", post_state="DONE", transition="NONE", attribution="precheck",
            )
        fail_detail = f"{popup_note}; {det_err}" if popup_note else det_err
        return fail_result("error", detail=fail_detail, adapter=kind)

    if not user_items:
        # ALREADY 必须有正向证据:无可领弹窗 + remainingQuota==0 双确认;
        # 其余形状(字段缺失/领取成功但卡未入账)一律显式失败,禁止假已领。
        if not claimable and bd.get("remainingQuota") == 0:
            detail = f"{popup_note}; 无待开通权益卡(remainingQuota=0)"
            # 站点卡片顺带展示云机有效期(2026-12-05 用户要求):
            # ALREADY 时 bd.cloudDevices 已含到期时间,零额外请求。
            balance = _yunzhi_device_balance_evidence(bd)
            return ok_result(
                "ALREADY", adapter=kind, detail=detail, balance=balance,
                confirmation=dom_confirmation(detail, done_state=True),
                pre_state="DONE", post_state="DONE", transition="NONE", attribution="precheck",
            )
        return fail_result(
            "no_confirm",
            detail=f"{popup_note}; userItems 空但状态异常(remainingQuota={bd.get('remainingQuota')})",
            adapter=kind, stage="confirm",
        )

    device = _yunzhi_pick_running_device(devices)
    if not device or not device.get("vendorResourceId"):
        return fail_result(
            "no_confirm",
            detail="有权益卡但无可用云机实例(cloudDevices 为空或缺 vendorResourceId)",
            adapter=kind, stage="action",
        )
    resource_id = str(device.get("vendorResourceId"))

    # ---- Step 3+4: 逐卡开通(benefit/claim → 轮询 claim/status) ----
    action = ActionEvidence(
        kind="api_call",
        target="POST /benefit/claim",
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    activated: list[str] = []
    failures: list[str] = []
    for item in user_items:
        if not isinstance(item, dict):
            continue
        uid = item.get("userItemId")
        if uid is None:
            continue
        claim = await _yunzhi_api(
            page, "POST", "/api/benefit/claim", token, device_no,
            body_params={"userItemId": uid, "resourceId": resource_id},
        )
        _update_token(claim.get("_authorization"))
        cd, claim_err = _yunzhi_check_business(claim, "benefit/claim")
        if claim_err:
            # 仅匹配明确的「已领取」语义;过宽的 "已" 会把「已过期」等
            # 非已领错误误判成已开通(2026-10-01 review P2 修复)
            if (any(w in claim_err for w in ("已领取", "已开通", "已使用", "重复领取"))
                    or "already" in claim_err.lower() or "repeat" in claim_err.lower()):
                activated.append(f"卡{uid}:已开通")
            else:
                failures.append(claim_err)
            continue
        claim_id = cd.get("claimId")
        st = cd.get("status")
        if claim_id is None:
            failures.append(f"卡{uid}: claim 响应缺 claimId({str(cd)[:80]})")
            continue
        done = False
        for _ in range(10):
            if st == 1:
                activated.append(f"卡{uid}→{resource_id}")
                done = True
                break
            if st == 2:
                failures.append(str(cd.get("errorMsg") or f"claim {claim_id} 领取失败"))
                done = True
                break
            await asyncio.sleep(2)
            ps = await _yunzhi_api(
                page, "POST", "/api/benefit/claim/status", token, device_no,
                body_params={"claimId": claim_id},
            )
            _update_token(ps.get("_authorization"))
            pd, ps_err = _yunzhi_check_business(ps, "benefit/claim/status")
            if ps_err:
                failures.append(ps_err)
                done = True
                break
            st = pd.get("status")
            cd = pd
        if not done:
            failures.append(f"claim {claim_id} 轮询超时(status={st})")

    if activated:
        detail = "; ".join(activated)
        if popup_note:
            detail = f"{popup_note}; " + detail
        if failures:
            detail += "; 部分失败: " + "; ".join(failures)
        # 二次确认:复查 remainingQuota 归零与云机有效期
        bd2: dict = {}
        try:
            det2 = await _fetch_benefit()
            _update_token(det2.get("_authorization"))
            bd2, _ = _yunzhi_check_business(det2, "benefit/user/benefit[post-check]")
            exp = ""
            for d in (bd2.get("cloudDevices") or []):
                if isinstance(d, dict) and str(d.get("vendorResourceId") or "") == resource_id and d.get("expireTime"):
                    exp = str(d.get("expireTime"))
                    break
            if exp:
                detail += f"; 有效期至 {exp}"
            quota = bd2.get("remainingQuota")
            if quota not in (None, ""):
                detail += f"; remainingQuota={quota}"
        except Exception:
            pass
        return ok_result(
            "OK", adapter=kind, detail=detail, action=action,
            # 站点卡片顺带展示云机有效期(2026-12-05 用户要求):
            # 二次确认已查过 bd2,直接复用,零额外请求;二次确认失败则退化用 bd。
            balance=_yunzhi_device_balance_evidence(bd2 or bd),
            confirmation=dom_confirmation(detail, done_state=True),
            pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE",
            attribution="runner",
        )
    return fail_result(
        "no_confirm", detail="; ".join(failures) or "无开通结果", adapter=kind,
        action=action, stage="confirm",
    )


async def _ilovecat_fetch_status(page) -> dict:
    """通过页面内 fetch 权威查询 /api/cat/status 接口状态."""
    try:
        return await page.evaluate(
            '''async () => {
                let uid = localStorage.getItem('uid');
                if (!uid) {
                    try {
                        const u = JSON.parse(localStorage.getItem('user') || '{}');
                        uid = u.id;
                    } catch(e) {}
                }
                const headers = {};
                if (uid) {
                    headers['New-Api-User'] = String(uid);
                }
                const res = await fetch('/api/cat/status', {
                    headers: headers
                });
                if (!res.ok) {
                    return { ok: false, status: res.status };
                }
                const json = await res.json();
                return { ok: true, status: res.status, data: json?.data || {} };
            }'''
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}


async def ilovecat_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """靴貓公益站 (api.ilovecat520.me) 每日摸猫 + 猫咪占卜 专属签到流程.

    业务机制:
    1. 页面入口: /playground (或 /dashboard/overview，支持从 overview 导航至 playground)
    2. 优先关闭公共/公告: 进入页面及操作前优先调用 dismiss_obstructing_dialogs 关闭公告弹窗
    3. 每日摸猫: 点击 button.cat-pet__cat (摸猫)，成功后获得鱼罐头，按钮变为 .is-done
    4. 猫咪占卜: 点击 button.cat-fortune__drum (抽签)，成功后抽取签文并获得鱼罐头，按钮变为 .is-done 且 disabled
    5. 权威状态: GET /api/cat/status 返回 pet.played 与 fortune.played
    6. SSO 维护: 未登录或掉登录时前往 /login 走 LinuxDO OAuth 回跳
    """
    kind = adapter.kind or "ilovecat"
    configured_url = (adapter.url or "").strip()
    playground_url = "https://api.ilovecat520.me/playground"
    overview_url = "https://api.ilovecat520.me/dashboard/overview"
    # 若配置为 overview 或未指定，先进入 overview 关闭公告，再前往 playground；若直指 playground 则直接加载
    start_url = configured_url if configured_url else overview_url

    print(f"  ilovecat flow: {adapter.name} (start: {start_url})", flush=True)

    async def _ensure_sso():
        if "/login" not in (page.url or "") and "/sign-in" not in (page.url or ""):
            try:
                await page.goto("https://api.ilovecat520.me/login", wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
                await asyncio.sleep(1.0)
            except Exception:
                pass
        await check_terms(page)
        await asyncio.sleep(0.3)
        sso_status = await try_linuxdo_sso(page, origin_host="api.ilovecat520.me", browser=browser)
        return sso_status

    # 1. 打开初始页面 (overview 或 playground)
    try:
        await page.goto(start_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    # 【关键】进入后首先关闭可能遮挡的公告弹窗 (公共/公告)
    await dismiss_obstructing_dialogs(page, stage="ilovecat_init")

    cur_url = await page_url(page)
    cur_text = await page_text(page, 600)

    # 2. 检查登录态
    if is_auth_page_url(cur_url) or looks_logged_out(cur_text):
        print("  ilovecat: unauthenticated, performing LinuxDO SSO...", flush=True)
        sso_res = await _ensure_sso()
        if sso_res not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {sso_res}", adapter=kind)
        try:
            await page.goto(start_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            await wait_text_ready(page, 30, adapter.ready_rounds)
            await dismiss_obstructing_dialogs(page, stage="ilovecat_post_sso")
        except Exception:
            pass

    # 若当前在 overview 或其他非 playground 页面，前往 playground 准备签到
    cur_url = await page_url(page)
    if "/playground" not in cur_url:
        print(f"  ilovecat: navigating from {cur_url} to {playground_url}...", flush=True)
        try:
            await page.goto(playground_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            await wait_text_ready(page, 30, adapter.ready_rounds)
            await dismiss_obstructing_dialogs(page, stage="ilovecat_playground")
        except Exception as nav_err:
            print(f"  ilovecat: failed to navigate to playground: {nav_err}", flush=True)

    # 3. 检查当前两项状态 (权威 API + DOM 双保险)
    api_stat = await _ilovecat_fetch_status(page)
    stat_data = api_stat.get("data", {}) if api_stat.get("ok") else {}
    pet_played = bool(stat_data.get("pet", {}).get("played"))
    fortune_played = bool(stat_data.get("fortune", {}).get("played"))

    # 若 API 获取失败，退化为 DOM 检查
    if not api_stat.get("ok"):
        pet_done_loc = page.locator("button.cat-pet__cat.is-done, .cat-pet:has-text('明天再来摸摸吧')")
        if await pet_done_loc.count() > 0:
            pet_played = True
        fortune_done_loc = page.locator("button.cat-fortune__drum.is-done, .cat-fortune:has-text('今天已经抽过了')")
        if await fortune_done_loc.count() > 0:
            fortune_played = True

    # 若两项均已完成
    if pet_played and fortune_played:
        print("  ilovecat: both pet and fortune already completed", flush=True)
        details = []
        if stat_data.get("pet", {}).get("reward"):
            details.append(f"摸猫(罐头+{stat_data['pet']['reward']/100:.2f})")
        else:
            details.append("摸猫已完成")
        if stat_data.get("fortune", {}).get("reward"):
            details.append(f"占卜(罐头+{stat_data['fortune']['reward']/100:.2f})")
        else:
            details.append("占卜已完成")
        return confirmed_done_result("; ".join(details), adapter=kind)

    # 4. 执行未完成的签到动作前，再次确保没有弹出遮挡的公告弹窗
    await dismiss_obstructing_dialogs(page, stage="ilovecat_pre_action")

    actions_taken = []
    action_evidences = []

    # 4.1 每日摸猫
    if not pet_played:
        print("  ilovecat: clicking 每日摸猫 (cat-pet__cat)...", flush=True)
        pet_btn = page.locator("button.cat-pet__cat, button[aria-label*='摸']").first
        if await pet_btn.count() > 0 and await pet_btn.is_visible(timeout=3000):
            try:
                await pet_btn.click(timeout=5000)
            except Exception as e:
                print(f"  ilovecat pet click fallback force: {e}", flush=True)
                await dismiss_obstructing_dialogs(page, stage="ilovecat_pet_retry")
                await pet_btn.click(force=True, timeout=5000)
            actions_taken.append("pet")
            action_evidences.append(ActionEvidence(kind="dom_click", target="button.cat-pet__cat", attempted_at=datetime.now().isoformat(timespec="seconds")))
            await asyncio.sleep(2.0)
        else:
            print("  ilovecat: pet button not visible or found", flush=True)

    # 4.2 猫咪占卜
    if not fortune_played:
        await dismiss_obstructing_dialogs(page, stage="ilovecat_pre_fortune")
        print("  ilovecat: clicking 猫咪占卜 (cat-fortune__drum)...", flush=True)
        fortune_btn = page.locator("button.cat-fortune__drum, button[aria-label*='抽']").first
        if await fortune_btn.count() > 0 and await fortune_btn.is_visible(timeout=3000):
            try:
                await fortune_btn.click(timeout=5000)
            except Exception as e:
                print(f"  ilovecat fortune click fallback force: {e}", flush=True)
                await dismiss_obstructing_dialogs(page, stage="ilovecat_fortune_retry")
                await fortune_btn.click(force=True, timeout=5000)
            actions_taken.append("fortune")
            action_evidences.append(ActionEvidence(kind="dom_click", target="button.cat-fortune__drum", attempted_at=datetime.now().isoformat(timespec="seconds")))
            await asyncio.sleep(2.0)
        else:
            print("  ilovecat: fortune button not visible or found", flush=True)

    # 5. 再次确认结果
    await asyncio.sleep(1.0)
    api_stat_after = await _ilovecat_fetch_status(page)
    stat_data_after = api_stat_after.get("data", {}) if api_stat_after.get("ok") else {}
    pet_played_after = bool(stat_data_after.get("pet", {}).get("played"))
    fortune_played_after = bool(stat_data_after.get("fortune", {}).get("played"))

    # 若 API 获取失败，退化为 DOM 检查
    if not api_stat_after.get("ok"):
        pet_done_loc = page.locator("button.cat-pet__cat.is-done, .cat-pet:has-text('明天再来摸摸吧')")
        if await pet_done_loc.count() > 0:
            pet_played_after = True
        fortune_done_loc = page.locator("button.cat-fortune__drum.is-done, .cat-fortune:has-text('今天已经抽过了')")
        if await fortune_done_loc.count() > 0:
            fortune_played_after = True

    combined_action = action_evidences[0] if action_evidences else ActionEvidence(kind="none")

    results_desc = []
    if pet_played_after:
        r = stat_data_after.get("pet", {}).get("reward")
        results_desc.append(f"摸猫成功(罐头+{r/100:.2f})" if r else "摸猫成功")
    if fortune_played_after:
        r = stat_data_after.get("fortune", {}).get("reward")
        results_desc.append(f"占卜成功(罐头+{r/100:.2f})" if r else "占卜成功")

    detail_str = "; ".join(results_desc) if results_desc else "摸猫与占卜操作完成"

    if pet_played_after and fortune_played_after:
        return ok_result(
            "OK", adapter=kind, detail=detail_str, action=combined_action,
            confirmation=dom_confirmation(detail_str, done_state=True),
            pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE",
            attribution="runner",
        )
    elif pet_played_after or fortune_played_after:
        # 部分成功也视为有效进展，记录 detail
        return ok_result(
            "OK", adapter=kind, detail=f"部分完成: {detail_str}", action=combined_action,
            confirmation=dom_confirmation(detail_str, done_state=True),
            pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE",
            attribution="runner",
        )

    text_final = await page_text(page, 900)
    return fail_result("no_confirm", detail=text_final[:100], adapter=kind, action=combined_action)


FENGWIND_STATUS_PATH = "/api/checkin/status"


FENGWIND_TOKEN_STORAGE_KEY = "welfare_token"


def _parse_utc_iso(s: str) -> datetime | None:
    """解析服务端 ISO8601(如 2026-09-07T00:00:00Z);失败返回 None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def fengwind_status_guard(status: dict | None, now: datetime | None = None) -> CheckinResult | None:
    """fengwind 服务端权威窗口守卫(业务根因修复,2026-09-07,2026-09-10加固)。

    背景:2026-09-06 run177 在北京 06:03(早于当日周期)跑 fengwind,页面残留
    上一周期「已签到」disabled,通用 already 判据误判 ALREADY 并把 daily_tasks
    标 done,导致 08:10 cron 跳过真实可签时段(用户只得手动领取)。

    根因:服务端周期按 UTC 0 点(北京 08:00)切新 biz_date。在北京 00:00~08:00 之间
    (UTC 未到 0 点),biz_date 仍是昨天,页面残留昨日已签——DOM 判据不可信。
    而旧守卫直接用 now >= next_reset_at 判断,但服务端在 08:00 进入新周期后
    next_reset_at 会自动推移到明天(09-11 00:00Z),导致 08:00 后的正常 cron
    永远满足 now < next_reset_at 从而被误判为 window_not_open 误拦。

    修复:
    1. 若 status 明示 can_check_in=True 且未签,直接放行(新周期已开且可签)。
    2. 若有 biz_date,以北京时间对比本地日期:若 biz_date < local_today(北京 00:00~08:00),
       说明今日新周期未开,返回 keep_pending("window_not_open");若 biz_date >= local_today,放行。
    3. 若只有 next_reset_at,以北京时间对比:若 next_reset 的北京日期仍在今天,且当前北京时间
       早于该重置点,说明今日 08:00 重置点未到,返回 keep_pending("window_not_open");
       若 next_reset 已经推移到未来日期或当前已过重置点,放行。
    4. status 缺失或不可解析 -> 保守放行 None。
    """
    if not status or not isinstance(status, dict):
        return None

    # 1. 权威可签字段优先
    if status.get("can_check_in") is True and not status.get("checked_in_today"):
        return None

    now_utc = now if now is not None else datetime.now(timezone.utc)
    beijing_tz = timezone(timedelta(hours=8))
    now_bj = now_utc.astimezone(beijing_tz)
    local_today = now_bj.strftime("%Y-%m-%d")

    # 2. biz_date 业务日判定
    biz_date = status.get("biz_date")
    if biz_date and isinstance(biz_date, str):
        if biz_date < local_today:
            nra = status.get("next_reset_at", "")
            return pending_result(
                "window_not_open",
                detail=(
                    f"fengwind 今日新周期未开:服务端 biz_date={biz_date} < 本地日期 {local_today} (next_reset_at={nra}),"
                    "页面残留昨日周期「已签到」不可作当日 ALREADY 判据;保持 pending 供周期开启后批次重跑"
                ),
            )
        return None

    # 3. next_reset_at 兜底判定
    nra = status.get("next_reset_at")
    reset_utc = _parse_utc_iso(nra)
    if reset_utc is not None:
        reset_bj = reset_utc.astimezone(beijing_tz)
        if reset_bj.strftime("%Y-%m-%d") == local_today and now_bj < reset_bj:
            return pending_result(
                "window_not_open",
                detail=(
                    f"fengwind 今日新周期未开:服务端下一次重置时间 {reset_bj.strftime('%Y-%m-%d %H:%M:%S')} (CST) 未到 (当前 {now_bj.strftime('%H:%M:%S')}),"
                    "页面残留昨日周期「已签到」不可作当日 ALREADY 判据;保持 pending 供周期开启后批次重跑"
                ),
            )
        return None

    return None


async def _ensure_fengwind_logged_in(page, site_url: str = "https://api-welfalre.fengwind.com/") -> bool:
    """Fengwind API 福利站 (api-welfalre.fengwind.com): 先登录后签到保障。

    1. 若已持有有效 welfare_token 且页面无「登录后签到」提示，直接返回 True。
    2. 若未登录（提示「请先登录后再签到」或存在「登录后签到」按钮），点击「登录后签到」。
    3. 监听/轮询跳转到 api.fengwind.com/sso/continue，若有授权按钮（继续/授权/允许/同意）自动点击。
    4. 等待回跳至 api-welfalre.fengwind.com/auth/callback 并自动 exchange 完成写入 localStorage['welfare_token']。
    5. 返回登录成功状态。
    """
    if not is_fengwind_site(site_url):
        return True
    try:
        tok = await page.evaluate("() => localStorage.getItem('welfare_token')")
        if tok and isinstance(tok, str) and len(tok) > 10:
            login_btn = page.locator('button:has-text("登录后签到")')
            if await login_btn.count() == 0 or not await login_btn.first.is_visible():
                return True
    except Exception:
        pass

    try:
        cur_url = getattr(page, "url", "") or ""
        if not is_fengwind_site(cur_url):
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                await wait_text_ready(page, 20, 6)
            except Exception:
                pass

        login_btn = page.locator('button:has-text("登录后签到")').first
        if await login_btn.count() > 0 and await login_btn.is_visible():
            print("  fengwind: not logged in, clicking 「登录后签到」...", flush=True)
            await login_btn.click()
            for _ in range(30):
                await asyncio.sleep(0.5)
                cur_url = getattr(page, "url", "") or ""
                # SSO 授权页面: 如有确认/继续按钮自动点击
                if "api.fengwind.com" in cur_url and "sso" in cur_url:
                    cands = page.locator('button:has-text("继续"), button:has-text("授权"), button:has-text("允许"), button:has-text("同意")')
                    if await cands.count() > 0 and await cands.first.is_visible():
                        print("  fengwind: confirming SSO authorization...", flush=True)
                        await cands.first.click()
                        await asyncio.sleep(1.0)
                # 回跳成功判断: welfare_token 写入且离开 callback
                if "api-welfalre.fengwind.com" in cur_url and "callback" not in cur_url:
                    tok = await page.evaluate("() => localStorage.getItem('welfare_token')")
                    if tok and isinstance(tok, str) and len(tok) > 10:
                        print("  fengwind: SSO login completed, welfare_token acquired", flush=True)
                        await asyncio.sleep(1.0)
                        return True
            print("  fengwind: SSO login timed out waiting for token", flush=True)
            return False
    except Exception as e:
        print(f"  fengwind: login attempt error: {e}", flush=True)
        return False
    return True


async def _fengwind_fetch_status(page, site_url: str) -> dict | None:
    """在 fengwind 页面上下文读取 /api/checkin/status(带 localStorage token)。

    SPA 用 localStorage['welfare_token'] 存 JWT,axios 拦截器自动注入
    Authorization: Bearer <token>;直接 page.request 调 API 会 401(missing bearer
    token),故必须 goto 到 feng 域名后用页内 fetch + 显式带 token。
    goto 失败/token 缺失/fetch 非 200 → 返回 None(调用方保守放行)。
    """
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        return None
    try:
        await wait_text_ready(page, 20, 6)
    except Exception:
        pass
    # 确保已先登录并获取 welfare_token
    await _ensure_fengwind_logged_in(page, site_url)
    try:
        data = await page.evaluate(
            """async () => {
              const tok = localStorage.getItem('welfare_token');
              if (!tok) return {err: 'no_token'};
              const r = await fetch('/api/checkin/status', {
                headers: {'Accept':'application/json', 'Authorization':'Bearer '+tok}
              });
              if (!r.ok) return {status: r.status};
              const j = await r.json();
              return j.data || {};
            }"""
        )
    except Exception:
        # evaluate 被 navigation/页面崩溃/CDP 抖动打断:无法取得权威状态 → 返回 None,
        # 由调用方保守放行(绝不让本站因状态读取失败而整站 crash/pending)。
        return None
    if not isinstance(data, dict) or "next_reset_at" not in data:
        return None
    return data


async def maybe_select_fengwind_validity(page, site_url: str) -> None:
    """Fengwind 福利站: 签到前先勾选有效期(默认选中2天/d2)."""
    if not is_fengwind_site(site_url):
        return
    try:
        label_2d = page.locator('label:has(input[name="checkin-validity"][value="d2"]), label:has-text("2天")').first
        if await label_2d.count() > 0 and await label_2d.is_visible(timeout=1000):
            print("  fengwind: select 2天 validity option", flush=True)
            await label_2d.click()
            await asyncio.sleep(0.3)
        else:
            input_2d = page.locator('input[name="checkin-validity"][value="d2"]')
            if await input_2d.count() > 0:
                print("  fengwind: check 2天 input", flush=True)
                await input_2d.check(force=True)
                await asyncio.sleep(0.3)
    except Exception as e:
        print(f"  fengwind validity select warning: {e}", flush=True)


async def try_signin_api(page, adapter: SiteAdapter) -> str:
    """POST a site's JSON sign-in API (anyrouter /api/user/sign_in) and judge by
    the JSON `success` field. These sites have no CTA and no 「已签到」 text — the
    console silently fires this on load and credits balance. The endpoint is
    idempotent: an already-signed live session still returns success:true, so a
    single POST lands the sign-in for the day regardless of when we run.
    Returns 'OK' on success:true, 'AUTH' on an HTTP auth-failure (401/403),
    'NO_GRANT' on an explicit success:false, 'FAIL' on a fetch/network error,
    and '' when the adapter has no signin_api (no-op)."""
    api = (adapter.signin_api or "").strip()
    if not api:
        return ""
    # Same-origin POST the console itself issues; the session cookie travels
    # automatically, so no extra auth setup is needed. Some clones (hcnsec,
    # edge/proxy style) additionally require a "New-Api-User: <uid>" identity
    # header whose value lives in localStorage under `uid` — pull it when the
    # adapter opts in.
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if getattr(adapter, "signin_api_uid_header", False):
        try:
            uid_val = await page.evaluate("() => localStorage.getItem('uid') || ''")
        except Exception:
            uid_val = ""
        print(f"  signin api uid-hdr: uid={uid_val!r}", flush=True)
        # The API layer authenticates by New-Api-User:<localStorage uid>. When
        # the page isn't logged in yet (uid empty), the header would be blank
        # and every call 401s. Ensure account login first so the uid exists.
        if not uid_val and get_account_credential(adapter.name):
            try:
                await _ensure_account_logged_in(page, adapter)
            except Exception:
                pass
            try:
                uid_val = await page.evaluate("() => localStorage.getItem('uid') || ''")
            except Exception:
                uid_val = ""
        if uid_val:
            headers["New-Api-User"] = str(uid_val)
    js = """async (cfg) => {
        const r = await fetch(cfg.api, { method: 'POST', headers: cfg.headers, body: '{}' });
        let body = '';
        try { body = await r.json(); }
        catch (e) { try { body = await r.text(); } catch (e2) {} }
        const txt = typeof body === 'string' ? body : JSON.stringify(body || {});
        const hasSuccessField = body && typeof body.success === 'boolean';
        const ok = hasSuccessField
            ? body.success === true
            : (body && (body.code === 0 || body.code === 200 || body.status === "success")) === true;
        return { status: r.status, text: txt, success: ok };
    }"""
    try:
        res = await page.evaluate(js, {"api": api, "headers": headers})
    except Exception as e:
        print(f"  ! signin api {api} evaluate failed: {e}", flush=True)
        return "FAIL"
    status = (res or {}).get("status")
    success = (res or {}).get("success") is True
    text = str((res or {}).get("text", ""))[:120]
    print(f"  signin api {api} -> status={status} success={success} {text}", flush=True)
    if success:
        return "OK"
    # 401/403 means the session isn't authenticated — a real auth problem, not
    # a declined sign-in. Distinct from NO_GRANT so the guard can report
    # auth_required (and re-auth) instead of a misleading no_grant.
    if status == 401 or status == 403:
        return "AUTH"
    # 2xx with success:false — the grant was already claimed today when the
    # body says so (hcnsec returns "今日已签到"); that's a done-state, not a
    # failure. Treat it as ALREADY so the dispatch reports the day as signed.
    if status is not None and status < 500:
        if not success and re.search(
            r"(?<!尚未)(?<!没有)(?<!还未)(?<!未)今日已签到(?!\s*(?:完|满|上限))"
            r"|(?<!尚未)(?<!没有)(?<!还未)(?<!未)今日已签(?!到?\s*(?:完|满|上限))"
            r"|(?<!尚未)(?<!没有)(?<!还未)(?<!未)已签到(?!\s*(?:完|满|上限|日期))"
            r"|今天已经签到|already.*check|already signed",
            text,
            re.I,
        ):
            print(f"  signin api {api}: already signed today", flush=True)
            return "ALREADY"
        # genuinely declined — reported distinctly
        return "NO_GRANT"
    return "FAIL"


def signin_api_result(adapter: SiteAdapter, status_text: str) -> CheckinResult:
    """Build a fully attributable CheckinResult for a JSON sign-in API call.
    The API POST is a real causal action (it credits the day's balance), so it
    carries runner attribution with an explicit PENDING→DONE transition — the
    same contract the validator require for any post-action OK."""
    api = (adapter.signin_api or "").strip()
    action = ActionEvidence(
        kind="api_post",
        target=api,
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    return ok_result(
        "OK",
        adapter=adapter.kind,
        detail=f"signin api {api}: {status_text}".strip(),
        action=action,
        confirmation=dom_confirmation("sign-in api success", done_state=True),
        pre_state="PENDING",
        post_state="DONE",
        transition="PENDING_TO_DONE",
        attribution="runner",
    )



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
