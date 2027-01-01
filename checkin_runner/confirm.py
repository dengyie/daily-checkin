"""Auto-extracted Phase 1 module: checkin_runner.confirm."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
from checkin_core.models import ConfirmationEvidence

from checkin_runner import cf_solver
from checkin_runner import config as _cfg
from checkin_runner.config import (
    CAPTCHA_WAIT_S,
    CDP_HTTP,
    STRONG_SUCCESS_PATTERNS,
    WEAK_NEED_TODAY,
)

async def wait_text_ready(page, min_len: int = 40, rounds: int = 15):
    for _ in range(rounds):
        await asyncio.sleep(1)
        try:
            n = await page.evaluate("document.body ? document.body.innerText.length : 0")
            if n > min_len:
                return True
        except Exception:
            continue
    return False


def merge_page_text(body: str, toast_bits: list[str] | None, n: int = 1200) -> str:
    """
    Prefer toast (high-signal confirm) over body when truncating.
    Pure helper — unit-tested without Playwright.
    """
    n = int(n) if n else 1200
    body = body or ""
    toasts = [t for t in (toast_bits or []) if t]
    if not toasts:
        return body[:n]
    extra = "\n".join(toasts)
    if len(extra) >= n:
        return extra[:n]
    # toast first, then as much body as fits
    remain = n - len(extra) - (1 if body else 0)
    if body and remain > 0:
        return (extra + "\n" + body[:remain])[:n]
    return extra[:n]


async def page_text(page, n: int = 1200) -> str:
    """Body + toast. Confirm gate depends on this. Toast is never truncated away."""
    n = int(n) if n else 1200
    body = ""
    try:
        body = await page.evaluate(
            "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
        )
        if not isinstance(body, str):
            body = ""
    except Exception as e:
        print(f"  ! page_text body: {e}", flush=True)
        body = ""

    toast_bits: list[str] = []
    for sel in (
        "[data-sonner-toast]",
        "[data-sonner-toaster]",
        "[role='status']",
        "[role='alert']",
        ".n-message",
        ".snack",
        ".ant-message",
        ".semi-toast",
        ".Toastify",
    ):
        try:
            loc = page.locator(sel)
            cnt = await loc.count()
            for i in range(min(cnt, 8)):
                try:
                    tx = (await loc.nth(i).inner_text(timeout=300) or "").strip()
                except Exception:
                    continue
                if tx:
                    toast_bits.append(tx)
        except Exception:
            continue

    return merge_page_text(body, toast_bits, n)


async def page_url(page) -> str:
    try:
        return page.url or ""
    except Exception:
        return ""


def is_cloudflare(url: str, text: str) -> bool:
    u = (url or "").lower()
    t = (text or "").lower()
    # Only real challenge URLs count. A site's own hostname may legitimately
    # contain "cloudflare" (cloudflare.pigeonw.com, 2026-10-30) and must not be
    # mistaken for an interstitial — the old substring test burned the whole
    # CF_WAIT_S window and failed the site as FAIL:cloudflare every run.
    try:
        host = urlparse(u).netloc
    except Exception:
        host = ""
    cf_hosted = (
        host == "challenges.cloudflare.com"
        or host.endswith(".challenges.cloudflare.com")
        or "/cdn-cgi/challenge-platform/" in u
        or "/cdn-cgi/l/chk_" in u
    )
    challenge_text = (
        "cf-challenge" in t
        or "checking your browser" in t
        or "just a moment" in t
        or "verify you are human" in t
        or "请完成安全验证" in (text or "")
        # 安全验证 is only a CF signal when Cloudflare is named too; real
        # Turnstile interstitials are caught by the challenges.cloudflare.com
        # URL branch, so a bare "turnstile" text mention (a site footer like
        # verydio's "Turnstile 已启用") deliberately does NOT count as blocked.
        or ("安全验证" in (text or "") and "cloudflare" in t)
    )
    return cf_hosted or challenge_text


def has_interactive_captcha(text: str, url: str = "") -> bool:
    """hCaptcha / reCAPTCHA / turnstile challenge text signals."""
    t = text or ""
    u = (url or "").lower()
    if "请先进行验证" in t or "请完成验证" in t or "人机验证" in t:
        return True
    if "安全验证" in t and "刷新验证码" in t:
        return True
    if "签到验证" in t and ("按照提示图形" in t or "点击大图" in t or "请依次点击" in t):
        return True
    if "hcaptcha" in u or "recaptcha" in u:
        return True
    if "h-captcha" in t.lower() or "hcaptcha" in t.lower():
        return True
    return False


_TURNSTILE_START_DOM_SELECTORS = (
    "button[data-relay-turnstile-start]:not([hidden])",
    "button:has-text('开始人机验证'):not([hidden])",
    "button:has-text('重新进行人机验证'):not([hidden])",
    "button:has-text('再次进行人机验证'):not([hidden])",
    "[role='dialog']:has-text('验证') button:has-text('开始认证'):not([hidden])",
    ".semi-modal:has-text('验证') button:has-text('开始认证'):not([hidden])",
)

_TURNSTILE_START_CLICK_SELECTORS = tuple(f"{sel}:not([disabled])" for sel in _TURNSTILE_START_DOM_SELECTORS)

_TURNSTILE_START_DOM_CSS = ", ".join(_TURNSTILE_START_DOM_SELECTORS)


async def captcha_dom_present(page) -> bool:
    """DOM-level captcha widgets (iframe / widget root).

    Turnstile's challenge frame URL is loaded internally, so the iframe's DOM
    ``src`` attribute does NOT contain "turnstile"/"challenges.cloudflare".
    CSS attribute selectors therefore miss it.  Match frames by their live URL
    instead, then fall back to CSS for classic hcaptcha/recaptcha roots.
    """
    try:
        for frame in page.frames:
            fu = (frame.url or "").lower()
            if any(
                k in fu
                for k in (
                    "challenges.cloudflare",
                    "challenge-platform",
                    "/turnstile/",
                    "hcaptcha",
                    "recaptcha",
                )
            ):
                return True
    except Exception:
        pass
    try:
        if await page.locator(
            "iframe[src*='hcaptcha'], iframe[src*='recaptcha'], iframe[src*='turnstile'], "
            "iframe[src*='challenges.cloudflare'], .h-captcha, [class*='h-captcha'], "
            "[class*='cf-turnstile'], #cf-turnstile, [data-sitekey], "
            # in-page captcha modals (随想 dash-turnstile-modal; Tencent turing popup)
            "[class*='turnstile-modal'], .captcha-card, [class*='captcha-card'], "
            ".captcha-panel, [class*='captcha-panel'], "
            "button:has-text('点击完成安全验证'), button:has-text('完成安全验证'), "
            + _TURNSTILE_START_DOM_CSS
        ).count() > 0:
            return True
    except Exception:
        pass
    return False


async def interactive_captcha_dom_present(page) -> bool:
    """True for captcha UI that needs a user gesture, not passive Turnstile."""
    try:
        for frame in page.frames:
            frame_url = (frame.url or "").lower()
            if "hcaptcha" in frame_url or "recaptcha" in frame_url:
                return True
    except Exception:
        pass
    try:
        return await page.locator(
            "iframe[src*='hcaptcha'], iframe[src*='recaptcha'], "
            ".h-captcha, [class*='h-captcha'], "
            "[class*='turnstile-modal'], .captcha-card, [class*='captcha-card'], "
            ".pow-captcha, "
            "[role='dialog']:has-text('安全验证'):has-text('刷新验证码'), "
            ".semi-modal:has-text('安全验证'):has-text('刷新验证码'), "
            "button:has-text('点击完成安全验证'), button:has-text('完成安全验证'), "
            + _TURNSTILE_START_DOM_CSS
        ).count() > 0
    except Exception:
        return False


async def sign_button_disabled(page) -> bool:
    for sel in (
        'button:has-text("签到领取奖励")',
        'button:has-text("立即签到")',
        'button:has-text("签到")',
        'button:has-text("领取")',
        'button:has-text("Check in")',
    ):
        loc = page.locator(sel).first
        try:
            if await loc.count() == 0:
                continue
            if not await loc.is_visible(timeout=200):
                continue
            if await loc.is_disabled():
                return True
        except Exception:
            continue
    return False


async def captcha_blocking(page) -> bool:
    """True when captcha still blocks check-in (prompt / widget + disabled CTA)."""
    try:
        url = await page_url(page)
        text = await page_text(page, 900)
    except Exception:
        return False
    if has_interactive_captcha(text, url):
        return True
    if await interactive_captcha_dom_present(page):
        return True
    if await captcha_dom_present(page):
        if await sign_button_disabled(page):
            return True
        # A standalone Turnstile token widget is passive. Let the CTA flow's
        # wait_turnstile_token() poll it instead of entering the human gate.
        return False
    return False


async def try_click_turnstile_start_button(page) -> bool:
    """Click an explicit Turnstile trigger button (e.g. turnstile-retry.js) when visible and enabled."""
    for sel in _TURNSTILE_START_CLICK_SELECTORS:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=250):
                try:
                    await loc.click(timeout=1500)
                except Exception:
                    await loc.click(timeout=1500, force=True)
                await asyncio.sleep(0.4)
                return True
        except Exception:
            continue
    return False


async def try_click_challenge_widgets(page) -> bool:
    """
    Best-effort click CF Turnstile / common checkbox challenges.
    Cannot solve image hCaptcha — only checkbox-style when reachable.
    """
    if await try_click_turnstile_start_button(page):
        return True
    clicked = False
    for sel in (
        '.pow-icon',
        'input[type="checkbox"]',
        'label:has-text("确认您是真人")',
        'label:has-text("Verify you are human")',
        'text=确认您是真人',
        'text=Verify you are human',
        '.cf-turnstile',
        '#cf-turnstile',
        '[data-sitekey]',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=250):
                await loc.click(timeout=1500, force=True)
                clicked = True
                await asyncio.sleep(0.4)
        except Exception:
            continue
    try:
        for frame in page.frames:
            fu = (frame.url or "").lower()
            interesting = any(
                k in fu for k in ("turnstile", "cloudflare", "hcaptcha", "recaptcha", "challenges")
            )
            if frame == page.main_frame and not interesting:
                continue
            if not interesting and frame != page.main_frame:
                # still try child frames with empty/about urls once
                if fu and not any(k in fu for k in ("about:", "blank")):
                    if "captcha" not in fu and "challenge" not in fu:
                        continue
            for sel in (
                'input[type="checkbox"]',
                '#checkbox',
                '.ctp-checkbox-label',
                'label.ctp-checkbox-label',
                '[role="checkbox"]',
            ):
                try:
                    loc = frame.locator(sel).first
                    if await loc.count() == 0:
                        continue
                    if await loc.is_visible(timeout=200):
                        await loc.click(timeout=1500, force=True)
                        clicked = True
                        await asyncio.sleep(0.5)
                        break
                except Exception:
                    continue
            # click center of challenge frame as last resort
            if interesting:
                try:
                    box = await frame.locator("body").bounding_box()
                    if box and box.get("width", 0) > 10:
                        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + min(box["height"] / 2, 40))
                        clicked = True
                        await asyncio.sleep(0.4)
                except Exception:
                    pass
    except Exception:
        pass
    return clicked


async def _cf_clearance_value(page) -> str:
    """Return the current cf_clearance cookie value for the page's URL, else ''."""
    try:
        current_url = await page_url(page)
        cookies = await page.context.cookies([current_url]) if current_url else []
        for c in cookies:
            if (c.get("name") or "").lower() == "cf_clearance":
                return str(c.get("value") or "")
    except Exception:
        pass
    return ""


async def has_cf_clearance(page) -> bool:
    """True once Cloudflare has minted cf_clearance (Turnstile passed)."""
    return bool(await _cf_clearance_value(page))


async def _cf_gate_cleared(page) -> bool:
    """True only when a Cloudflare/Turnstile gate is live AND cf_clearance exists.

    Shared headed Chrome accumulates a stale cf_clearance cookie from other hosts;
    treat it as "cleared" only while the current page actually has a CF/Turnstile
    frame (otherwise hCaptcha/Tencent modals would be misjudged as already-clear).
    """
    try:
        if not await has_cf_clearance(page):
            return False
        for frame in page.frames:
            fu = (frame.url or "").lower()
            if any(k in fu for k in ("cloudflare", "turnstile", "challenge")):
                return True
    except Exception:
        pass
    return False


async def wait_out_captcha(
    page, max_s: float | None = None, *, after_click: bool = False,
) -> str | None:
    """
    Wait for human (or auto-pass) captcha on the selected headed Chrome CDP.
    Poll until captcha no longer blocks OR success text appears.
    Return 'INTERACTIVE' if still blocked after max_s, else None.

    白鸽通道（Turnstile）：先给本机 widget ``CF_SOLVER_PASSIVE_WAIT_S`` 的自愈窗口，
    仍被挡才经打码站求 token 并回调喂入应用（成功即计费，故不放弃被动路径）。
    求解耗时不算进人工等待预算；站点拒收 token 的特征是前端重挂 widget。

    ``after_click``：点击业务按钮之后的等待。New API 系签到的验证弹窗既不挡按钮、
    文案也没有「人机验证」，``captcha_blocking`` 认不出来，这里另认「页面在等一枚
    Turnstile token」。控件是点击后才懒加载的：没渲染出来不算「试过」，等它加载完
    （上限 ``CF_SOLVER_RENDER_WAIT_S``）再交给打码站；等加载的时间不占站点超时。
    这条路只在配了同出口 ``CF_SOLVER_PROXY`` 时启用（``cf_solver.lazy_modal_enabled``）。
    """
    max_s = float(CAPTCHA_WAIT_S) if max_s is None else float(max_s)
    awaiting = ""

    async def _blocked() -> bool:
        return bool(awaiting) or await captcha_blocking(page)

    if after_click and cf_solver.lazy_modal_enabled():
        awaiting = await cf_solver.awaiting_token(page, after_click=True)
    if not await _blocked():
        return None
    initial_clearance = await _cf_clearance_value(page)
    started = time.monotonic()
    print(
        f"  captcha/人机 — 请在 Chrome({CDP_HTTP}) 完成验证，最多等 {max_s:.0f}s…",
        flush=True,
    )
    deadline = started + max_s
    render_deadline = started + max(max_s, _cfg.CF_SOLVER_RENDER_WAIT_S)
    last_click = 0.0
    last_start_click = -4.0
    last_log = -10.0
    solver_tried = False
    solved_seq = None
    render_wait = False

    def _set_render_wait(on: bool) -> None:
        """等 api.js 加载的这段时间记到打码站账上（charged_seconds），站点超时按它顺延。"""
        nonlocal render_wait
        if on == render_wait:
            return
        (cf_solver._charge_begin if on else cf_solver._charge_end)(page)
        render_wait = on

    try:
        while time.monotonic() < deadline:
            elapsed = time.monotonic() - started
            if elapsed - last_start_click >= 4.0:
                if await try_click_turnstile_start_button(page):
                    print(f"  turnstile start click @{elapsed:.0f}s", flush=True)
                    last_click = elapsed
                last_start_click = elapsed
            if elapsed - last_click >= 6.0:
                # 等 Turnstile token 的弹窗且打码站可用（尚未失败）：不点 iframe 验证控件——被动窗口一到就交给
                # 打码站，不排在点击尝试后面（挑战 iframe 跳转时那些 locator 调用会拖好几秒）。
                if awaiting and cf_solver.enabled() and not solver_tried:
                    last_click = elapsed
                else:
                    if await try_click_challenge_widgets(page):
                        print(f"  captcha widget click @{elapsed:.0f}s", flush=True)
                    last_click = elapsed
            if after_click and cf_solver.lazy_modal_enabled():
                prev_awaiting = awaiting
                awaiting = await cf_solver.awaiting_token(page, after_click=True)
                if prev_awaiting == "loading" and awaiting == "widget":
                    last_start_click = -4.0
            # cf_clearance 只清整站质询，不满足点击后显式 Turnstile 弹窗（after_click / awaiting），
            # 且页外既有的旧 cf_clearance 只有发生刷新时才算刚通关。
            cf_cleared = False
            if not awaiting and not after_click:
                cur_clearance = await _cf_clearance_value(page)
                if not initial_clearance or (cur_clearance and cur_clearance != initial_clearance):
                    cf_cleared = await _cf_gate_cleared(page)
            if not await _blocked() or cf_cleared:
                print(f"  captcha cleared after {elapsed:.0f}s", flush=True)
                # 喂过 token 时「验证码不再挡路」不等于站点接受（后端拒收时前端可能直接关
                # 弹窗报错）：裁决留给业务确认——拿到成功文本才算接受，流程以失败收场算拒收
                # （checkin_on_page 收尾统一按最终结果定）。
                if solved_seq is None:
                    await cf_solver.settle_if_pending(page, ok=True)
                return None
            try:
                text = await page_text(page, 900)
                # same strict gate as mark path — never bare 已领取/额度
                if is_valid_checkin_confirm(text):
                    print("  captcha wait: success/already text", flush=True)
                    await cf_solver.settle_if_pending(page, ok=True)
                    return None
            except Exception:
                pass
            if awaiting == "loading":
                # 弹窗出来了、api.js 还在加载：等控件渲染完再交给打码站。这段等待不算进
                # 人工等待预算（记在打码站账上，站点超时按它顺延）。
                if deadline < render_deadline:
                    print(
                        f"  cf-solver: turnstile api.js still loading — waiting for the widget "
                        f"to render (until {render_deadline - started:.0f}s)",
                        flush=True,
                    )
                deadline = max(deadline, render_deadline)
            if (
                not solver_tried
                and cf_solver.enabled()
                and elapsed >= _cfg.CF_SOLVER_PASSIVE_WAIT_S
            ):
                solve_started = started + elapsed
                outcome = await cf_solver.solve_page_turnstile(page, stage="post_click")
                solve_spent = max(0.0, time.monotonic() - solve_started)
                # 控件没渲染出来就没发起购买：不算试过，下一轮接着看（Cloudflare 慢时
                # api.js 要好几秒才加载完）。其余结果（已解 / 失败 / 被闸挡）都只来一次。
                widget_missing = (
                    isinstance(outcome, cf_solver.SolverOutcome) and outcome.widget_missing
                )
                if not widget_missing:
                    solver_tried = True
                if outcome.ok:
                    solved_seq = outcome.seq
                    # 喂入后再给应用 15s 发带 token 的请求并渲染业务确认。
                    deadline = max(deadline, time.monotonic() + 15.0)
                    await asyncio.sleep(1.0)
                    continue
                if not widget_missing and solve_spent > 0.0:
                    # 打码站失败/超时：把求解占用的耗时补回本地等待预算，让浏览器挑战控件
                    # （或按钮重试）有机会在剩余预算内跑完。
                    deadline += solve_spent
                    render_deadline += solve_spent
                    last_click = -6.0
                    last_start_click = -4.0
                    await asyncio.sleep(0.5)
                    continue
            if solved_seq is not None and await cf_solver.turnstile_re_rendered_after(page, solved_seq):
                print("  cf-solver: site rejected the solved token (widget re-rendered)", flush=True)
                await cf_solver.settle_if_pending(page, ok=False)
                return "INTERACTIVE"
            if elapsed - last_log >= 10.0:
                print(f"  waiting captcha… {elapsed:.0f}s", flush=True)
                last_log = elapsed
            _set_render_wait(awaiting == "loading")
            await asyncio.sleep(1.2)
    finally:
        _set_render_wait(False)
    still_awaiting = awaiting
    if after_click and cf_solver.lazy_modal_enabled():
        try:
            still_awaiting = await cf_solver.awaiting_token(page, after_click=True)
        except Exception:
            pass
    if await captcha_blocking(page) or still_awaiting == "widget":
        await cf_solver.settle_if_pending(page, ok=False)
        return "INTERACTIVE"
    if solved_seq is None:
        await cf_solver.settle_if_pending(page, ok=True)
    return None


def looks_logged_out(text: str) -> bool:
    """Strong signals only. Mere nav word '登录' is NOT enough (薄荷站)."""
    if not text:
        return False
    if any(k in text for k in ("退出登录", "登出", "退出", "Logout", "Sign out")):
        return False
    if any(
        k in text
        for k in (
            "使用 LinuxDO 继续",
            "使用 Linux DO",
            "使用 Linux Do",
            "使用 Linux.do",
            "Continue with Linux",
            "Linux DO 登录",
            "LinuxDO 登录",
            "Linux.do 登录",
        )
    ):
        return True
    if re.search(r"使用\s*Linux\.?\s*do\s*登录", text, re.I):
        return True
    if ("用户名或电子邮件" in text and "密码" in text) or ("Forgot password" in text):
        return True
    if re.search(
        r"(请先\s*登录|需要登录|登录后继续|登录后签到|登录您的账户|登录您的帐户|"
        r"立即登录|Sign in to|Please log in|Please sign in)",
        text,
    ):
        return True
    # "欢迎回来" alone is a logged-in dashboard greeting (suixiang/wxiai);
    # only counts as a login page when credentials are also present (47).
    if "欢迎回来" in text and re.search(r"邮箱|密码|忘记密码|用户名|手机号", text):
        return True
    if re.search(r"(^|\n)\s*登录\s*(\n|$)" , text) and "密码" in text:
        return True
    return False


def is_auth_page_url(url: str) -> bool:
    """A login route is a hard auth gate, not a missing CTA."""
    try:
        path = urlparse(url or "").path.lower().rstrip("/")
    except Exception:
        return False
    return path in {"/login", "/signin", "/sign-in", "/auth/login"}


def classify_page_block(
    text: str, url: str = "", *, now: datetime | None = None,
) -> tuple[str, str] | None:
    """Classify deterministic external blockers before generic CTA scanning."""
    page_text = (text or "").strip().lower()
    try:
        path = urlparse(url or "").path.lower().rstrip("/")
    except Exception:
        path = ""
    blob = f"{url}\n{text}".lower()
    if (
        re.search(r"^\s*(?:error\s*)?404(?:\s|$)", page_text)
        or re.search(r"\b404\s+(?:not found|page not found)\b", page_text)
        or re.search(r"page not found|页面未找到|找不到页面", page_text)
        or path == "/404"
    ):
        return "dead_url", (text or "404 page")[:120]
    if (
        re.search(r"^\s*(?:error\s*)?403(?:\s|$)", page_text)
        or re.search(
            r"forbidden|access denied|被禁止访问|地区限制|"
            r"sorry,? you have been blocked|you are unable to access",
            blob,
        )
    ):
        return "blocked", (text or "access blocked")[:120]
    if re.search(
        r"error\s*(?:code\s*)?(?:50[234]|52[124]|10\d{2})|cloudflare tunnel error|"
        r"bad gateway|service unavailable|"
        r"gateway timeout|connection timed out|web server is down|"
        r"err_(?:connection_closed|connection_refused|connection_reset|connection_timed_out|"
        r"timed_out|address_unreachable|name_not_resolved|empty_response|network_changed|"
        r"ssl_version_or_cipher_mismatch|ssl_protocol_error|cert_[a-z_]+|"
        r"http2_protocol_error|tunnel_connection_failed)|"
        r"无法访问此网站|無法連上這個網站|无法提供安全连接|無法提供安全連線|"
        r"不支援的通訊協定|不支持的协议|意外终止了连接|响应时间过长|找不到服务器\s*ip\s*地址|"
        r"this site can(?:'|’)?t be reached|this site can(?:'|’)?t provide a secure connection",
        blob,
    ):
        return "upstream_unavailable", (text or "upstream unavailable")[:120]
    # "签到阈值 $20" on a card reading 当前余额低于阈值,可以签到 is an
    # ALLOWING cue (the site explicitly says sign-up is possible) — do not
    # classify as ineligible just because the word 阈值 appears. Real
    # rejections use 无法签到/余额不足/资格不足 or 消耗满 wording.
    if "可以签到" in page_text:
        return None
    # Sites like mulink (demo.dev2.mulink.top) may render "余额不满足领取条件"
    # as subtitle/description on the quota-pool card while the check-in button
    # itself remains active/enabled and successfully grants daily quota upon clicking.
    # Do not fail-fast reject mulink on this cue; let CTA search proceed.
    if "mulink" in blob or "dev2.mulink" in blob:
        return None
    # User notification preferences in profile settings (e.g. chengmo, New-API / Next.js)
    # include "余额不足提醒", "余额低于阈值时提醒我一次", "提醒阈值 (USD)". These are alert
    # triggers, NOT check-in eligibility barriers. Strip them before evaluating eligibility.
    eligibility_blob = re.sub(
        r"余额低于阈值(?:时)?(?:提醒|通知)[^\n]*|提醒阈值[^\n]*|余额不足提醒[^\n]*",
        "",
        blob,
    )
    if re.search(
        r"(?:永久余额.{0,40}(?:实际消耗|需消耗|消耗满)|"
        r"当天.{0,40}(?:实际消耗|需消耗|消耗满)|"
        r"余额不满足领取条件|"
        r"签到.*阈值|余额.*(?:超过|高于|达到|大于|上限).*阈值|资格不足|无法签到)",
        eligibility_blob,
    ):
        return "business_ineligible", (text or "business eligibility unmet")[:160]
    # 剥离全站统计文案（如「今日已签到 0 人」「今日已签到人数：128」），
    # 避免误压掉开放窗口提示；用户自身「今日已签到」仍优先于 window_not_open。
    window_check_blob = re.sub(
        r"(?:今日|今天)已签到?\s*(?:人数\s*[:：]?\s*\d+|\d+\s*人)",
        "",
        eligibility_blob,
    )
    if not re.search(r"今日已签到|今天已签", window_check_blob):
        now_dt = now if now is not None else datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_bj = now_dt.astimezone(timezone(timedelta(hours=8)))
        for m_open in re.finditer(r"(\d{1,2}):(\d{2})\s*(?:开放|开始)签到", eligibility_blob):
            prefix = eligibility_blob[max(0, m_open.start() - 14):m_open.start()]
            tz_m = re.search(r"\b(?:utc|gmt)(?:\s*([+-]\d{1,2}))?\s*$", prefix)
            if tz_m and tz_m.group(1) not in ("+8", "+08"):
                continue
            hh, mm = int(m_open.group(1)), int(m_open.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59 and (now_bj.hour, now_bj.minute) < (hh, mm):
                return "window_not_open", (
                    f"今日签到窗口未开（北京时间 {hh:02d}:{mm:02d} 开放）"
                )
    if re.search(
        r"今日(?:的)?(?:签到)?奖励已领取?完|今日已发放（?已领完）?|"
        r"today'?s\s+(?:check-?in\s+)?rewards\s+have\s+all\s+been\s+claimed",
        blob,
    ) and not is_valid_checkin_confirm(text or ""):
        return "daily_quota_exhausted", (text or "daily quota exhausted")[:160]
    return None


def classify_navigation_error(message: str, page_url_value: str = "") -> str:
    """Classify deterministic transport failures raised before a page renders."""
    if re.search(
        r"ERR_(?:CONNECTION_CLOSED|CONNECTION_REFUSED|CONNECTION_RESET|"
        r"CONNECTION_TIMED_OUT|TIMED_OUT|ADDRESS_UNREACHABLE|NAME_NOT_RESOLVED)",
        message or "",
        re.I,
    ):
        return "upstream_unavailable"
    if "Page.goto: Timeout" in (message or ""):
        return "upstream_unavailable"
    return "error"


def classify_missing_checkin_feature(
    text: str, url: str, adapter_kind: str, explicit_reason: str = "",
) -> tuple[str, str] | None:
    """Identify a fully rendered New-API profile with no check-in feature."""
    if explicit_reason:
        return "feature_unavailable", explicit_reason
    if adapter_kind != "newapi_profile":
        return None
    try:
        path = urlparse(url or "").path.lower().rstrip("/")
    except Exception:
        return None
    blob = re.sub(r"\s+", " ", text or "").strip()
    if path not in {"/profile", "/console/personal"}:
        return None
    if re.search(r"签到|打卡|check[- ]?in|领取.*奖励", blob, re.I):
        return None
    profile_signals = sum(
        token in blob
        for token in ("当前余额", "API 密钥", "使用日志", "账户绑定", "个人资料", "钱包")
    )
    if profile_signals < 4 or not re.search(r"用户\s*(?:ID|用户 ID)|设置", blob):
        return None
    return "feature_unavailable", "loaded profile has no check-in feature"


async def is_auth_page(page, text: str = "") -> bool:
    """Detect login redirects before the generic CTA scanner runs."""
    try:
        url = await page_url(page)
    except Exception:
        url = ""
    return is_auth_page_url(url) or looks_logged_out(text)


_CHECKIN_NEGATION_RE = re.compile(
    r"(?:尚未|没有|还未|请先|未能|未)(?:今日|今天)?(?:已签到|已签|已领取|签到成功)"
    r"|(?:未签到|未领取)"
    r"|(?:not|haven'?t|hasn'?t|didn'?t)\s+checked\s+in",
    re.I,
)
_CHECKIN_EXHAUSTED_RE = re.compile(
    r"今日(?:的)?(?:签到|活动)?(?:奖励|额度|名额)?已领(?:取|发)?(?:完|满|上限)[^\n]*"
    r"|今日已签(?:到)?(?:完|满|上限)[^\n]*"
    r"|今日已发放（?已领完）?"
    r"|已领(?:取)?(?:完|满|上限)"
    r"|已签满"
    r"|Today's\s+(?:check-?in\s+)?rewards\s+have\s+all\s+been\s+claimed[^\n]*",
    re.I,
)
_BARE_LEGEND_ONLY_RE = re.compile(
    r"(?:[●•▪■□✓]\s*)?(?:(?:已签到|已领取)\s+(?:[●•▪■□]\s*)?今(?:天|日)|今(?:天|日)\s+(?:[●•▪■□✓]\s*)?(?:已签到|已领取))"
)


def _neutralize_weak_checkin_noise(text: str) -> str:
    """Scrub calendar legends, cumulative day counters, negations, and exhausted-pool
    copy before checking weak/card check-in heuristics."""
    weak_text = re.sub(
        r"签到日历[\s\S]{0,40}?(?:已签到|已领取)",
        lambda m: re.sub(r"已签到|已领取", "日历状态", m.group(0)),
        text or "",
    )
    # Calendar legend without explicit「签到日历」title: standalone legend lines
    # "已签到" / "未签到" adjacent to bare "今天"/"今日" (no reward like "+$..." on
    # that line — qingniaocoding 2026-12-17实证; real card has "今天 +$2.85").
    weak_text = re.sub(
        r"(?m)^[ \t]*(?:[●•▪■□✓]\s*)?(?:已签到|已领取)[ \t]*\n"
        r"(?:[ \t]*(?:[●•▪■□]\s*)?(?:未签到|未领取|缺签)[ \t]*\n)?"
        r"[ \t]*(?:[●•▪■□]\s*)?今(?:天|日)[ \t]*$",
        "日历状态\n今天",
        weak_text,
    )
    weak_text = re.sub(
        r"(?m)^[ \t]*(?:[●•▪■□]\s*)?今(?:天|日)[ \t]*\n"
        r"(?:[ \t]*(?:[●•▪■□]\s*)?(?:未签到|未领取|缺签)[ \t]*\n)?"
        r"[ \t]*(?:[●•▪■□✓]\s*)?(?:已签到|已领取)[ \t]*$",
        "今天\n日历状态",
        weak_text,
    )
    weak_text = _CHECKIN_NEGATION_RE.sub("未签状态", weak_text)
    weak_text = _CHECKIN_EXHAUSTED_RE.sub("奖池已领完", weak_text)
    weak_text = re.sub(r"(?:累计|本月|连续|总共|共)?已签到\s*\d+\s*(?:天|次)", "签到统计", weak_text)
    return weak_text


def is_valid_checkin_confirm(text: str) -> bool:
    """True only with explicit check-in feedback (not calendar history alone).

    Redline: bare 「签到」 CTA text is NOT success. 「今天 +¥」 alone is NOT
    success either — must pair with done-state (已签到/已领取/…), never with
    the mere word 「签到」 (every New-API page has 每日签到/立即签到).
    """
    t = text or ""
    if not t:
        return False
    for pat in STRONG_SUCCESS_PATTERNS:
        if re.search(pat, t, re.I):
            return True
    # Neutralize legends, negations, exhausted-pool notices, and cumulative day
    # counters BEFORE ANY weak/card heuristic runs (including money_today / money_jr).
    weak_text = _neutralize_weak_checkin_noise(t)
    # 7x-style after check-in: 「已签到」+「今天 +¥20」(may be multi-line)
    # MUST require 已签到/已领取/今日已签… — never bare 「签到」 or short 「已签」
    # (「已签」 matches 已签名 etc.; false positive on non-checkin copy).
    money_today = re.search(r"今天\s*\+\s*[¥￥$]?\s*[\d.]+", weak_text)
    money_jr = re.search(r"今日\s*\+\s*[¥￥$]?\s*[\d.]+", weak_text)
    done_for_money = bool(
        re.search(
            r"已签到(?!\s*\d+\s*(?:天|次))(?!日期)"
            r"|已领取(?!\s*(?:完|上限|满|空|\d+\s*(?:天|次|个)))"
            r"|今日已签|今天已签",
            weak_text,
        )
    )
    if (money_today or money_jr) and done_for_money:
        return True
    if any(k in weak_text for k in WEAK_NEED_TODAY):
        if re.search(r"今日|今天|today", weak_text, re.I):
            if re.search(
                r"今日已签(?!到?\s*(?:上限|满|完))|今天已签(?!到?\s*(?:上限|满|完))"
                r"|今日签到成功|今天签到成功|今日已领取(?!完|上限|满|空)",
                weak_text,
            ):
                return True
            # same-line nearby
            if re.search(
                r"今日[^\n]{0,20}(已签到|已领取)|今天[^\n]{0,20}(已签到|已领取)",
                weak_text,
            ):
                return True
            if re.search(r"(已签到|已领取)[^\n]{0,20}(今日|今天)", weak_text):
                return True
            # multi-line: 已签到 ... 今天 (within short window). 同月统计句
            # 「已签到 N 天」绝不与下方的「今天(还)未签到」跨行拼成假已签到
            # (yeelo 2026-08-26: 已签到 4 天 + 今天还未签到 → 被误判 today+weak,
            # 实际按钮没点)。若「已签到」后紧跟 N 天/N 次统计,禁止跨行拼「今天」。
            # zerocat 2026-10-27 改版:日历常驻说明「点选已签到日期，查看奖励」与
            # 日历「今天」格跨行拼合同样假阳性(未签页恒真),排除「已签到日期」。
            if re.search(
                r"已签到(?!\s*\d+\s*(?:天|次))(?!日期)(?:[\s\S]{0,40}?(?:今天|今日))"
                r"|(?:今天|今日)[\s\S]{0,40}?已签到(?!\s*\d+\s*(?:天|次))(?!日期)",
                weak_text,
            ):
                return True
            if re.search(
                r"已领取(?!\s*(?:完|\d+\s*(?:天|次|个)))(?:[\s\S]{0,40}?(?:今天|今日))"
                r"|(?:今天|今日)[\s\S]{0,40}?已领取(?!\s*(?:完|\d+\s*(?:天|次|个)))",
                weak_text,
            ):
                return True
    return False


def has_success_text(text: str) -> bool:
    """Back-compat alias → strict confirm."""
    return is_valid_checkin_confirm(text)


def confirm_signal(text: str) -> str:
    """Return matched confirm snippet for logs, or empty."""
    t = text or ""
    for pat in STRONG_SUCCESS_PATTERNS:
        m = re.search(pat, t, re.I)
        if m:
            return m.group(0)
    if is_valid_checkin_confirm(t):
        return "today+weak"
    return ""


def confirm_signal_line(text: str, sig: str) -> str:
    """Return the rendered line that produced `sig`, falling back to sig.

    Toasts like 「签到成功，获得 $0.106」 carry the reward amount on the same
    rendered line as the confirm signal; keeping only the matched snippet drops
    the amount before _enrich_result_balance can parse it into reward_text.
    When the confirm word repeats across lines (calendar legend / flipped
    button vs toast), prefer the line whose text also parses into a reward.
    """
    if not sig or sig == "today+weak":
        return sig
    lines = [ln.strip() for ln in (text or "").splitlines() if sig in ln]
    if not lines:
        return sig
    for ln in lines:
        if _extract_reward_from_text(ln):
            return ln[:160]
    return lines[0][:160]


def reward_context_summary(text: str, summary_line: str) -> str:
    """Append a reward-bearing line when the confirm line lacks one.

    Closes the timing window where sig resolved from the flipped button line
    (「今日已签到」 is matched first in STRONG_SUCCESS_PATTERNS) while the
    reward toast (「签到成功，获得 $0.106」, ~2.8s lifetime) still sat on
    another line of the merged text. Output stays within dom_confirmation's
    160-char cap; cumulative-total lines (「累计获得 $X」) never parse as a
    reward, so they are never appended.
    """
    if _extract_reward_from_text(summary_line):
        return summary_line
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln or ln == summary_line:
            continue
        reward_line = ln[:80]
        if _extract_reward_from_text(reward_line):
            base = summary_line[:78] if len(summary_line) + 1 + len(reward_line) > 160 else summary_line
            return f"{base}\n{reward_line}"
    return summary_line


def dom_confirmation(summary: str, *, done_state: bool = False) -> ConfirmationEvidence:
    return ConfirmationEvidence(
        kind="dom_done_state" if done_state else "dom_strong",
        source="dom_live",
        summary=(summary or "dom-confirm")[:160],
        observed_at=datetime.now().isoformat(timespec="seconds"),
        checked_in_today=True,
    )


class CheckinResponseWatcher:
    """捕获页面自身发出的签到 API 响应(2026-12-14)。

    背景:标准 New API fork 的会话 token 只在 SPA 内存(页外 fetch /api/user/self
    401、localStorage 无 token),no_confirm 定罪前无法用自补请求做服务端核对。
    改为点击前挂 page.on("response") 监听,捕获 SPA 自己带鉴权发出的
    /api/user/checkin(及月历变体)响应体 —— 站点自己的响应是权威服务端证据。

    用法: watcher = await arm_checkin_response_watcher(page);…点击+确认轮询;
    结尾 verdict = checkin_response_verdict(watcher) → 非 None 即以 network_response
    证据改判 OK(只认 HTTP 2xx 且 success/checked_in_today=true,点击本身不定罪)。
    """

    # 命中即记录的签到端点(路径含即算;POST 为主,GET 月历也认 —— GET 返回的
    # checked_in_today 同样是服务端落账事实)
    PATH_RE = re.compile(r"/api/user/checkin", re.I)

    def __init__(self) -> None:
        self.records: list[dict] = []

    def _on_response(self, response) -> None:
        try:
            url = response.url or ""
            if not self.PATH_RE.search(urlparse(url).path or ""):
                return
            req = response.request
            self.records.append({
                "url": url[:160],
                "method": (req.method or "").upper(),
                "status": response.status,
                "body": None,
                "done": False,
            })
            rec = self.records[-1]

            async def _fill(rec=rec, response=response):
                try:
                    rec["body"] = await response.json()
                except Exception:
                    try:
                        rec["body"] = (await response.text())[:200]
                    except Exception:
                        rec["body"] = None
                rec["done"] = True

            asyncio.ensure_future(_fill())
        except Exception:
            pass

    def _parse(self, body, method: str = "") -> dict | None:
        if not isinstance(body, dict):
            return None
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        # New API 月历变体: data.stats / data 本身承载 checked_in_today
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else data
        checked = data.get("checked_in_today")
        if checked is None:
            checked = stats.get("checked_in_today")
        if checked is None:
            checked = body.get("checked_in_today")
        quota = data.get("quota_awarded", data.get("quota_awarded_display"))
        m = (method or "").upper()
        if m == "GET":
            # 只读 GET 查询的信封 success:true 只代表查询成功，必须 checked_in_today===true
            confirmed = checked is True
        else:
            confirmed = (checked is not False) and (body.get("success") is True or checked is True)
        return {
            "success": confirmed,
            "checked": checked,
            "quota": quota,
            "message": str(body.get("message") or "")[:80],
        }

    def verdict(self) -> dict | None:
        """返回第一条可定罪记录的摘要;无可定罪记录返回 None。"""
        for rec in self.records:
            if not rec["done"]:
                continue
            parsed = self._parse(rec["body"], method=rec["method"])
            if parsed and parsed["success"] and 200 <= rec["status"] < 300:
                parsed["method"] = rec["method"]
                parsed["status"] = rec["status"]
                return parsed
        return None

    _BALANCE_CAP_RE = re.compile(
        r"余额超过.*(?:不能|无法)签到|签到后余额最多|余额已满.*(?:不能|无法|先用掉)|先用掉一些再来签到",
        re.I,
    )
    _BUSINESS_INELIGIBLE_RE = re.compile(
        r"已用完.{0,12}累计.{0,12}免费签到|免费签到机会.*(?:充值|兑换)|充值或兑换.*可继续签到",
        re.I,
    )

    def _match_non_error_refusal(self, pattern: re.Pattern[str]) -> dict | None:
        for rec in self.records:
            if not rec["done"] or (rec.get("method") or "").upper() == "GET":
                continue
            status = rec.get("status")
            if isinstance(status, bool) or not isinstance(status, int) or not (200 <= status < 300 or status in (400, 403)):
                continue
            body = rec.get("body")
            if not isinstance(body, dict) or body.get("success") is True:
                continue
            msg = str(body.get("message") or "").strip()
            if msg and pattern.search(msg):
                return {
                    "method": rec["method"],
                    "status": status,
                    "message": msg[:120],
                }
        return None

    def balance_cap_verdict(self) -> dict | None:
        """识别服务端因账户余额达到上限拒绝签到的业务提示(归 pending/not_due,非故障)。"""
        return self._match_non_error_refusal(self._BALANCE_CAP_RE)

    def business_ineligible_verdict(self) -> dict | None:
        """识别服务端因免费签到次数耗尽/需充值兑换拒绝签到的业务提示(归 pending/business_ineligible)。"""
        return self._match_non_error_refusal(self._BUSINESS_INELIGIBLE_RE)


async def arm_checkin_response_watcher(page) -> CheckinResponseWatcher:
    watcher = CheckinResponseWatcher()
    try:
        page.on("response", watcher._on_response)
    except Exception:
        pass
    return watcher


def disarm_checkin_response_watcher(page, watcher) -> None:
    try:
        page.remove_listener("response", watcher._on_response)
    except Exception:
        pass


def checkin_response_verdict(watcher) -> dict | None:
    """核对捕获记录;可定罪返回摘要 dict,否则 None。异常吞掉(核对失败不得改判)。"""
    try:
        return watcher.verdict()
    except Exception:
        return None


def checkin_balance_cap_verdict(watcher) -> dict | None:
    """识别账户余额封顶拒签响应(如 bitwiseplus >¥18 上限),归 pending/not_due。"""
    try:
        return watcher.balance_cap_verdict()
    except Exception:
        return None


def checkin_business_ineligible_verdict(watcher) -> dict | None:
    """识别免费签到机会耗尽/需充值兑换拒签响应(如 tokenrouter),归 pending/business_ineligible。"""
    try:
        return watcher.business_ineligible_verdict()
    except Exception:
        return None


async def click_first_visible(page, selectors: list[str], timeout_each: int = 800) -> str | None:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout_each):
                await loc.click(timeout=3000, force=True)
                return sel
        except Exception:
            continue
    return None


async def fill_first_visible(
    page, selectors: list[str], value: str, timeout_each: int = 800
) -> str | None:
    """Fill `value` into the first visible input matching `selectors`. Mirrors
    click_first_visible's skeleton. Returns the matched selector or None."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout_each):
                await loc.fill(value, timeout=3000)
                return sel
        except Exception:
            continue
    return None


def is_sign_cta_text(text: str) -> bool:
    """Return whether a node label denotes an actionable check-in CTA.

    The generic scanner only sees text and attributes, so it must be stricter
    than site-specific selectors: bare section/tab labels such as 「每日签到」
    and 「今日」 are not sufficient actions.
    """
    t = (text or "").strip()
    if not t:
        return False
    # DONE state — never click as sign CTA (Playwright has-text("签到") matches 已签到;
    # bare "打卡" regex also matches "打卡成功"/"已打卡"). Cover both families.
    if re.fullmatch(
        r"已签到|今日已签到|今天已签到|已领取|今日已领取|"
        r"已打卡|今日已打卡|今天已打卡|打卡成功|签到成功",
        t,
    ):
        return False
    if t.startswith(("已签到", "已打卡", "打卡成功", "签到成功")) or "今天 +" in t or "今日 +" in t:
        if "立即签到" not in t and "立即打卡" not in t:
            return False
    # Metadata/navigation links are never actions, including labels prefixed
    # with action words such as「立即签到记录」or「签到领取说明」.
    if re.search(
        r"规则|说明|记录|历史|排行|帮助|教程|指南|统计|设置|提醒|开关|管理|活动|配置|通知",
        t,
    ):
        return False
    # Explicit action labels only. Bare daily/check-in section titles are
    # accepted only when a control also carries a reward/action signal.
    if t in (
        "立即签到", "签到", "今日签到", "签到领取奖励",
        "立即打卡", "今日打卡", "每日打卡", "打卡",
        "开始转动", "立即转动", "开始签到",
        "Check in", "Check-in", "Checkin", "领取 Codex 权益",
    ):
        return True
    if t.startswith(("立即签到", "签到领取", "立即打卡", "今日打卡", "每日打卡", "开始转动", "立即转动", "开始签到")):
        return True
    if re.fullmatch(
        r"(?:每日\s*)?(?:签到|打卡)\s*[+＋]\s*\d+(?:\.\d+)?(?:\s*(?:积分|点|元|GB|MB))?",
        t,
        re.I,
    ):
        return True
    if "每日签到" in t and "立即签到" not in t:
        return False
    # "今日" alone is commonly a calendar tab; only allow it with sign/clock-in copy.
    if "今日" in t and "签到" not in t and "打卡" not in t:
        return False
    if "已签" in t or "已领取" in t:
        return False

    # Some sites put the action word at the end of a decorated label
    # (lucky0625「摘一片四叶草 · 签到」). A trailing 签到/打卡 token therefore
    # also counts as an explicit action phrase — but 每日签到/如何签到 must
    # still go the way of "bare daily section label = not a CTA" above.
    if not re.match(r"^\s*(?:每日|如何|怎样|怎么|攻略)\s*签到", t) and re.search(
        r"(?:·|:|：|>|»|→|—|/|\s)\s*(?:签到|打卡)\s*$", t
    ):
        return True
    # The remaining labels need an explicit action phrase, not a bare keyword.
    return bool(
        re.search(
            r"立即\s*(签到|打卡|转动)|开始\s*(签到|转动)|今日\s*(签到|打卡)|每日\s*打卡|"
            r"去\s*签到|点击\s*签到|签到\s*(领取|奖励)|转动\s*(领取|奖励)|"
            r"(?:每日\s*)?(?:签到|打卡)\s*[+＋]\s*\d+(?:\.\d+)?|"
            r"check[- ]?in|打卡",
            t,
            re.I,
        )
    )


SIGN_METADATA_RE = re.compile(
    r"规则|说明|记录|历史|排行|帮助|教程|指南|统计|任务|明细|日志|公告|"
    r"设置|提醒|开关|管理|活动|配置|通知"
)


SIGN_ACTION_CONTEXT_RE = re.compile(r"签到|打卡|领取|转动|check[- ]?in", re.I)


SIGN_REWARD_CONTEXT_RE = re.compile(
    r"奖励|积分|余额|金币|额度|赠送|福利|\d+(?:\.\d+)?\s*(?:GB|MB|点|元)",
    re.I,
)


def score_generic_sign_candidate(candidate: dict[str, Any]) -> tuple[int, str]:
    """Score generic controls while keeping ambiguous daily copy constrained."""
    label = re.sub(r"\s+", " ", str(candidate.get("label") or "")).strip()
    context = re.sub(r"\s+", " ", str(candidate.get("context") or "")).strip()
    if not label or len(label) > 100:
        return 0, "empty_or_long"
    if SIGN_METADATA_RE.search(label):
        return 0, "metadata"
    if re.search(
        r"已签到|今日已签到|今天已签到|已领取|今日已领取|"
        r"已打卡|今日已打卡|今天已打卡|打卡成功|签到成功",
        label,
    ):
        return 0, "done"
    role = str(candidate.get("role") or "").lower()
    tag = str(candidate.get("tag") or "").lower()
    input_type = str(candidate.get("type") or "").lower()
    if (
        candidate.get("disabled")
        or role in {"tab", "menuitem", "navigation"}
    ):
        return 0, "non_action_region"
    button_like = bool(
        tag == "button"
        or tag == "a"
        or tag == "input" and input_type in {"button", "submit"}
        or role == "button"
        or candidate.get("onclick")
        or candidate.get("data_action")
        or candidate.get("pointer")
        or candidate.get("tabbable")
    )
    if candidate.get("in_nav") and not is_clear_sign_cta(label):
        return 0, "navigation"
    if is_sign_cta_text(label):
        return (320, "strong") if button_like else (0, "strong_not_button")
    normalized = re.sub(r"[：:›>»→\s]+$", "", label)
    if normalized in {"每日签到", "每日打卡", "每日领取", "今日领取"}:
        has_business_context = bool(
            SIGN_ACTION_CONTEXT_RE.search(context)
            and (SIGN_REWARD_CONTEXT_RE.search(context) or re.search(r"待签到|未签到|可签到|今日状态", context))
            and not SIGN_METADATA_RE.search(context)
        )
        if button_like and has_business_context:
            return 220, "daily_sign"
        # A real interactive control whose label is the bare daily phrase is still
        # an actionable CTA even when no usable business context survived — e.g.
        # test.mlgb7.com renders the check-in as <button class="ui-btn-primary">
        # 每日签到</button> with the points-history list flooding every ancestor
        # with metadata words. The selector phase (is_sign_cta_text) stays strict,
        # so only the generic fallback — which has full tag/role facts — trusts the
        # semantics. But require an *explicit* button (native tag, role=button, or
        # a real handler): a mere cursor:pointer div can be a styled section title,
        # so pointer/tabbable alone must NOT clear this bar. Score below
        # daily_sign(220)/fuzzy_sign(200) so a real contextual CTA always wins.
        explicit_button = bool(
            tag == "button"
            or tag == "a"
            or tag == "input" and input_type in {"button", "submit"}
            or role == "button"
            or candidate.get("onclick")
            or candidate.get("data_action")
        )
        if explicit_button:
            return 180, "daily_button"
        return 0, "daily_without_context"
    if normalized in {"开始转动", "立即转动", "开始签到"}:
        has_business_context = bool(
            SIGN_ACTION_CONTEXT_RE.search(context)
            and (SIGN_REWARD_CONTEXT_RE.search(context) or re.search(r"待签到|未签到|可签到|今日状态", context))
            and not SIGN_METADATA_RE.search(context)
        )
        return (220, "action_context") if button_like and has_business_context else (0, "action_without_context")
    if re.fullmatch(
        r"(?:领取\s*)?(?:今日|每日)\s*\d+(?:\.\d+)?\s*(?:GB|MB|积分|点|元|额度|金币)",
        normalized,
        re.I,
    ):
        return (210, "daily_reward") if button_like else (0, "reward_not_button")
    if normalized in {"每日", "今日"}:
        # Bare 「今日」/「每日」 are most often calendar tabs, not actions, so
        # require action + reward context (e.g. 「签到可领取 20 积分」) and score
        # below fuzzy_sign(200) so a real CTA always wins on a mixed page.
        if (
            button_like
            and SIGN_ACTION_CONTEXT_RE.search(context)
            and SIGN_REWARD_CONTEXT_RE.search(context)
            and not SIGN_METADATA_RE.search(context)
        ):
            return 160, "daily_context"
        return 0, "daily_without_context"
    if re.fullmatch(
        r"(?:(?:开始|去|点击|前往|马上|现在)\s*)?(?:签到|打卡)(?:\s*一下)?|check[- ]?in",
        normalized,
        re.I,
    ):
        return (200, "fuzzy_sign") if button_like else (0, "fuzzy_not_button")
    if re.fullmatch(r"(?:每日|今日)(?:福利|奖励|领取|赠送)?", normalized):
        if (
            button_like
            and SIGN_ACTION_CONTEXT_RE.search(context)
            and SIGN_REWARD_CONTEXT_RE.search(context)
            and not SIGN_METADATA_RE.search(context)
        ):
            return 150, "fuzzy_daily_context"
        return 0, "fuzzy_daily_without_context"
    return 0, "not_sign_copy"


SIGN_REWARD_NUMBER_RE = re.compile(
    r"(?:签到|每日签到|打卡|今日打卡|领取|转动|check[\s-]?in)"
    r"[^：:\d\n]{0,20}?[+＋]\s*\d+(?:\.\d+)?",
    re.I,
)


def is_clear_sign_cta(label: str) -> bool:
    """True for an unambiguous sign CTA even when it sits inside a nav region.

    ``in_nav`` guards reject most header/menu links, but a control whose label
    carries an explicit reward amount (``签到 +100~200``) is a real action, not
    navigation copy — e.g. pipiwang's ``<button#checkinBtn>签到 +100~200``,
    which lives inside ``header.topbar``. Bare nav entries (签到 / 每日签到 in a
    menu) carry no reward number, so they still fall to the navigation filter.
    """
    if not label:
        return False
    norm = re.sub(r"\s+", " ", str(label)).strip()
    if SIGN_METADATA_RE.search(norm):
        return False
    if re.search(r"已签到|今日已签到|今天已签到|已打卡|今日已打卡|已领取", norm):
        return False
    if not SIGN_REWARD_NUMBER_RE.search(norm):
        return False
    return True


async def first_visible(
    page,
    selectors: list[str],
    timeout_each: int = 800,
    *,
    sign_cta_only: bool = False,
    trusted_sign: bool = False,
    reset_scan_state: bool = True,
):
    """Return the first visible selector match.

    ``sign_cta_only`` is deliberately opt-in: LinuxDO, OAuth and the 薄荷
    spin step have their own semantics and must not be filtered as sign CTAs.

    THREAD/CONCURRENCY CONTRACT: ``first_visible._done_signal`` and
    ``first_visible._skip_logs`` are function-level scan state shared across
    calls. This is safe ONLY because the batch runs sites strictly sequentially
    (``for adapter in pending`` in run(), no ``asyncio.gather`` across sites)
    and ``reset_scan_state=True`` (default) re-initializes at each scan start.
    Do NOT call first_visible concurrently (e.g. scanning two selectors in
    parallel within one page) — the shared state would cross-contaminate.
    If concurrent scanning is ever needed, move this state into a per-scan
    object passed explicitly.
    """
    if reset_scan_state:
        first_visible._skip_logs = 0  # type: ignore[attr-defined]
        first_visible._done_signal = ""  # type: ignore[attr-defined]
    for sel in selectors:
        try:
            loc = page.locator(sel)
            n = await loc.count()
            limit = min(max(n, 0), 10)
            for i in range(limit if limit else 1):
                item = loc.nth(i) if limit else loc.first
                try:
                    if not await item.is_visible(timeout=timeout_each if i == 0 else 250):
                        continue
                except Exception:
                    continue
                try:
                    label = (await item.inner_text(timeout=500) or "").strip()
                except Exception:
                    label = ""
                if sign_cta_only:
                    try:
                        disabled = bool(await item.is_disabled())
                    except Exception:
                        disabled = False
                    if trusted_sign:
                        # Hand-curated site selectors (试试手气 etc.) bypass the
                        # phrase classifier, but a done-state match must still
                        # short-circuit to ALREADY instead of being clicked.
                        dsig = done_button_signal(label, disabled)
                        if dsig:
                            if not getattr(first_visible, "_done_signal", ""):
                                first_visible._done_signal = dsig  # type: ignore[attr-defined]
                            continue
                    elif not is_sign_cta_text(label):
                        dsig = done_button_signal(label, disabled)
                        if dsig and not getattr(first_visible, "_done_signal", ""):
                            first_visible._done_signal = dsig  # type: ignore[attr-defined]
                        n = getattr(first_visible, "_skip_logs", 0)
                        if n < 1:
                            print(f"  skip non-CTA sign node: {label[:40]!r}", flush=True)
                            first_visible._skip_logs = n + 1  # type: ignore[attr-defined]
                        continue
                    try:
                        node_meta = await item.evaluate(
                            """(el) => ({
                              tag: el.tagName.toLowerCase(),
                              in_nav: !!el.closest('nav, header, [role="navigation"], '
                                + '[role="tablist"], [class*="nav"], '
                                + '[class*="menu"], [class*="tabs"]'),
                              explicit_action: !!el.onclick || el.hasAttribute('onclick')
                                || el.hasAttribute('data-action') || el.hasAttribute('data-click')
                            })"""
                        )
                    except Exception:
                        node_meta = {}
                    # Trusted hand-curated selectors bypass the nav heuristic —
                    # the site's CTA genuinely lives inside a [class*="nav"] /
                    # layout region (e.g. ddcat「签到 +0.5」in the points panel).
                    # An explicit-reward CTA (``签到 +100~200``, pipiwang) is also
                    # a real action even inside a header/menu; only bare nav
                    # links (no reward number) are rejected.
                    is_action_btn = node_meta.get("tag") == "button" and label.strip() in (
                        "今日签到", "立即签到", "立即打卡", "今日打卡", "每日打卡"
                    )
                    if (
                        not trusted_sign
                        and node_meta.get("in_nav")
                        and not is_clear_sign_cta(label)
                        and not is_action_btn
                    ):
                        n = getattr(first_visible, "_skip_logs", 0)
                        if n < 1:
                            print(f"  skip navigation sign node: {label[:40]!r}", flush=True)
                            first_visible._skip_logs = n + 1  # type: ignore[attr-defined]
                        continue
                return item, sel
        except Exception:
            continue
    return None, None


async def generic_sign_cta(page):
    """Rank visible interactive check-in controls on nonstandard pages."""
    primary_selector = (
        "button, a, input[type='button'], input[type='submit'], [role='button'], "
        "[role='link'], [onclick], [data-action], [data-click], "
        "[tabindex]:not([tabindex='-1']), [class*='btn'], [class*='button'], "
        "[class*='clickable'], [class*='cursor-pointer'], [style*='cursor: pointer'], "
        "[style*='cursor:pointer']"
    )

    async def inspect(item):
        return await item.evaluate(
            """(el) => {
              const label = [el.innerText, el.getAttribute('aria-label'),
                el.getAttribute('title'), el.getAttribute('value'),
                el.getAttribute('data-testid')].filter(Boolean).join(' ').trim();
              let scope = el;
              let context = '';
              for (let depth = 0; scope && depth < 5; depth += 1, scope = scope.parentElement) {
                const text = (scope.innerText || '').trim().slice(0, 500);
                if (/签到|打卡|领取|奖励|积分|余额|金币|额度|赠送|福利|转动|check[- ]?in/i.test(text)) {
                  context = text;
                  break;
                }
                if (!context && text.length <= 500) context = text;
              }
              const style = getComputedStyle(el);
              let scanId = el.getAttribute('data-generic-sign-scan') || '';
              if (!scanId) {
                scanId = `generic-sign-${Date.now()}-${Math.random().toString(36).slice(2)}`;
                el.setAttribute('data-generic-sign-scan', scanId);
              }
              return {
                label, context, scan_id: scanId, tag: el.tagName.toLowerCase(),
                role: el.getAttribute('role') || '', type: el.getAttribute('type') || '',
                onclick: !!el.onclick || el.hasAttribute('onclick'),
                data_action: !!(el.getAttribute('data-action') || el.getAttribute('data-click')),
                pointer: style.cursor === 'pointer',
                tabbable: el.hasAttribute('tabindex')
                  && Number(el.getAttribute('tabindex')) >= 0,
                disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
                in_nav: !!el.closest('nav, header, [role="navigation"], [role="tablist"], '
                  + '[class*="nav"], [class*="menu"], [class*="tabs"]')
              };
            }"""
        )

    candidates: list[tuple[int, int, Any, str, str]] = []
    rejected: list[str] = []
    seen_handles: set[str] = set()
    order = 0

    async def collect(loc, limit: int) -> None:
        nonlocal order
        try:
            count = min(await loc.count(), limit)
        except Exception:
            return
        for i in range(count):
            item = loc.nth(i)
            try:
                if not await item.is_visible(timeout=120):
                    continue
                try:
                    if await item.is_disabled():
                        continue
                except Exception:
                    pass
                candidate = await inspect(item)
                handle = str(candidate.get("scan_id") or "")
                if handle and handle in seen_handles:
                    continue
                if handle:
                    seen_handles.add(handle)
                score, kind = score_generic_sign_candidate(candidate)
                if score <= 0:
                    label = str(candidate.get("label") or "").strip()
                    if label and re.search(r"签到|打卡|每日|今日|领取|转动|check", label, re.I):
                        rejected.append(f"{kind}:{label[:24]}")
                    continue
                label = str(candidate.get("label") or "").strip()
                candidates.append((score, -order, item, label, kind))
                order += 1
            except Exception:
                continue

    # Phase 1: native and attribute-backed controls. Static copy never consumes
    # the fallback budget, so a real control cannot be starved by page prose.
    await collect(page.locator(primary_selector), 240)

    # Phase 2: framework controls whose click handler is represented only by
    # computed cursor style. Filter in the browser before creating locators.
    try:
        custom_ids = await page.locator("div, span").evaluate_all(
            """(els) => {
              let n = 0;
              const out = [];
              for (const el of els) {
                if (out.length >= 160) break;
                const text = (el.innerText || '').trim();
                if (!text || text.length > 100
                    || !/签到|打卡|每日|今日|领取|转动|check[- ]?in/i.test(text)) continue;
                const style = getComputedStyle(el);
                const interactive = style.cursor === 'pointer' || !!el.onclick
                  || el.hasAttribute('onclick') || el.hasAttribute('data-action')
                  || el.hasAttribute('data-click')
                  || (el.hasAttribute('tabindex') && Number(el.getAttribute('tabindex')) >= 0)
                  || el.getAttribute('role') === 'button';
                if (!interactive) continue;
                const existing = el.getAttribute('data-generic-sign-scan');
                const id = existing || `generic-sign-${Date.now()}-${n++}`;
                if (!existing) el.setAttribute('data-generic-sign-scan', id);
                out.push(id);
              }
              return out;
            }"""
        )
        for scan_id in custom_ids or []:
            if scan_id in seen_handles:
                continue
            loc = page.locator(f'[data-generic-sign-scan="{scan_id}"]')
            try:
                raw = await inspect(loc)
                raw["scan_id"] = scan_id
                seen_handles.add(scan_id)
                score, kind = score_generic_sign_candidate(raw)
                if score > 0:
                    label = str(raw.get("label") or "").strip()
                    candidates.append((score, -order, loc, label, kind))
                    order += 1
                else:
                    label = str(raw.get("label") or "").strip()
                    if label and re.search(r"签到|打卡|每日|今日|领取|转动|check", label, re.I):
                        rejected.append(f"{kind}:{label[:24]}")
            except Exception:
                continue
    except Exception:
        pass

    if candidates:
        score, neg_index, item, label, kind = max(
            candidates, key=lambda row: (row[0], row[1])
        )
        return item, f"generic:{-neg_index}:{kind}:{score}:{label[:40]}"
    if rejected and not getattr(generic_sign_cta, "_reject_logged", False):
        print("  generic sign rejects: " + " | ".join(rejected[:5]), flush=True)
        generic_sign_cta._reject_logged = True  # type: ignore[attr-defined]
    return None, None


async def wait_for_any_visible(
    page,
    selectors: list[str],
    total_s: float,
    *,
    allow_generic_sign_cta: bool = False,
    trusted_sign: bool = False,
) -> tuple | tuple[None, None]:
    """Poll for the caller's selectors without crossing workflow boundaries.

    Generic check-in discovery is opt-in and must only run while seeking a
    check-in CTA. SSO and site-specific subflows use their exact selectors.
    """
    deadline = time.monotonic() + total_s
    saw_done = ""
    extended_for_loading = False
    # Reset once per wait, not once per poll: preserve done signals and keep
    # repeated non-CTA labels from flooding the cron log.
    first_visible._skip_logs = 0  # type: ignore[attr-defined]
    first_visible._done_signal = ""  # type: ignore[attr-defined]
    generic_sign_cta._reject_logged = False  # type: ignore[attr-defined]
    while True:
        if allow_generic_sign_cta:
            try:
                if await page.locator('[role="dialog"], [data-slot="dialog-content"], .semi-modal').count() > 0:
                    from checkin_runner.dom_helpers import dismiss_obstructing_dialogs
                    await dismiss_obstructing_dialogs(page, stage="poll_cta")
            except Exception:
                pass
        loc, sel = await first_visible(
            page,
            selectors,
            timeout_each=350,
            sign_cta_only=allow_generic_sign_cta,
            trusted_sign=trusted_sign,
            reset_scan_state=False,
        )
        if loc is not None:
            return loc, sel
        if allow_generic_sign_cta:
            # Selector packs are intentionally conservative. If a site uses a
            # custom interactive element, scan safe controls by CTA attributes.
            generic, gsel = await generic_sign_cta(page)
            if generic is not None:
                print(f"  generic sign CTA: {gsel}", flush=True)
                return generic, gsel
            dsig = getattr(first_visible, "_done_signal", "") or ""
            if dsig:
                saw_done = dsig
        try:
            cur_text = await page_text(page, 600)
            if is_cloudflare(await page_url(page), cur_text[:400]):
                return None, "CLOUDFLARE"
        except Exception:
            cur_text = ""
        now = time.monotonic()
        if now >= deadline:
            if (
                allow_generic_sign_cta
                and not saw_done
                and not extended_for_loading
                and "正在加载签到状态" in cur_text
            ):
                # New-API /console/personal shows「正在加载签到状态...」while /api/user/checkin?month=
                # is still fetching; grant one bounded extension instead of failing at SIGN_WAIT_S.
                extended_for_loading = True
                deadline = now + min(14.0, max(float(total_s), 10.0))
                await asyncio.sleep(0.6)
                continue
            break
        if extended_for_loading and "正在加载签到状态" not in cur_text:
            # Loading banner vanished cleanly on this poll; allow one final immediate scan on next
            # iteration only if deadline still allows, otherwise exit naturally.
            extended_for_loading = False
            deadline = min(deadline, now + 0.8)
        await asyncio.sleep(0.6)
    if saw_done:
        return None, f"DONE:{saw_done}"
    return None, None


# SPA 404 strings emitted by New-API frontends when the requested path is a
# client-only route that the server doesn't recognise for a not-yet-authed
# session (e.g. grok-heavy /console/personal).  The page renders a 404
# shell — no CTA, no login-form text either — so looks_logged_out() returns
# False and the runner wrongly tags no_button.  These tokens distinguish
# that auth-gated empty state from a genuine "no check-in feature" page.
AUTH_GATED_404_TOKENS = (
    "糟糕！页面未找到",
    "页面不存在",
    "404 Not Found",
    "Page Not Found",
    "页面似乎",
    "已被移除",
    "返回主页",
)


def is_auth_gated_empty(text: str) -> bool:
    """True when the body is a 404 shell with none of the signed-in chrome.

    Used as a last-resort gate before no_button: an empty 404 on a known
    console/*personal route usually means the SPA needs an authed session to
    render the route at all (the server returns 404 for guests).  Treating
    it as auth_gated lets the runner retry via SSO instead of misreporting
    no_button.  Not a logged-in page (no 退出/Login form), yet also not a
    real dashboard (no 控制台/概览/Toggle Sidebar chrome).
    """
    t = (text or "").strip()
    if not t:
        return True
    if not looks_logged_out(t):
        # logged-in dashboard chrome — not an auth-gated empty page
        if any(k in t for k in ("Toggle Sidebar", "控制台", "概览", "数据看板", "个人资料")):
            return False
        # 404 shell tokens with no signed-in chrome → likely auth-gated empty
        if any(tok in t for tok in AUTH_GATED_404_TOKENS):
            return True
    return False


def done_button_signal(lab: str, disabled: bool = False) -> str:
    """
    Strict done-state from a single button label.
    - 今日已签到: OK
    - bare 已签到/已领取: only if disabled
    - multi-line card with 已签到 + 今天/今日: OK (unless bare calendar legend / negation / stats)
    Empty string = not a done signal (do NOT mark).
    """
    raw = (lab or "").strip()
    if not raw:
        return ""
    if re.search(r"还未|尚未|未签到|未领取|haven'?t\s+checked\s+in|not\s+checked\s+in", raw, re.I):
        return ""
    t = _neutralize_weak_checkin_noise(raw).strip()
    if not t:
        return ""
    # collapse whitespace for exact-ish matches
    compact = re.sub(r"\s+", "", t)
    norm = re.sub(r"\s+", " ", t).strip()
    if compact in ("今日已签到", "今天已签到", "今日已领取", "今天已领取"):
        return f"btn:{compact}"
    if t in ("今日已签到", "今天已签到", "今日已领取") or compact in (
        "今日已签到",
        "今天已签到",
        "今日已领取",
    ):
        return f"btn:{compact}"
    if compact in ("已签到", "已领取") or t in ("已签到", "已领取"):
        return f"btn:disabled:{compact or t}" if disabled else ""
    t_lower = t.lower()
    compact_lower = compact.lower()
    if compact_lower in ("checkedin", "alreadycheckedin") or t_lower in ("checked in", "already checked in"):
        return f"btn:disabled:{compact or t}" if disabled else ""
    if not disabled and _BARE_LEGEND_ONLY_RE.fullmatch(norm):
        return ""
    # card: 每日签到\n已签到\n今天 +¥20
    if "已签到" in t and ("今天" in t or "今日" in t):
        return "btn:card:today"
    if "已领取" in t and ("今天" in t or "今日" in t):
        return "btn:card:claimed"
    if ("checked in" in t_lower or "checkedin" in compact_lower) and ("today" in t_lower or "daily" in t_lower):
        return "btn:card:checkedin"
    return ""


async def scan_done_dom_signal(page) -> str:
    """
    Scan interactive nodes for done-state labels.
    Covers button / a / role=button (林夕 etc. may not be plain <button>).
    """
    selectors = (
        "button",
        "a",
        "[role='button']",
        "[role='tab']",
        "div[class*='button']",
        "span[class*='button']",
    )
    try:
        for css in selectors:
            try:
                loc = page.locator(css)
                n = await loc.count()
            except Exception:
                continue
            for i in range(min(max(n, 0), 40)):
                item = loc.nth(i)
                try:
                    if not await item.is_visible(timeout=200):
                        continue
                except Exception:
                    continue
                try:
                    lab = (await item.inner_text(timeout=250) or "").strip()
                except Exception:
                    continue
                if not lab:
                    continue
                # only care about check-in related short labels (avoid whole nav)
                if "签" not in lab and "领" not in lab and "check" not in lab.lower():
                    continue
                # multi-line cards ok; huge blocks are not button labels
                if len(lab) > 80:
                    continue
                disabled = False
                try:
                    disabled = bool(await item.is_disabled())
                except Exception:
                    disabled = False
                sig = done_button_signal(lab, disabled)
                if sig:
                    return sig
    except Exception as e:
        print(f"  ! scan_done_dom: {e}", flush=True)
    return ""


_NON_SIGN_NAV_COMPACT = frozenset({
    "每日签到",
    "签到记录",
    "签到规则",
    "签到说明",
    "签到日历",
    "签到与奖励",
    "累计签到",
})


async def _enabled_sign_cta_visible(
    page,
    sign_selectors: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """True when an ENABLED check-in CTA is on the page.

    An enabled sign CTA is the site's own declaration that today's action is
    still open — authoritative over any bare ``text=`` substring match (zerocat
    2026-10-27: 常驻日历说明「点选已签到日期，查看奖励」被 text=已签到 命中;
    arkengine 大转盘 / cloudstudio / teleai 2026-12-17: 非「立即签到」站点的
    「转一次 / 领取奖励 / 立即领取」按钮被硬编码默认列表漏过). Checks both the
    default CTAs and the caller's ``sign_selectors`` while filtering out nav tabs
    and done-state labels.
    """
    candidates: list[str] = ['button:has-text("立即签到")', 'button:has-text("立即打卡")']
    if sign_selectors:
        for sel in sign_selectors:
            s = (sel or "").strip()
            if s and s not in candidates:
                candidates.append(s)
    for sel in candidates:
        try:
            loc = page.locator(sel).first
            if not await loc.is_visible(timeout=300):
                continue
            try:
                disabled = bool(await loc.is_disabled())
            except Exception:
                disabled = False
            if disabled:
                continue
            try:
                lab = (await loc.inner_text(timeout=300) or "").strip()
            except Exception:
                lab = ""
            if lab:
                if len(lab) > 40 or done_button_signal(lab, False):
                    continue
                if re.sub(r"\s+", "", lab) in _NON_SIGN_NAV_COMPACT:
                    continue
            return True
        except Exception:
            continue
    return False


async def already_done(
    page,
    already_selectors: list[str],
    *,
    trusted_already: bool = False,
    sign_selectors: list[str] | tuple[str, ...] | None = None,
) -> str:
    """
    Return non-empty confirm/detail signal if already checked in, else "".
    STRICT: bare enabled 「已签到」 is NOT enough; weak/card confirms and
    substring selectors never beat a visible, enabled sign CTA.
    """
    cta_enabled_cache: bool | None = None

    async def _has_enabled_cta() -> bool:
        nonlocal cta_enabled_cache
        if cta_enabled_cache is None:
            cta_enabled_cache = await _enabled_sign_cta_visible(
                page, sign_selectors=sign_selectors
            )
        return cta_enabled_cache

    sig = await scan_done_dom_signal(page)
    if sig:
        if not sig.startswith("btn:card:") or not await _has_enabled_cta():
            return sig

    text = await page_text(page, 2000)
    if "开始转动" in text:
        return ""
    if is_valid_checkin_confirm(text):
        text_sig = confirm_signal(text) or "text-confirm"
        if text_sig != "today+weak" or not await _has_enabled_cta():
            return text_sig

    for sel in already_selectors:
        s = (sel or "").replace(" ", "")
        if not trusted_already:
            if s in ('text="已签到"', "text=已签到", 'text="已领取"', "text=已领取", 'text="已完成"'):
                continue
            if "今日已签" not in sel and "签到成功" not in sel and "领取成功" not in sel and "今日已领" not in sel:
                if "Checked in" not in sel and "already checked" not in sel and "已签到" not in sel:
                    continue
        try:
            loc = page.locator(sel).first
            if not await loc.is_visible(timeout=500):
                continue
            # node label path (button or text)
            try:
                lab = (await loc.inner_text(timeout=300) or "").strip()
            except Exception:
                lab = ""
            try:
                disabled = bool(await loc.is_disabled())
            except Exception:
                disabled = False
            if lab and (_CHECKIN_EXHAUSTED_RE.search(lab) or _CHECKIN_NEGATION_RE.search(lab)):
                continue
            if lab:
                node_sig = done_button_signal(lab, disabled)
                if node_sig:
                    if not node_sig.startswith("btn:card:") or not await _has_enabled_cta():
                        return node_sig
            if trusted_already:
                # Curated adapter phrase matched a visible element — that is
                # the site's own done-state indicator (今日签到获得鸡腿N个).
                # Strong body confirm first; weak today+weak or bare substring
                # match must NEVER beat an enabled sign CTA (zerocat / qingniao).
                body = await page_text(page, 2000)
                body_sig = confirm_signal(body)
                if body_sig and (body_sig != "today+weak" or not await _has_enabled_cta()):
                    return body_sig
                if await _has_enabled_cta():
                    continue
                return f"sel:{sel}"
            # text selectors still need body confirm for weak labels
            untrusted_body = await page_text(page, 2000)
            if is_valid_checkin_confirm(untrusted_body):
                untrusted_sig = confirm_signal(untrusted_body) or "sel-confirm"
                if untrusted_sig != "today+weak" or not await _has_enabled_cta():
                    return untrusted_sig
        except Exception:
            continue
    return ""


def _extract_reward_from_text(text: str) -> str:
    """Extract check-in reward/gain text (e.g. '+BTC 0.84', '+$0.50', '罐头+49.71', '+1 积分')."""
    if not text:
        return ""
    # Strip timezone offsets (UTC+8, GMT+8, UTC+08:00) so Beijing timezone copy never
    # parses as a phantom "+8" reward (fluxion system.db empirical fix).
    text = re.sub(r"(?:UTC|GMT)\s*[+-]\s*\d+(?::\d{2})?", " ", text, flags=re.I)
    # 特别处理 ilovecat 双项 (摸猫+占卜) 罐头累加
    cans = re.findall(r"罐头\+([\d.]+)", text)
    if cans:
        try:
            total_can = sum(float(c) for c in cans)
            return f"罐头+{total_can:.2f}"
        except Exception:
            return f"罐头+{cans[0]}"

    units = r"(?:元|刀|tokens?|M Token|\bM\b|BTC|积分|点|分|罐头|个鸡腿|鸡腿|铜币|银币|金币)"
    patterns = [
        # 1. "今天 +BTC 0.8435" 或 "今日 +$0.50" 或 "今天 +0.50 刀"
        rf"(?:今天|今日)\s*\+\s*([¥$￥€A-Za-z]*\s*[\d.]+\s*{units}?)",
        # 2. "签到成功获得 0.50 元" 或 "今日签到获得 2 个鸡腿" 或 "签到成功，到账 1 M Token"
        rf"(?:签到成功|今日签到|打卡成功|签到|已成功签到)\s*[:：,，!！]?\s*(?:获得|奖励|赠送|获得收益|到账)\s*([¥$￥€A-Za-z]*\s*[\d.]+\s*{units}?)",
        # 2.1 "本次获得 $5.17" 或 "本次奖励 5.17 刀" (fengwind 等站点)
        rf"(?:本次获得|本次奖励)\s*[:：]?\s*([¥$￥€A-Za-z]*\s*[\d.]+\s*{units}?)",
        # 3. GLaDOS "Got 1 Points"
        r"(?:Checkin!\s*Got|Got)\s*(\d+\s*Points?)",
        # 4. "获得 2 个鸡腿" 或 "获得鸡腿 5 个" 或 "到账 1 M Token"
        rf"(?:获得|奖励|赠送|到账)\s*([¥$￥€A-Za-z]*\s*[\d.]+\s*{units})",
        rf"(?:获得|奖励|赠送|到账)\s*({units}\s*[\d.]+\s*(?:个|点|枚)?)",
        # 5. 通用 "+$0.50" 或 "+BTC 0.8435" 或 "+1 积分"
        rf"\+\s*([¥$￥€A-Za-z]*\s*[\d.]+\s*{units}?)",
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if not val:
                continue
            if not val.startswith("+") and not any(k in val for k in ["罐头", "鸡腿"]):
                return f"+{val}"
            return val
    return ""



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
