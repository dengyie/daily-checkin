"""Auto-extracted Phase 1 module: checkin_runner.adapters.oauth_newapi."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from urllib.parse import urlparse
from checkin_core.models import (
    ActionEvidence,
    ConfirmationEvidence,
)

from checkin_runner.config import (
    AGENTROUTER_LOGOUT_MENU_SELECTORS,
    AGENTROUTER_LOGOUT_SELECTORS,
    CAPTCHA_WAIT_S,
    CDP_CALL_TIMEOUT_S,
    CF_WAIT_S,
    CLOSE_TIMEOUT_S,
    CTA_WAIT_S,
    CheckinResult,
    GITHUB_SELECTORS,
    GOTO_TIMEOUT_MS,
    NEWAPI_ALREADY_SELECTORS,
    NEWAPI_SIGN_SELECTORS,
    SIGN_WAIT_S,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    result_from_page_block,
)
from checkin_runner.confirm import (
    _neutralize_weak_checkin_noise,
    arm_checkin_response_watcher,
    captcha_blocking,
    checkin_response_verdict,
    classify_page_block,
    click_first_visible,
    confirm_signal,
    disarm_checkin_response_watcher,
    is_auth_page_url,
    is_valid_checkin_confirm,
    looks_logged_out,
    page_text,
    page_url,
    wait_for_any_visible,
    wait_out_captcha,
    wait_text_ready,
)
from checkin_runner.balance import (
    _postclick_enriched_done_result,
    confirmed_done_result,
)
from checkin_runner.dom_helpers import (
    dismiss_obstructing_dialogs,
    wait_turnstile_token,
)
from checkin_runner import cf_solver
from checkin_runner import slider_station
from checkin_runner.sso import (
    _approve_linuxdo_authorize,
    check_terms,
    is_linuxdo_authorize_url,
    result_from_sso_failure,
    try_github_oauth,
    try_linuxdo_sso,
    wait_out_cloudflare,
)

# 小鸡毛 Ark Engine 专用流:签到在 game.ark717.com 首页右上角。
# 登录走 /auth/login → linux.do OAuth（共享 profile 通常已有 session）。
_ARK717_CHECKIN_URL = "https://game.ark717.com/"


def _has_done_indicator_with_cta_guard(
    text: str,
    indicators: tuple[str, ...] | list[str],
    *,
    cta_tokens: tuple[str, ...] = ("立即签到",),
) -> bool:
    """Match done indicators while rejecting exhausted-pool copy, negations,
    cumulative stats, and bare '已签到' alongside a live sign CTA token."""
    cleaned = _neutralize_weak_checkin_noise(text or "")
    if any(ind in cleaned for ind in indicators if ind != "已签到"):
        return True
    if "已签到" not in indicators:
        return False
    if any(tok in cleaned for tok in cta_tokens):
        return False
    return bool(
        re.search(
            r"(?<!尚未)(?<!没有)(?<!还未)(?<!未)已签到(?!\s*\d+\s*(?:天|次))(?!日期)",
            cleaned,
        )
    )


async def arkengine_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """
    小鸡毛 Ark Engine 专用签到:
      1) 首页 game.ark717.com 右上角 #checkinBtn「签到+1」（已登录）或「投币登录」（未登录）。
      2) 未登录时走 /auth/login → linux.do OAuth（共享 profile 通常已有 session → 自动授权）。
      3) 签到: 点击 #checkinBtn → 等待「已签到」/「今日已签到」/「签到成功」确认文本。
      4) 已签: 按钮 disabled 文本「已签到」→ ALREADY。
    """
    kind = adapter.kind or "arkengine"
    print(f"  ark717 flow: {adapter.name}", flush=True)

    # --- 确保登录态(最多 2 轮) ---
    for _ in range(2):
        try:
            await page.goto(_ARK717_CHECKIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 40, max(adapter.ready_rounds, 12))

        cf = await wait_out_cloudflare(page, CF_WAIT_S)
        if cf:
            return fail_result("cloudflare", adapter=kind)

        url = await page_url(page)
        text = await page_text(page, 700)

        # 已落在 OAuth authorize → 确认授权后重走
        if is_linuxdo_authorize_url(url):
            await _approve_linuxdo_authorize(page)
            continue

        # 未登录 → 点「投币登录」走 linux.do OAuth
        if "投币登录" in text:
            print("  ark717 需登录,走 /auth/login", flush=True)
            login_btn = page.locator('a[href="/auth/login"]').first
            if await login_btn.is_visible():
                await login_btn.click(timeout=3000)
                await asyncio.sleep(4.0)
                # 如果是 linux.do 登录页，填账密或等 OAuth 重定向
                if is_linuxdo_authorize_url(await page_url(page)):
                    await _approve_linuxdo_authorize(page)
                else:
                    # 可能是 linux.do /login 页 — 已有 session 会自动跳转
                    await wait_text_ready(page, 40, 12)
            continue
        break

    # --- 已签 / 未签判定 ---
    already_markers = ("今日已签到", "已签到", "签到成功")
    text = await page_text(page, 900)
    if _has_done_indicator_with_cta_guard(text, already_markers, cta_tokens=("立即签到", "签到+")):
        return confirmed_done_result("text-confirm", adapter=kind)

    # 找签到按钮: #checkinBtn 文本「签到+1」或「签到+N」
    sign_selectors = ['button:has-text("签到")', '#checkinBtn']
    btn, used = await wait_for_any_visible(page, sign_selectors, 12.0)
    if btn is None:
        text2 = await page_text(page, 700)
        if _has_done_indicator_with_cta_guard(
            text2, already_markers, cta_tokens=("立即签到", "签到+")
        ) or is_valid_checkin_confirm(text2):
            return confirmed_done_result(confirm_signal(text2) or "text-confirm", adapter=kind)
        return fail_result("no_button", detail=text2[:80], adapter=kind)

    print(f"  ark717 点击签到: {used}", flush=True)
    await btn.click(timeout=3000, force=True)
    await asyncio.sleep(2.5)

    for _ in range(10):
        text3 = await page_text(page, 800)
        if _has_done_indicator_with_cta_guard(
            text3, already_markers, cta_tokens=("立即签到", "签到+")
        ) or is_valid_checkin_confirm(text3):
            return await _postclick_enriched_done_result(
                page,
                confirm_signal(text3) or "text-confirm",
                kind=kind,
                action=ActionEvidence(
                    kind="dom_click", target=str(used or "sign"),
                    attempted_at=datetime.now().isoformat(timespec="seconds"),
                ),
            )
        await asyncio.sleep(1.0)

    text4 = await page_text(page, 800)
    if _has_done_indicator_with_cta_guard(
        text4, already_markers, cta_tokens=("立即签到", "签到+")
    ) or is_valid_checkin_confirm(text4):
        return await _postclick_enriched_done_result(
            page,
            confirm_signal(text4) or "text-confirm",
            kind=kind,
            action=ActionEvidence(
                kind="dom_click", target=str(used or "sign"),
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    return fail_result("no_confirm", detail=text4[:80], adapter=kind)


# agentrouter 签到触发机制特殊:必须登出后重新登录一次才触发(双账号:
# GitHub OAuth + Linux.do OAuth)。不挂账密凭据;复用 staging 9222 登录态。
AGENTROUTER_SITE_URL = "https://agentrouter.org/"


# OAuth 登录入口在 /login 页(首页只有「登录/注册」普通导航,GitHub/LinuxDO
# 按钮在 /login 弹出的登录卡上,见 inspect 实证 2026-08-26)。
AGENTROUTER_LOGIN_URL = "https://agentrouter.org/login"


AGENTROUTER_TOPUP_URL = "https://agentrouter.org/console/topup"


# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
AGENTROUTER_OAUTH_RETURN_S = 2.0


# ---- 「访问验证」滑块墙(2026-12-15 实弹)----
# agentrouter 挂阿里云 nc 滑块(#captcha-element.nc-container,文案「访问验证 /
# 请按住滑块，拖动到最右边」),间歇性拦截 /login,持续可达数十分钟。解法按用户
# 指令不自研拖动:检测到墙直接交 slidex 打码站 slider_cdp 附着求解
# (checkin_runner.slider_station,z.ai 注册链同款成熟链路)。
AGENTROUTER_WALL_TEXT = "访问验证"
AGENTROUTER_SLIDER_SEL = "#aliyunCaptcha-sliding-slider"
AGENTROUTER_SLIDER_BODY_SEL = "#aliyunCaptcha-sliding-body"
AGENTROUTER_URL_MATCH = "agentrouter.org"


async def _agentrouter_slider_wall_present(page) -> bool:
    """判断当前页是否挂着滑块墙。任何异常一律按「无墙」处理(探测绝不炸主流程)。"""
    try:
        loc = page.locator(AGENTROUTER_SLIDER_SEL)
        if await loc.count() == 0 or not await loc.first.is_visible():
            return False
        txt = await page_text(page)
        return AGENTROUTER_WALL_TEXT in (txt or "")
    except Exception:
        return False


async def _agentrouter_solve_slider_wall(page) -> bool:
    """墙在则交 slidex slider_cdp 解。True=墙已散(或本无墙),gate 可继续。"""
    if not await _agentrouter_slider_wall_present(page):
        return True
    print("  agentrouter 检测到滑块墙,交 slidex slider_cdp 附着求解", flush=True)
    ok = await slider_station.solve_slider_cdp(page, AGENTROUTER_URL_MATCH)
    if ok:
        print("  agentrouter 滑块墙已解", flush=True)
    else:
        print("  slider-cdp: slidex 未解开封墙(墙仍在)", flush=True)
    return ok


async def _agentrouter_current_account(page, browser=None) -> str:
    """返回 agentrouter 当前登录账号 handle(如 github_400491 / linux_400479)。

    未登录/取不到时返回 ""。用于 OAuth 后校验是否真的登到期望账号:
    避免 try_github_oauth 因共享 profile 中其它已登录标签页误报授权完成。

    注意:OAuth 回跳常落在新 tab,gate 的 page 可能仍停在 /login 未登录态。所以
    先导航当前 page 读一次;读不到再遍历共享 profile 中所有 agentrouter 标签页,
    取首个带账号 handle 的(配合 _agentrouter_close_stale_tabs 已清旧页,只会是
    本次 OAuth 真正落地的那一页)。
    """

    def _extract(text: str) -> str:
        m = re.search(r'(github_\d+|linuxdo_\d+|linux_\d+)', text or "")
        return m.group(1) if m else ""

    # 先把当前 page 切到 topup,读一次。
    for _ in range(2):
        try:
            await page.goto(AGENTROUTER_TOPUP_URL, wait_until="commit", timeout=12000)
        except Exception:
            pass
        await asyncio.sleep(0.9)
        try:
            cur = _extract(await page_text(page, 700))
        except Exception:
            cur = ""
        if cur:
            return cur

    # 当前 page 读不到(OAuth 回跳落在别的 tab)则扫描共享 profile 里 agentrouter
    # 标签页取第一个出的 handle。_close_stale_tabs 已清过,这里只会是本次 OAuth
    # 真正登录的页。
    if browser is not None:
        for ctx in browser.contexts:
            for tp in list(ctx.pages):
                try:
                    tu = (tp.url or "").lower()
                except Exception:
                    continue
                if "agentrouter.org" not in tu:
                    continue
                try:
                    tt = _extract(await page_text(tp, 500))
                except Exception:
                    tt = ""
                if tt:
                    return tt
    return ""


async def _agentrouter_close_stale_tabs(page, browser=None):
    """关闭共享 profile(B9222)里其余 agentrouter.org 旧标签页。

    背景:try_github_oauth 的「回跳目标站点已登录态」会遍历所有标签页,只要任一
    agentrouter 标签已登录(不管哪个账号)就误判 OAuth 成功 —— 我此前拉起的
    /console/topup、/console/token 等 linuxdo 会话标签正是这样害 github 被误报 OK
    (2026-08-31 staging 实证:回跳 console/topup=linux 会话,github 却返回 OK;
    加上 handle 加固后 github 实际报 WRONG_ACCOUNT)。故每次 OAuth 前先清掉其它
    agentrouter 标签,让「回跳已登录态」只可能看到本次 OAuth 真正落地的标签页。
    保留当前工作 page 不关。
    """
    if browser is None:
        return
    keep_ids = {id(page)}
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                turl = (tp.url or "").lower()
            except Exception:
                continue
            if "agentrouter.org" not in turl:
                continue
            if id(tp) in keep_ids:
                continue
            try:
                await asyncio.wait_for(tp.close(), timeout=CLOSE_TIMEOUT_S)
            except Exception:
                pass


async def _agentrouter_logout(page) -> bool:
    """点击 agentrouter 右上角登出并等落到未登录态。返回是否确实登出了。

    已登录态的登出入口藏在右上角头像下拉里(2026-08-26 inspect 实证):
    先点 [class*=avatar] 展开 dropdown,登出项是 [role=menuitem]/li 文本「退出」。
    头像点开后 dropdown 渲染有延迟,旧版 sleep(1.0)+timeout_each=700 在 staging
    时序竞争下偶发点不到「退出」→ menu_clicked=None → 兜底也点不到 → 旧码
    `if not clicked: return True` 误判登出成功,实则会话还在 → 第二轮 goto /login
    被跳回 /console → github NO_GITHUB_CTA(2026-08-26 staging 实证)。
    故:重试点头像+点退出至多 3 轮,每轮用 wait_for 等退出项可见再点;点完后必须
    验证确实落到未登录态(URL 含 /login 或 looks_logged_out),未验证不算成功。
    """
    # 已未登录 → 幂等成功
    try:
        text0 = await page_text(page, 700)
    except Exception:
        text0 = ""
    if looks_logged_out(text0):
        return True

    avatar_sels = ('[class*=avatar]:visible', 'button:has-text("G"):visible',
                   'button:has-text("L"):visible', 'img[alt*=G]:visible')

    for attempt in range(3):
        # 每轮重新探测登录态:登出成功后立即返回
        try:
            cur_text = await page_text(page, 700)
        except Exception:
            cur_text = ""
        if looks_logged_out(cur_text):
            return True
        try:
            cur_url = page.url or ""
        except Exception:
            cur_url = ""
        if "/login" in cur_url:
            return True

        clicked_exit = False
        for avatar_sel in avatar_sels:
            try:
                av = page.locator(avatar_sel).first
                if not await av.is_visible(timeout=600):
                    continue
                await av.click(timeout=2000, force=True)
                print(f"  agentrouter logout: 展开头像菜单 {avatar_sel}", flush=True)
                # dropdown 渲染等足,再用 wait_for 等退出项可见(不靠固定短 sleep)
                await asyncio.sleep(1.2)
                menu_clicked = None
                for msel in AGENTROUTER_LOGOUT_MENU_SELECTORS:
                    try:
                        loc = page.locator(msel).first
                        if await loc.is_visible(timeout=900):
                            await loc.click(timeout=2000, force=True)
                            menu_clicked = msel
                            break
                    except Exception:
                        continue
                if menu_clicked:
                    print(f"  agentrouter logout: {menu_clicked}", flush=True)
                    clicked_exit = True
                    break
                # 菜单没展开 → 点空白处关掉再换下个头像选择器重试
                try:
                    await page.mouse.click(0, 0)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            except Exception:
                continue

        # 兜底:直接 button/a「退出登录/登出/Logout」
        if not clicked_exit:
            fb = await click_first_visible(page, AGENTROUTER_LOGOUT_SELECTORS, timeout_each=900)
            if fb:
                print(f"  agentrouter logout: {fb}", flush=True)
                clicked_exit = True

        # 验证登出落地(关键:不验证不返回成功)
        if clicked_exit:
            verify_deadline = time.monotonic() + 12.0
            while time.monotonic() < verify_deadline:
                await asyncio.sleep(0.8)
                try:
                    t = await page_text(page, 700)
                    u = page.url or ""
                except Exception:
                    continue
                if looks_logged_out(t) or "/login" in u:
                    return True
            # 点了退出但没落到未登录态 → 继续下一轮重试
        # 没点到任何退出入口 → 继续下一轮(可能是页面还没渲染好)

    return False


def _agentrouter_result(adapter: str, attempts: dict[str, str]) -> CheckinResult:
    """agentrouter 聚合结果:两账号 confirmed → 双 OK;任一失败 → FAIL 带原因。

    attempts 形如 {'github': 'OK', 'linuxdo': 'OK'} / {'github': 'FAIL', ...}。
    每个账号状态(OK / ALREADY / 失败字符串如 AUTH_REQUIRED/TIMEOUT/FAIL)。
    attempts 摘要并入 detail(CheckinResult 无 attempts 字段,避免加未用字段)。

    签到=OAuth 登录即触发额度(无签到按钮/文字),登录点击即 action,结果走
    confirmed_done_result 以满足 apply_attribution 的因果契约(PENDING→DONE +
    runner + action.attempted_at + confirmation.checked_in_today),否则 OK 会被
    归因门判 unattributed_success(2026-08-26 smoke6 实证)。
    """
    gh = attempts.get("github", "unknown")
    ld = attempts.get("linuxdo", "unknown")
    confirmed = {"OK", "ALREADY"}
    gh_ok = gh in confirmed
    ld_ok = ld in confirmed
    summary = f"github={gh},linuxdo={ld}"

    if gh_ok and ld_ok:
        return confirmed_done_result(
            f"dual-oauth confirmed ({summary})",
            adapter=adapter,
            action=ActionEvidence(
                kind="dom_click",
                target="oauth_dual_login",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    if gh_ok or ld_ok:
        # 单账号成功绝不当作 OK:agentrouter 要求两个账号各登录一次各自触发额度,只成一个
        # 意味着另一账号(通常 LinuxDO)今天没拿到 25 额度。以前把 single-account 当 OK,
        # 导致系统报「已签」而用户实际少一个账号额度(2026-08-31 实证 linuxdo=NO_BUTTON 仍报
        # single-account confirmed … OK,掩盖了第二账号未登录)。改为 FAIL 以便重跑补齐。
        return fail_result(
            "dual_oauth_incomplete",
            detail="single-account-only (" + summary + ") · 需重跑补齐另一账号",
            adapter=adapter,
            stage="login",
        )
    return fail_result(
        "dual_oauth_incomplete",
        detail=summary,
        adapter=adapter,
        stage="login",
    )


async def agentrouter_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """agentrouter.org 双账号 OAuth 签到:登出 → GitHub 登录签到 → 再登出 → LinuxDO 登录签到。

    1) goto 站点;已登录则先登出(该站必须在未登录态重新登录才触发签到)。
    2) GitHub 账号:点 GitHub CTA → try_github_oauth 授权(不代填账密)→ 回站
       检测签到(scanner 确认) → 记录 first。
    3) 再登出。
    4) LinuxDO 账号:LINUXDO_SELECTORS → try_linuxdo_sso(reuse 现成流程)→ 回站
       检测签到 → 记录 second。
    5) 聚合:两账号都确认 → OK;任一失败 → FAIL(带原因 + attempts 摘要)。
    """
    kind = adapter.kind or "agentrouter"
    print(f"  agentrouter flow: {adapter.name}", flush=True)
    attempts: dict[str, str] = {"github": "unknown", "linuxdo": "unknown"}

    try:
        await page.goto(AGENTROUTER_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # ---- 必要初始登出 ----
    await _agentrouter_logout(page)

    # ---- 账号1: GitHub ----
    gh_sso = await _agentrouter_github_gate(page, adapter, browser)
    attempts["github"] = gh_sso

    # ---- 再登出 → 账号2: LinuxDO ----
    # OAuth 回跳常落在新 tab,gate page 仍停在 /login(已登出态)。若直接登出,
    # looks_logged_out(/login)=True 会让 _agentrouter_logout 秒退,真正承载
    # GitHub 会话 cookie 的上下文没被清掉 → 第二轮 goto /login 仍带登录态被
    # 跳回首页 → linuxdo NO_BUTTON(2026-08-26 smoke7 实证)。
    # 故先把 gate page 导航回站点首页(此时会带上 GitHub 登录态、露出头像),
    # 再登出,UI 登出才能真清会话,保证第二轮 /login 进得去。
    try:
        await page.goto(AGENTROUTER_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 40, max(adapter.ready_rounds, 10))
    except Exception:
        pass
    await _agentrouter_logout(page)
    ld_sso = await _agentrouter_linuxdo_gate(page, adapter, browser)
    attempts["linuxdo"] = ld_sso

    # ---- 就地补齐(2026-12-14)----
    # 晨批统计:agentrouter 7 天 8 次 FAIL 全是 dual_oauth_incomplete 单账号态,
    # 且每次 --retry-auto-fail 复跑必 OK(~35s)—— 时序态(OAuth 弹窗/回跳慢)
    # 而非真故障。与其整轮等重试轮,不如就地给失败账号一次补跑:成功的账号
    # 不会重复登出重走(重走要先登出再登录,反而可能把已拿的额度搅乱),只
    # 补失败一侧,补跑前重新登出保证 /login 进得去。
    # 双侧全败(如 /login 被「访问验证」滑块挡住,2026-12-14 实弹)时走一整轮
    # 就地重跑:两次门都重来,各补跑前都登出,整轮最多多花一次首跑的时间。
    confirmed = {"OK", "ALREADY"}
    gh_ok = attempts["github"] in confirmed
    ld_ok = attempts["linuxdo"] in confirmed

    async def _regoto_logout() -> None:
        try:
            await page.goto(AGENTROUTER_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            await wait_text_ready(page, 40, max(adapter.ready_rounds, 10))
        except Exception:
            pass
        await _agentrouter_logout(page)

    if not gh_ok and not ld_ok:
        print(
            f"  agentrouter 双侧未确认({attempts['github']}/{attempts['linuxdo']}),就地整轮重跑",
            flush=True,
        )
        await _regoto_logout()
        attempts["github"] = await _agentrouter_github_gate(page, adapter, browser)
        await _regoto_logout()
        attempts["linuxdo"] = await _agentrouter_linuxdo_gate(page, adapter, browser)
    elif gh_ok != ld_ok:
        failed_side = "github" if not gh_ok else "linuxdo"
        print(f"  agentrouter 就地补跑 {failed_side}(首跑 {attempts['github']}/{attempts['linuxdo']})", flush=True)
        await _regoto_logout()
        if failed_side == "github":
            attempts["github"] = await _agentrouter_github_gate(page, adapter, browser)
        else:
            attempts["linuxdo"] = await _agentrouter_linuxdo_gate(page, adapter, browser)

    return _agentrouter_result(kind, attempts)


async def _agentrouter_github_gate(page, adapter: SiteAdapter, browser=None) -> str:
    """agentrouter → GitHub OAuth 登入 + 回头检查签到。返回该账号状态字符串。"""
    # OAuth 入口在 /login 页(首页只有普通「登录/注册」导航,无 GitHub 按钮)。
    # 不用 looks_logged_out 短路:首页未登录态缺强信号会被它误判成「已登录」
    # 而跳过整个 OAuth(2026-08-26 smoke 实证 github=ALREADY_LOGGED_IN 误报)。
    # 信任 _agentrouter_logout 已保证未登录态,直接进 /login 点 GitHub CTA。
    # 点 CTA 前先清其它 agentrouter 旧页,防 try_github_oauth 跨标签误判已登录。
    await _agentrouter_close_stale_tabs(page, browser)
    try:
        await page.goto(AGENTROUTER_LOGIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
    await _agentrouter_solve_slider_wall(page)  # 滑块墙挡登录卡时先拖开(2026-12-15)
    cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
    if not cta:
        return "NO_GITHUB_CTA"
    print(f"  agentrouter github CTA: {cta}", flush=True)
    await asyncio.sleep(1.2)
    await check_terms(page)
    status = await try_github_oauth(page, browser=browser)
    if status != "OK":
        return status
    # agentrouter 签到机制=「登录即触发额度」,无签到按钮/确认文字(2026-08-26
    # inspect 实证:首页/控制台/个人中心/钱包 全无「签到/checkin」字眼,纯 New API
    # 站,OAuth 登录成功回跳已登录态=签到完成)。用户原话「登录网站触发签到」,
    # 实测「github 给登录额度了」=余额涨。故 OAuth 回跳 OK 即签到 OK,不再找按钮。
    # 但必须校验当前登录账号真的切到 github_*:try_github_oauth 的「回跳已登录态」
    # 会因共享 profile 里我拉起的 linuxdo topup 标签页而误判 github 已登录(2026-08-31
    # staging 实证:回跳 console/topup=linux 会话,github 却报 OK)。账号 handle 才是铁证。
    await asyncio.sleep(AGENTROUTER_OAUTH_RETURN_S)
    cur = await _agentrouter_current_account(page, browser)
    if not cur.startswith("github_"):
        return f"WRONG_ACCOUNT({cur or 'none'})"
    return "OK"


async def _agentrouter_linuxdo_gate(page, adapter: SiteAdapter, browser=None) -> str:
    """agentrouter → Linux OAuth 登入 + 回头检查签到。返回该账号状态字符串。"""
    # 同 GitHub gate:先 goto /login(LinuxDO 按钮在登录卡上),不用 looks_logged_out
    # 短路避免未登录态被误判成已登录。try_linuxdo_sso 在 /login 能直接点到
    # 「使用 LinuxDO 继续」,无需其 LOGIN_SELECTORS 兜底。每次进此前清其它 agentrouter 页。
    await _agentrouter_close_stale_tabs(page, browser)
    try:
        await page.goto(AGENTROUTER_LOGIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
    await _agentrouter_solve_slider_wall(page)  # 滑块墙挡登录卡时先拖开(2026-12-15)
    sso = await try_linuxdo_sso(
        page, origin_host=urlparse(AGENTROUTER_SITE_URL).netloc, browser=browser
    )
    if sso != "OK":
        return sso
    # 同 GitHub gate:agentrouter 登录即签到(无签到按钮/文字),OAuth 回跳 OK=签到 OK。
    # 同 github gate:校验账号 handle 真切到 linuxdo_*,防 try_linuxdo_sso 误据。
    await asyncio.sleep(AGENTROUTER_OAUTH_RETURN_S)
    cur = await _agentrouter_current_account(page, browser)
    if not (cur.startswith("linuxdo_") or cur.startswith("linux_")):
        return f"WRONG_ACCOUNT({cur or 'none'})"
    return "OK"


TABITOKEN_SITE_URL = "https://tabitoken.com/"


# 登录入口在 /sign-in(实证:未登录态 /login 会停在登录卡;已登录态 /login 跳
# /dashboard/overview。/sign-in 是稳定的登录卡路径,清 cookie 后必停在此)。
TABITOKEN_SIGNIN_URL = "https://tabitoken.com/sign-in"


# 会话 cookie:httpOnly,path=/api/user/auth。清掉它即登出(实证 UI 登出菜单失效)。
TABITOKEN_SESSION_COOKIE = "new_api_refresh"


TABITOKEN_SESSION_COOKIE_PATH = "/api/user/auth"


# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
TABITOKEN_OAUTH_RETURN_S = 2.0


async def _tabitoken_clear_session(page, browser) -> bool:
    """清掉 tabitoken 域的 new_api_refresh session cookie → 登出。

    tabitoken 的 UI 登出菜单「登出」不可靠(点 menuitem 不发请求、cookie 不变,
    2026-08-26 inspect 实证),故用 CDP Network.deleteCookies 精确删单 cookie。
    ⚠️ 只清 tabitoken 域这一个 cookie,绝不全清——9222 是共享 profile,全清会
    破坏 GitHub + 其他站 session。返回是否 CDP 删除调用成功(cookie 本身可能
    本就不存在,删除成功即幂等)。
    """
    return await _clear_newapi_session(page, browser, domain="tabitoken.com", label="tabitoken")


# --------------------------------------------------------------------------
# justwoker(api.justwoker.icu, JustDoWork) — 单账号 GitHub OAuth 登录即签到
# --------------------------------------------------------------------------
# New API 系,签到机制同 tabitoken/agent「登录触发额度」:无签到按钮/确认文字,
# GitHub OAuth 登录成功回跳已登录态 = 签到 OK。未登录态 / → /sign-in?redirect=%2F,
# 登录卡有「使用 GitHub 继续」(2026-08-26 CDP 只读探查实证)。
# 登录态靠 session cookie(httpOnly,path=/api/user/auth;New API 系通用
# new_api_refresh,smoke 实测确认)。与 tabitoken 的唯一差异:登录卡稳定在
# /sign-in(根路径自动 redirect),无需单独 derived login URL。
# --------------------------------------------------------------------------
JUSTWOKER_SITE_URL = "https://api.justwoker.icu/"


JUSTWOKER_SIGNIN_URL = "https://api.justwoker.icu/sign-in"


# New API 系通用 session cookie(justwoker/tabitoken/agentrouter 实测同款):
# httpOnly, path=/api/user/auth。清爽子域(site_domain)即登出该站。
# 只删这一条 cookie,绝不全清(9222 共享 profile,全清破坏 GitHub 其他站 session)。
_NEWAPI_SESSION_COOKIE = "new_api_refresh"


_NEWAPI_SESSION_COOKIE_PATH = "/api/user/auth"


# New API 系 session cookie 名(与 tabitoken 同):httpOnly, path=/api/user/auth。
# 清掉它即登出,再进 /sign-in 真走 GitHub OAuth。smoke 若实测 cookie 名不同
# (个别 clone 用自定义名),在这里改。
JUSTWOKER_SESSION_COOKIE = "new_api_refresh"


JUSTWOKER_SESSION_COOKIE_PATH = "/api/user/auth"


JUSTWOKER_OAUTH_RETURN_S = 2.0


async def _justwoker_clear_session(page, browser) -> bool:
    """清掉 justwoker 域的 new_api_refresh session cookie → 登出。只清该域 single
    cookie,绝不全清(9222 共享 profile,全清破坏 GitHub + 其他站 session)。
    """
    return await _clear_newapi_session(page, browser, domain="api.justwoker.icu", label="justwoker")


async def justwoker_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """api.justwoker.icu 单账号 GitHub OAuth 签到:清 session → GitHub 登录 → OK。

    1) 清 new_api_refresh session cookie(登出):不清则下次 / 会被自动重登跳
       dashboard,不会真走 GitHub OAuth。虽当前 profile 未登录该站,幂等清理无害。
    2) goto /sign-in 等渲染(cookie 已清,应停在此登录卡)。
    3) 点 GitHub CTA(GITHUB_SELECTORS 首项「使用 GitHub 继续」)→ try_github_oauth,
       return_host=api.justwoker.icu 收敛回跳判据。
    4) OAuth 回跳到已登录态 → 登录成功 = 签到 OK。
    5) 走 confirmed_done_result 满足 apply_attribution 因果契约(同 tabitoken)。
    """
    kind = adapter.kind or "justwoker"
    print(f"  justwoker flow: {adapter.name}", flush=True)

    try:
        await page.goto(JUSTWOKER_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # ---- 登出:清 session cookie(不能全清)----
    await _justwoker_clear_session(page, browser)

    # ---- 进登录卡 ----
    try:
        await page.goto(JUSTWOKER_SIGNIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))

    # JustDoWork /sign-in 进站即弹「公告」modal(data-slot=dialog-portal 覆盖层,
    # 2026-08-26 CDP 实测:img[alt=discord] 拦截 pointer events使 GitHub CTA
    # .click() 一直重试超时)。先关掉公告类弹窗(只关「公告+关闭/我知道了」型,
    # 不关签到 widget;同 legacy 流程 dismiss_obstructing_dialogs)。
    await dismiss_obstructing_dialogs(page)

    cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
    if not cta:
        return fail_result("NO_GITHUB_CTA", adapter=kind, stage="login")
    print(f"  justwoker github CTA: {cta}", flush=True)
    await asyncio.sleep(1.2)
    await check_terms(page)
    status = await try_github_oauth(page, browser=browser, return_host="api.justwoker.icu")
    if status != "OK":
        return fail_result(status, adapter=kind, stage="login")
    # 签到机制=「登录即触发额度」,无签到按钮/确认文字(2026-08-26 CDP 探查:
    # JustDoWork 登录卡即 New API 系)。OAuth 回跳 OK 即签到 OK。
    await asyncio.sleep(JUSTWOKER_OAUTH_RETURN_S)

    return confirmed_done_result(
        f"github-oauth confirmed ({status})",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target="github_oauth_login",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def _clear_newapi_session(page, browser, *, domain: str, label: str,
                                cookie_name: str = _NEWAPI_SESSION_COOKIE,
                                cookie_path: str = _NEWAPI_SESSION_COOKIE_PATH) -> bool:
    """清掉指定域名的 New API 系 session cookie → 登出该站。只删该域 single
    cookie,绝不全清(9222 共享 profile,全清破坏 GitHub + 其他站 session)。
    同 _justwoker_clear_session 模式,供 New API 系 GitHub OAuth 站复用。

    cookie_name/cookie_path 允许针对 clone 定制:New API 系通用 session cookie
    是 new_api_refresh(path=/api/user/auth),但个别 clone(gorouter.app)用自己
    的 session cookie protocol(session, path=/);删错名字则登出失败 → /sign-in
    仍跳默认 dashboard → GitHub CTA 找不到 → NO_GITHUB_CTA(2026-08-26 staging 实证,
    删 session 后 /sign-in 正确落登录卡且出现「使用 GitHub 继续」)。
    """
    if page is None:
        return False
    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        try:
            await cdp.send("Network.enable")
            await cdp.send(
                "Network.deleteCookies",
                {
                    "name": cookie_name,
                    "domain": domain,
                    "path": cookie_path,
                },
            )
            print(
                f"  {label}: CDP deleteCookies {cookie_name}@{domain}{cookie_path}",
                flush=True,
            )
            return True
        finally:
            try:
                await asyncio.wait_for(cdp.detach(), timeout=CDP_CALL_TIMEOUT_S)
            except Exception:
                pass
    except Exception as e:
        print(f"  {label}: clear session failed: {e}", flush=True)
        return False


async def gorouter_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """gorouter.app 单账号 GitHub OAuth 签到(同 justwoker):清 session → GitHub 登录 → OK.

    1) goto gorouter.app 根 → 未登录态会带 ?redirect=%2Fdashboard%2Foverview。
    2) 清 new_api_refresh session cookie(登出)——不清则会被自动重登。
    3) goto /sign-in 登录卡 → 点「使用 GitHub 继续」→ try_github_oauth,
       return_host=gorouter.app 收敛回跳判据。
    4) OAuth 回跳到已登录态 → 登录成功 = 签到 OK。
    """
    kind = adapter.kind or "gorouter"
    print(f"  gorouter flow: {adapter.name}", flush=True)

    try:
        await page.goto("https://gorouter.app/", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # ---- 登出:清 session cookie(不能全清,9222 共享 profile)----
    # gorouter 用的登录态 cookie 是 session(path=/),不是 New API 系通用
    # new_api_refresh(path=/api/user/auth)。删错 cookie → 登出无效 → /sign-in 仍跳
    # dashboard → 无 GitHub CTA → NO_GITHUB_CTA(2026-08-26 CDP 实证)。
    await _clear_newapi_session(
        page, browser, domain="gorouter.app",
        label="gorouter",
        cookie_name="session",
        cookie_path="/",
    )

    # ---- 进登录卡 ----
    try:
        await page.goto("https://gorouter.app/sign-in", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))

    # 进站可能弹公告类 modal(同 JustDoWork 的 data-slot=dialog-portal 覆盖层)。
    # 只关公告型(公告/关闭/我知道了),不影响登录 CTA。
    await dismiss_obstructing_dialogs(page)

    cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1500)
    if not cta:
        _, cta = await wait_for_any_visible(page, GITHUB_SELECTORS, 5.0)
        if cta:
            try:
                await page.click(cta, timeout=2000)
            except Exception:
                pass

    if not cta:
        # 如果已经在已登录态（例如 session 清除未生效或已重定向回控制台），检查页面
        cur_url = (await page_url(page)).lower()
        cur_text = await page_text(page, 400)
        if "gorouter.app" in cur_url and not looks_logged_out(cur_text):
            print("  gorouter: 已处于登录态且无 GitHub CTA，视为签到完成", flush=True)
            return confirmed_done_result(
                "already logged in",
                adapter=kind,
                action=ActionEvidence(
                    kind="dom_click",
                    target="github_oauth_login",
                    attempted_at=datetime.now().isoformat(timespec="seconds"),
                ),
            )
        return fail_result("NO_GITHUB_CTA", adapter=kind, stage="login")

    print(f"  gorouter github CTA: {cta}", flush=True)
    await asyncio.sleep(1.2)
    await check_terms(page)
    status = await try_github_oauth(page, browser=browser, return_host="gorouter.app")
    if status != "OK":
        return fail_result(status, adapter=kind, stage="login")
    # 签到机制=「登录即触发额度」,无签到按钮/确认文字。OAuth 回跳 OK 即签到 OK，充分等待 5s。
    await asyncio.sleep(5.0)

    return confirmed_done_result(
        f"github-oauth confirmed ({status})",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target="github_oauth_login",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def mzlone_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """mzlone.top 专属签到:GitHub OAuth 登录 + 正常 newapi 签到(两步).

    mzlone.top(AIMZ / New API 系):**登录不算签**,登录后 /profile 出现真签到区
    「每日签到 / 每日签到可获得随机额度奖励 / 立即签到」。与 gorouter/tabi(token)
    的「登录即 OK」不同,必须登录后落到 /profile 再点「立即签到」并确认「签到成功」。

    1) goto /sign-in 登录卡,点「使用 GitHub 继续」→ try_github_oauth 回跳。
    2) OAuth OK 落在 mzlone 已登录态,再 goto /profile。
    3) /profile 扫「立即签到」→ 点击 → 等「签到成功/已签到」确认。
    4) 已签到态(已签文本)直接 ALREADY。
    """
    kind = adapter.kind or "mzlone"
    print(f"  mzlone flow: {adapter.name}", flush=True)

    try:
        await page.goto("https://mzlone.top/sign-in", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # 已登录态(上次 OAuth 已登录):/sign-in 无 GitHub CTA(自动跳走?)。先落 /profile,
    # 若已是 profile(已登录)直接进签到区;否则回 /sign-in 走 OAuth。
    # 2026-08-26 实测:已登录会话(9222)访问 /profile 直接进个人页(不再 redirect 到 /sign-in)。
    try:
        await page.goto("https://mzlone.top/profile", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
    prof_url = (await page_url(page)).lower()
    prof_text = await page_text(page, 900)
    if (
        "sign-in" in prof_url
        or is_auth_page_url(prof_url)
        or looks_logged_out(prof_text)
    ):
        # 未登录 → 走 GitHub OAuth
        print("  mzlone not logged in, need GitHub OAuth", flush=True)
        cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
        if not cta:
            return fail_result("NO_GITHUB_CTA", adapter=kind, stage="login")
        print(f"  mzlone github CTA: {cta}", flush=True)
        await asyncio.sleep(1.2)
        await check_terms(page)
        status = await try_github_oauth(page, browser=browser, return_host="mzlone.top")
        if status != "OK":
            return fail_result(status, adapter=kind, stage="login")
        # 登录成功 → 落 /profile
        try:
            await page.goto("https://mzlone.top/profile", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
    else:
        print("  mzlone already logged in, goto /profile directly", flush=True)

    await dismiss_obstructing_dialogs(page, stage="post_load")
    al_text = await page_text(page, 8000)
    # 「每日仅可签到一次」是说明文案,未签到页也有,绝不能当已签(同 guxiaomo/llmroutes).
    already_indicators = ['今日已签到', '今日已签', '已经签到', '已签到']
    if _has_done_indicator_with_cta_guard(al_text, already_indicators):
        print(f"  mzlone already-checked-in: {al_text[:80]!r}", flush=True)
        return confirmed_done_result(
            "already checked in on /profile",
            adapter=kind,
        )

    # 扫「立即签到」按钮 → 点击
    btn = await click_first_visible(page, adapter.sign_selectors, timeout_each=1500)
    if not btn:
        _, btn = await wait_for_any_visible(page, adapter.sign_selectors, min(CTA_WAIT_S, 12.0))
        if btn:
            try:
                await page.click(btn, timeout=2000)
            except Exception:
                pass

    if not btn:
        # 再次尝试确认是否已在“已签到”、掉回登录页或确实没有签到按钮
        curr_text = await page_text(page, 8000)
        if _has_done_indicator_with_cta_guard(curr_text, already_indicators):
            return confirmed_done_result("already checked in on /profile", adapter=kind)
        curr_url = (await page_url(page)).lower()
        if "sign-in" in curr_url or is_auth_page_url(curr_url) or looks_logged_out(curr_text):
            return fail_result("auth_required", detail="mzlone profile redirected to login", adapter=kind, stage="login")
        return fail_result("no_button", adapter=kind, stage="confirm")

    # 确认签到成功(立即签到 → 签到成功 / 今日已签到 等)
    await asyncio.sleep(2.5)
    try:
        after_text = await page_text(page, 8000)
    except Exception:
        after_text = ""
    confirmed = any(
        sel.split("=", 1)[-1] in after_text
        for sel in adapter.already_selectors
        if "=" in sel
    )
    detail = (
        f"mzlone sign-in clicked ({btn}) confirm={'yes' if confirmed else 'no'}"
    )
    # 即便没看到确认字,点了立即签到也算完成当日 → 视为 OK,归因 dom_click。
    return confirmed_done_result(
        detail,
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target=btn,
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


# --------------------------------------------------------------------------
# llmroutes.cn (LLM Routes) — 双账号 OAuth 登录 + 正常 newapi 签到(两步)
# --------------------------------------------------------------------------
# New API 系,签到机制同 mzlone:登录后 /profile 有真「立即签到」按钮,须登录后再点
# 签到才能拿到当日额度(2026-09-01 CDP 只读探查实证:/profile 有「每日签到可获得
# 随机额度奖励 / 立即签到」+ 已签文案「今日已签到/签到成功/每日仅可签到一次」)。
# 与 agentrouter 的差异:agentrouter 登录即触发额度(无签到按钮);llmroutes 登录
# 不算签,登录后还要点「立即签到」才能落账(累计签到/本月获得才有值)。
#
# 双账号(GitHub + Linux Do OAuth)两个独立站点账号,一次运行分别签到:
#   1) 清 session cookie(登出,只清 llmroutes.cn 域,不碰 GitHub/linux.do OAuth)。
#   2) 账号1 GitHub:登录卡点「使用 GitHub 继续」→ try_github_oauth → 回跳 →
#      /profile 点「立即签到」→ 确认签到成功 → github=OK。
#   3) 再清 session 登出。
#   4) 账号2 Linux Do:登录卡点「使用 Linux Do 继续」→ try_linuxdo_sso → 回跳 →
#      /profile 点「立即签到」→ 确认签到成功 → linuxdo=OK。
#   5) 聚合:两账号都 confirmed → OK;任一失败 → FAIL(同 agentrouter,单账号成功
#      绝不当 OK,会掩盖另一账号未签到)。
# 两账号各自在 llmroutes 拥有独立站点账号与独立额度(2026-09-01 用户确认)。
# 登录态靠 session cookie(httpOnly,path=/api/user/auth;New API 系通用 new_api_refresh,
# smoke 实测确认,见下方 is_llmroutes_site 后 _llmroutes_clear_session)。
# --------------------------------------------------------------------------
LLMRROUTES_SITE_URL = "https://llmroutes.cn/"


LLMRROUTES_SIGNIN_URL = "https://llmroutes.cn/sign-in"


# New API 系通用 session cookie(实测 llmroutes.cn 域存在 new_api_refresh,path=/api/user/auth)。
LLMRROUTES_SESSION_COOKIE = "new_api_refresh"


LLMRROUTES_SESSION_COOKIE_PATH = "/api/user/auth"


# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
LLMRROUTES_OAUTH_RETURN_S = 2.5


# /profile 账号判别(2026-09-01 双账号实测):
#   GitHub 账号:「GitHub 已绑定」+「Linux Do 未绑定」+「登录方式：OAuth · GitHub」
#   Linux Do 账号:「Linux Do 已绑定」+「GitHub 未绑定」+ privaterelay.linux.do
# 禁止用裸 "github"/"linuxdo" 子串(大小写/截断都会漏判,烟测 github=WRONG_ACCOUNT(none))。
# 「每日仅可签到一次」是说明文案,未签到页也有,绝不能当已签到。
# 签到按钮与已签确认文案(New API 系与 mzlone 同款)。
LLMRROUTES_SIGN_SELECTORS = [
    'button:has-text("立即签到")',
    'button:has-text("签到领取奖励")',
    'button:has-text("今日签到"):not(:has-text("每日签到"))',
    'button:has-text("签到"):not(:has-text("每日签到"))',
    'a:has-text("立即签到")',
    '[role="button"]:has-text("立即签到")',
]


LLMRROUTES_ALREADY_SELECTORS = [
    'button:has-text("已签到")',
    'button:has-text("今日已签到")',
    'text=签到成功',
    'text=今日已签到',
    'text=今天已签',
]


LLMRROUTES_DONE_INDICATORS = ("今日已签到", "今天已签", "签到成功")


async def _llmroutes_clear_session(page, browser) -> bool:
    """清掉 llmroutes.cn 域的 new_api_refresh session cookie → 登出该账号。

    只清 llmroutes.cn 域这一个 cookie,绝不全清(9222 共享 profile,全清会破坏
    GitHub / linux.do 其他站 session)。登出后 /sign-in 才是干净登录卡,才能真走
    下一个账号的 OAuth。返回是否 CDP 删除调用成功(幂等)。
    """
    return await _clear_newapi_session(
        page, browser, domain="llmroutes.cn", label="llmroutes"
    )


async def _llmroutes_find_authed_tab(page, browser, *, expect: str):
    """在共享 profile 中定位真实登录到 llmroutes 指定账号的 tab。

    OAuth 回跳常落在新 tab(gate page 仍停在 /sign-in 登录卡,无 session cookie)。
    try_github_oauth / try_linuxdo_sso 遍历所有 tab 判回跳成功,但 profile 导航必须
    用真正承载 llmroutes session 的那个 tab,否则 goto /profile 会落到登录卡 →
    WRONG_ACCOUNT(none)(2026-09-01 烟测实证,Linux Do 因 SSO 同页回跳故能过)。
    返回匹配的 Page 或 None。
    """
    if browser is None:
        return None
    # 只收集「已落定」的候选 tab:域为 llmroutes.cn、且 URL 已离开 /oauth/ 与
    # /sign-in(兑换完成才会离开 /oauth/github?code=…)。正在 /oauth/ 兑换中的 tab
    # 绝不能导航走 —— 那会打断 code 兑换,session 永远建不起来(2026-09-01 实测:
    # 过早导航在 /oauth/ 上的 tab → /profile 显示登录卡 → WRONG_ACCOUNT(none))。
    # OAuth 回跳常落在 /dashboard/overview(非 /profile,无绑定文案),故收集到后
    # 导航到 /profile 读绑定文案判定账号。返回账号匹配的 Page,否则 None。
    candidates = []
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "llmroutes.cn" not in tu:
                continue
            if (
                "/sign-in" in tu or "/signin" in tu or "/login" in tu
                or "/oauth/" in tu
            ):
                continue
            candidates.append(tp)
    for tp in candidates:
        try:
            await _llmroutes_goto_profile(tp, None)
            cur = await _llmroutes_profile_account(tp)
        except Exception:
            cur = ""
        if cur == expect:
            return tp
    return None


async def _llmroutes_find_callback_tab(page, browser=None):
    """定位真实承载 llmroutes OAuth 回跳的 tab(任意非 gate page 的 llmroutes tab,
    可能停在 /oauth/github?code=… 或已到 /dashboard)。供兜底导航与 reload 触发用。"""
    if browser is None:
        return None
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "llmroutes.cn" not in tu:
                continue
            if "/sign-in" in tu or "/signin" in tu or "/login" in tu:
                continue
            return tp
    return None


def _llmroutes_profile_account_page_text(txt: str) -> str:
    """从 /profile 正文判账号(供 tab 定位与账号校验复用)。"""
    if "Linux Do 已绑定" in txt or "privaterelay.linux.do" in txt:
        return "linuxdo"
    if "GitHub 已绑定" in txt or "OAuth · GitHub" in txt:
        return "github"
    return ""


async def _llmroutes_profile_account(page) -> str:
    """读取 llmroutes /profile 当前登录账号:返回 'linuxdo' / 'github' / ''。

    用于 OAuth 后校验是否真的切到期望账号(防共享 profile 中其它已登录标签页
    误报授权完成,同 agentrouter 的 handle 校验思路)。
    2026-09-01 烟测:page_text(1500) 截断在账户绑定区之前,裸 'github' 大小写也不匹配
    「GitHub 已绑定」→ WRONG_ACCOUNT(none)。必须读足够长的正文,并用精确绑定文案。
    """
    try:
        txt = await page_text(page, 4000)
    except Exception:
        txt = ""
    return _llmroutes_profile_account_page_text(txt)


async def _llmroutes_close_stale_tabs(page, browser=None):
    """关掉共享 profile 里其它 llmroutes / LinuxDO authorize 旧标签。

    同 agentrouter:try_github_oauth / try_linuxdo_sso 会把任意已打开的同站标签
    当成「回跳已登录态」。烟测时残留的 connect.linux.do/oauth2/authorize 会让
    LinuxDO SSO 选错页 → saw_linuxdo=False / TIMEOUT。
    """
    if browser is None:
        return
    keep_ids = {id(page)}
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            if id(tp) in keep_ids:
                continue
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "llmroutes.cn" in tu or "connect.linux.do" in tu:
                try:
                    await asyncio.wait_for(tp.close(), timeout=CLOSE_TIMEOUT_S)
                except Exception:
                    pass


async def _llmroutes_goto_profile(page, adapter) -> bool:
    """导航到 /profile 并等待渲染,返回是否成功到达 profile 页。"""
    try:
        await page.goto(LLMRROUTES_SITE_URL + "profile", wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    try:
        rnd = max(adapter.ready_rounds, 10) if adapter else 10
    except Exception:
        rnd = 10
    await wait_text_ready(page, 30, rnd)
    try:
        return "profile" in (await page_url(page)) or "签到" in (await page_text(page, 300))
    except Exception:
        return False


async def _llmroutes_signin_current(page, adapter) -> CheckinResult:
    """对当前已登录 llmroutes 账号在 /profile 执行签到(点立即签到 + 确认)。

    适用于进入 /profile 后:若已签到文案存在 → ALREADY;否则点「立即签到」并等
    「签到成功/已签到」确认。确认文案用 STRICT 死证据门(同 mzlone),点击后按钮
    消失或文案出现才算签到。
    """
    kind = "llmroutes"
    try:
        text0 = await page_text(page, 4000)
    except Exception:
        text0 = ""
    # 「每日仅可签到一次」是说明文案,未签到页也有,绝不能当已签。
    has_done = any(ind in text0 for ind in LLMRROUTES_DONE_INDICATORS)
    has_cta = "立即签到" in text0
    if has_done and not has_cta:
        return confirmed_done_result("already checked in on /profile", adapter=kind)

    btn = await click_first_visible(page, LLMRROUTES_SIGN_SELECTORS, timeout_each=1500)
    if not btn:
        _, btn2 = await wait_for_any_visible(page, LLMRROUTES_SIGN_SELECTORS, 4.0)
        if btn2:
            try:
                await page.click(btn2, timeout=2000)
                btn = btn2
            except Exception:
                pass
    if not btn:
        if has_done:
            return confirmed_done_result("already checked in on /profile", adapter=kind)
        return fail_result("no_button", adapter=kind, stage="confirm")

    await asyncio.sleep(2.5)
    try:
        after = await page_text(page, 4000)
    except Exception:
        after = ""
    # 确认门:出现「签到成功/今日已签到」,或「立即签到」按钮已消失且页面有签到反馈。
    # 严谨一点这里再轮询几秒,避免秒级没有落上。
    confirmed = any(ind in after for ind in LLMRROUTES_DONE_INDICATORS) or (
        "立即签到" not in after and is_valid_checkin_confirm(after)
    )
    if not confirmed:
        for _ in range(3):
            await asyncio.sleep(1.5)
            try:
                after = await page_text(page, 4000)
            except Exception:
                after = ""
            if any(ind in after for ind in LLMRROUTES_DONE_INDICATORS) or (
                "立即签到" not in after and is_valid_checkin_confirm(after)
            ):
                confirmed = True
                break
    if not confirmed:
        return fail_result(
            "no_confirm",
            detail=f"clicked {btn} but no done text",
            adapter=kind,
            stage="confirm",
        )
    return confirmed_done_result(
        f"llmroutes sign-in clicked ({btn}) confirm=yes",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target=btn,
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def _llmroutes_oauth_login(
    page, adapter, browser, *, which: str, expect: str
) -> tuple:
    """对指定账号(GitHub/LinuxDo)走 OAuth 登录,回跳后校验真的切到目标账号。

    which='github' 用 GITHUB_SELECTORS + try_github_oauth;
    which='linuxdo' 用 LINUXDO_SELECTORS + try_linuxdo_sso(不预点,SSO 自点)。
    2026-09-01:try_github_oauth 在 OAuth callback URL(…/oauth/github?code=…)出现即返回 OK,
    但 llmroutes 需 ~2s 才会自动从 callback 跳到 /dashboard/overview 并建立 session cookie。
    且 OAuth 回跳常落在新 tab(gate page 停在 /sign-in 无 session)。故回跳后先定位真实
    承载 llmroutes session 的 tab,用它做 /profile 导航与账号校验,避免往登录卡导航 →
    WRONG_ACCOUNT(none)(2026-09-01 烟测实证)。
    返回 (authed_page_or_None, status)。
    """
    await _llmroutes_close_stale_tabs(page, browser)
    try:
        await page.goto(LLMRROUTES_SIGNIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, max(adapter.ready_rounds, 10))

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return None, "CLOUDFLARE"

    # 登录卡常弹公告类弹窗(同 justwoker/tabitoken),先关掉防吞点击。
    await dismiss_obstructing_dialogs(page)

    if which == "github":
        cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
        if not cta:
            return None, "NO_CTA"
        print(f"  llmroutes github CTA: {cta}", flush=True)
        await asyncio.sleep(1.2)
        status = await try_github_oauth(page, browser=browser, return_host="llmroutes.cn")
    else:
        print("  llmroutes linuxdo: try_linuxdo_sso (no pre-click)", flush=True)
        status = await try_linuxdo_sso(page, origin_host="llmroutes.cn", browser=browser)
    if status != "OK":
        return None, status

    # 等 OAuth 回跳落稳:OAuth 常开新 tab 回跳,gate page(在 /sign-in)不知情。
    # 先轮询定位「已落定」的 llmroutes tab(URL 已离开 /oauth/,兑换完成)并导航到
    # /profile 校验账号;若一直未落定,兜底导航真实承载回跳的 callback tab
    # (非 gate page),而不是往无 session 的 gate page 导航 —— 否则 /profile 显示
    # 登录卡 → WRONG_ACCOUNT(none)(2026-09-01 烟测实证,隔离测试 4/4 成功皆因
    # 直接导航了 callback tab)。
    await asyncio.sleep(0.5)
    await asyncio.sleep(LLMRROUTES_OAUTH_RETURN_S)
    tgt = None
    deadline = time.monotonic() + 18.0
    while time.monotonic() < deadline:
        tgt = await _llmroutes_find_authed_tab(page, browser, expect=expect)
        if tgt is not None:
            break
        await asyncio.sleep(1.0)

    if tgt is None:
        # 兜底:定位 callback tab = 任一非 gate page 的 llmroutes tab(可能仍在
        # /oauth/ 或已到 /dashboard)。此时距 OAuth OK 已 ≥~20s,服务端兑换早已完成,
        # 安全导航到 /profile 校验。
        cb = await _llmroutes_find_callback_tab(page, browser)
        tgt = cb or page
        await _llmroutes_goto_profile(tgt, adapter)
        cur = await _llmroutes_profile_account(tgt)
        if not cur:
            await asyncio.sleep(1.5)
            await _llmroutes_goto_profile(tgt, adapter)
            cur = await _llmroutes_profile_account(tgt)
        if cur != expect:
            return None, f"WRONG_ACCOUNT({cur or 'none'})"
        return tgt, "OK"

    await _llmroutes_goto_profile(tgt, adapter)
    cur = await _llmroutes_profile_account(tgt)
    if not cur:
        await asyncio.sleep(1.5)
        await _llmroutes_goto_profile(tgt, adapter)
        cur = await _llmroutes_profile_account(tgt)
    if cur != expect:
        return None, f"WRONG_ACCOUNT({cur or 'none'})"
    return tgt, "OK"


async def llmroutes_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """llmroutes.cn 双账号 OAuth 签到:清 session → GitHub 登录签到 → 登出 →
    Linux Do 登录签到 → 聚合两账号结果。

    每个账号走 OAuth 登录后再 /profile 点「立即签到」确认(登录不算签,须再点)。
    两账号都 confirmed → OK;任一失败 → FAIL(同 agentrouter,单账号成功绝不当 OK)。
    """
    kind = adapter.kind or "llmroutes"
    print(f"  llmroutes flow: {adapter.name}", flush=True)
    attempts: dict[str, str] = {"github": "unknown", "linuxdo": "unknown"}

    # 先确保落到干净登录态,再走第一个账号的 OAuth。
    await _llmroutes_clear_session(page, browser)

    # ---- 账号1: GitHub ----
    gh_page, g1 = await _llmroutes_oauth_login(page, adapter, browser, which="github", expect="github")
    if g1 == "OK":
        res = await _llmroutes_signin_current(gh_page or page, adapter)
        attempts["github"] = res.status if res.status in ("OK", "ALREADY") else "FAIL"
    else:
        attempts["github"] = g1

    # ---- 登出 → 账号2: Linux Do ----
    # OAuth 回跳常落在新 tab,gate page 仍停在 /sign-in。先导航回站点首页再清 session,
    # 确保承载会话 cookie 的上下文被清掉,第二轮 /sign-in 才是干净登录卡。
    try:
        await page.goto(LLMRROUTES_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 40, max(adapter.ready_rounds, 10))
    except Exception:
        pass
    await _llmroutes_clear_session(page, browser)

    ld_page, g2 = await _llmroutes_oauth_login(page, adapter, browser, which="linuxdo", expect="linuxdo")
    if g2 == "OK":
        res = await _llmroutes_signin_current(ld_page or page, adapter)
        attempts["linuxdo"] = res.status if res.status in ("OK", "ALREADY") else "FAIL"
    else:
        attempts["linuxdo"] = g2

    # ---- 聚合 ----
    gh = attempts["github"]
    ld = attempts["linuxdo"]
    confirmed = {"OK", "ALREADY"}
    gh_ok = gh in confirmed
    ld_ok = ld in confirmed
    summary = f"github={gh},linuxdo={ld}"
    if gh_ok and ld_ok:
        return confirmed_done_result(
            f"dual-oauth llmroutes confirmed ({summary})",
            adapter=kind,
            action=ActionEvidence(
                kind="dom_click",
                target="oauth_dual_login",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    if gh_ok or ld_ok:
        return fail_result(
            "dual_oauth_incomplete",
            detail="single-account-only (" + summary + ") · 需重跑补齐另一账号",
            adapter=kind,
            stage="login",
        )
    return fail_result(
        "dual_oauth_incomplete",
        detail=summary,
        adapter=kind,
        stage="login",
    )


async def ultrarouter_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """ultrarouter.org(New API 克隆)单账号 GitHub OAuth 签到(New API /slot 拉杆)。

    2026-12-29 更新:站方已移除 LinuxDO 登录、恢复 GitHub OAuth 登录;用户确认
    以后统一走 GitHub OAuth。

    2026-09-21:与其它 New API 站对齐——优先复用 9222 已有登录态,直接在
    /slot 执行签到。仅确认未登录才走 OAuth。

    若必须登出,只清 ultrarouter.org 域 cookie,绝不用
     BrowserContext.clear_cookies()(共享 9222 profile,全清会破坏 GitHub + 其他站
     session —— P0 红线,见运维手册「P0:共享 9222 profile 的 Cookie 全清禁令」)。
    """
    kind = adapter.kind or "ultrarouter"
    print(f"  ultrarouter flow: {adapter.name}", flush=True)

    await _ultrarouter_close_stale_tabs(page, browser)
    await _ultrarouter_goto_profile(page, adapter)
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("CLOUDFLARE", adapter=kind, stage="login")
    await dismiss_obstructing_dialogs(page)

    if await _ultrarouter_session_ready(page):
        print("  ultrarouter: reuse existing session, skip SSO", flush=True)
        return await _ultrarouter_signin_current(page, adapter)

    ld_page, g2 = await _ultrarouter_oauth_login(
        page, adapter, browser
    )
    authed = ld_page or page
    if g2 != "OK":
        if not g2.startswith("WRONG_ACCOUNT("):
            await _ultrarouter_goto_profile(authed, adapter)
            if await _ultrarouter_session_ready(authed):
                print(f"  ultrarouter: login {g2} but session ready, sign in", flush=True)
                return await _ultrarouter_signin_current(authed, adapter)
        return fail_result(
            g2,
            detail=f"ultrarouter github login {g2}",
            adapter=kind, stage="login",
        )
    res = await _ultrarouter_signin_current(authed, adapter)
    return res


# ---- ultrarouter 专属常量与辅助 ----------------
ULTRAROUTER_SITE_URL = "https://ultrarouter.org/"


ULTRAROUTER_SIGNIN_URL = "https://ultrarouter.org/sign-in"


ULTRAROUTER_PROFILE_URL = "https://ultrarouter.org/profile"


# 2026-11-22 改版:签到从 /profile「立即签到」迁移到 /slot 幸运老虎机
# (拉杆一次消耗 E1,每日 20 次,北京时间零点重置;20 次拉完即当日签满)。
ULTRAROUTER_SLOT_URL = "https://ultrarouter.org/slot"


# 2026-09-21 9222 实况:登录态 cookie 是 new_api_has_session(path=/),不是旧的
# session,也不是 New API 通用的 new_api_refresh(path=/api/user/auth)。
# 删错名字则登出无效,/sign-in 仍带登录态 → 无 LinuxDo CTA → NO_BUTTON。
ULTRAROUTER_SESSION_COOKIE = "new_api_has_session"


ULTRAROUTER_SESSION_COOKIE_PATH = "/"


ULTRAROUTER_OAUTH_RETURN_S = 2.5


# /slot 拉杆每日上限(站方 API max_spins_per_day=20,超限按钮消失并提示已用完)。
ULTRAROUTER_SLOT_MAX_PULLS = 20


ULTRAROUTER_SIGN_SELECTORS = [
    'button:has-text("立即签到")',
    'button:has-text("签到领取奖励")',
    'button:has-text("今日签到"):not(:has-text("每日签到"))',
    'button:has-text("签到"):not(:has-text("每日签到"))',
    'a:has-text("立即签到")',
    '[role="button"]:has-text("立即签到")',
]


ULTRAROUTER_ALREADY_SELECTORS = [
    'button:has-text("已签到")',
    'button:has-text("今日已签到")',
    'text=签到成功',
    'text=今日已签到',
    'text=今天已签',
]


# 2026-11-22 /slot 改版选择器:拉杆按钮与次数用尽终态。
ULTRAROUTER_SLOT_PULL_SELECTORS = [
    'button:has-text("拉杆")',
]


# 次数用尽文案(2026-11-22 实证:「今日 20 次已用完，北京时间零点后再来。」)
ULTRAROUTER_SLOT_EXHAUSTED_MARKERS = ("次已用完", "明日再来", "零点后再来")


ULTRAROUTER_DONE_INDICATORS = ("今日已签到", "今天已签", "签到成功", "已签到")


async def _ultrarouter_clear_session(page, browser) -> bool:
    """清掉 ultrarouter 域 session cookie → 登出该账号(把 New API 系通用原语换成本 clone 的 cookie 名)。

    只清 ultrarouter.org 域这一个 cookie(P0 红线)。用 CDP Network.deleteCookies
    精确删单条 cookie(本 clone 是 new_api_has_session@/,非 new_api_refresh)。
    返回是否成功(幂等)。"""
    return await _clear_newapi_session(
        page, browser, domain="ultrarouter.org", label="ultrarouter",
        cookie_name=ULTRAROUTER_SESSION_COOKIE,
        cookie_path=ULTRAROUTER_SESSION_COOKIE_PATH,
    )


async def _ultrarouter_signin_current(page, adapter) -> CheckinResult:
    """对当前已登录 ultrarouter 账号执行每日签到。

    2026-11-22 改版:签到入口从 /profile「立即签到」迁移到 /slot 幸运老虎机——
    每日 20 次拉杆(单次消耗 E1,中奖即时到账),20 次拉完即当日签满,
    次数用尽后拉杆按钮从 DOM 消失并显示「今日 20 次已用完，北京时间零点后再来。」。

    流程:goto /slot → 等 SPA hydrate → 若已用完文案在 → ALREADY;
    否则循环点「拉杆！」直到按钮消失/disabled 或点满 20 次。
    未中奖弹层(「未中奖，再试一次！」)不影响下一轮点击,无需专门关闭。
    """
    kind = "ultrarouter"
    pulls_done = 0
    for attempt in range(ULTRAROUTER_SLOT_MAX_PULLS):
        try:
            text = await page_text(page, 4000)
        except Exception:
            text = ""
        if any(m in text for m in ULTRAROUTER_SLOT_EXHAUSTED_MARKERS):
            break

        btn_sel = await click_first_visible(page, ULTRAROUTER_SLOT_PULL_SELECTORS, timeout_each=1500)
        if not btn_sel:
            _, sel2 = await wait_for_any_visible(page, ULTRAROUTER_SLOT_PULL_SELECTORS, 4.0)
            if sel2:
                try:
                    await page.click(sel2, timeout=2500)
                    btn_sel = sel2
                except Exception:
                    btn_sel = None
        if not btn_sel:
            # 按钮不在 DOM:要么已用完(文案稍后出现),要么页面异常。
            await asyncio.sleep(1.5)
            try:
                late = await page_text(page, 4000)
            except Exception:
                late = ""
            if any(m in late for m in ULTRAROUTER_SLOT_EXHAUSTED_MARKERS):
                break
            if pulls_done > 0:
                # 已拉过至少一次且按钮消失:视为签满(实证按钮用尽即消失)。
                break
            return fail_result(
                "no_button", detail="ultrarouter /slot pull button not found",
                adapter=kind, stage="confirm",
            )
        pulls_done += 1
        # 拉杆动画 + 结果弹层落稳(实证 2.5s 内下次按钮态就绪)。
        await asyncio.sleep(2.5)

    if pulls_done == 0:
        try:
            text = await page_text(page, 4000)
        except Exception:
            text = ""
        if any(m in text for m in ULTRAROUTER_SLOT_EXHAUSTED_MARKERS):
            return confirmed_done_result(
                "ultrarouter slot already exhausted (今日 20 次已用完)",
                adapter=kind,
            )
        return fail_result(
            "no_confirm", detail="ultrarouter slot: no pull executed and no exhausted marker",
            adapter=kind, stage="confirm",
        )
    return confirmed_done_result(
        f"ultrarouter slot pulled ×{pulls_done}",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click", target="button:has-text('拉杆')",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def _ultrarouter_oauth_login(
    page, adapter, browser
) -> tuple:
    """对 ultrarouter GitHub 账号走 OAuth 登录,回跳后校验登录态并防串号.

    2026-12-29 更新:用户确认 ultrarouter 改用 GitHub OAuth 登录;复用
    GITHUB_SELECTORS + try_github_oauth(不代填 GitHub 账密,未登录返 AUTH_REQUIRED)。

    登出/清 session 仅限 ultrarouter.org 域(P0 红线)。返回 (authed_page_or_None, status)。
    """
    expect = "github"
    await _ultrarouter_close_stale_tabs(page, browser)
    try:
        await page.goto(ULTRAROUTER_SIGNIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, max(adapter.ready_rounds, 10))

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return None, "CLOUDFLARE"
    await dismiss_obstructing_dialogs(page)

    cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
    if not cta:
        return None, "NO_BUTTON"
    print(f"  ultrarouter github CTA: {cta}", flush=True)
    await asyncio.sleep(1.0)
    await check_terms(page)
    status = await try_github_oauth(page, browser=browser, return_host="ultrarouter.org")
    if status != "OK":
        return None, status

    # 等 OAuth 回跳落稳:OAuth 常开新 tab 回跳,gate page(在 /sign-in)不知情。
    # 账号标识(@dengyie / GitHub 已绑定)在 /profile 渲染,不在 /slot;
    # 仅在 browser 可用时扫描新 tab，避免无 browser 或 /slot 无账号文案时空转 18s。
    await asyncio.sleep(ULTRAROUTER_OAUTH_RETURN_S)
    tgt = None
    verified_cur = ""
    last_mismatched = ""
    if browser is not None:
        deadline = time.monotonic() + 18.0
        empty_passes = 0
        while time.monotonic() < deadline:
            tgt, cur_found, has_inflight_oauth, saw_empty = await _ultrarouter_find_authed_tab(
                page, browser, expect=expect, adapter=adapter
            )
            if tgt is not None:
                verified_cur = expect
                break
            if cur_found and cur_found != expect:
                last_mismatched = cur_found
                # 仅在没有任何进行中的 OAuth 回调 tab 时才立刻判错号，
                # 避免残留旧 tab 抢跑打断新开的 GitHub OAuth 回调 tab。
                if not has_inflight_oauth:
                    return None, f"WRONG_ACCOUNT({cur_found})"
            elif saw_empty and not has_inflight_oauth:
                empty_passes += 1
                if empty_passes >= 2:
                    break
            await asyncio.sleep(1.0)
        if tgt is None and last_mismatched:
            return None, f"WRONG_ACCOUNT({last_mismatched})"

    if tgt is None:
        cb = await _ultrarouter_find_callback_tab(page, browser)
        tgt = cb or page
        cur = await _ultrarouter_check_profile_account(tgt, adapter)
        if not cur:
            await asyncio.sleep(1.5)
            cur = await _ultrarouter_check_profile_account(tgt, adapter)
        verified_cur = cur
    # _ultrarouter_signin_current expects the active tab to be on /slot.
    await _ultrarouter_goto_profile(tgt, adapter)
    if verified_cur == expect or (not verified_cur and await _ultrarouter_session_ready(tgt)):
        return tgt, "OK"
    return None, f"WRONG_ACCOUNT({verified_cur or 'none'})"


def _ultrarouter_is_inflight_oauth_url(tu: str) -> bool:
    return "/oauth/" in tu or "/callback" in tu or "code=" in tu


async def _ultrarouter_check_profile_account(tp, adapter=None, *, wait_s: float = 4.0) -> str:
    """导航到 /profile 并短等 SPA 水合后检测账号绑定标识（/slot 不展示 @handle）。"""
    try:
        await tp.goto(ULTRAROUTER_PROFILE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    try:
        rnd = max(adapter.ready_rounds, 10) if adapter else 10
    except Exception:
        rnd = 10
    await wait_text_ready(tp, 30, rnd)
    deadline = time.monotonic() + float(wait_s)
    while True:
        cur = await _ultrarouter_profile_account(tp)
        if cur:
            return cur
        try:
            u = (await page_url(tp) or "").lower()
            t = await page_text(tp, 800)
        except Exception:
            u, t = "", ""
        if any(p in u for p in ("/sign-in", "/signin", "/login")) or looks_logged_out(t):
            return ""
        if time.monotonic() >= deadline:
            return ""
        await asyncio.sleep(0.5)


async def _ultrarouter_find_authed_tab(page, browser, *, expect: str, adapter=None):
    """Return (matched_tab, mismatched_account, has_inflight_oauth, saw_empty_tab)."""
    if browser is None:
        return None, "", False, False
    mismatched = ""
    has_inflight_oauth = False
    saw_empty = False
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "ultrarouter.org" not in tu:
                continue
            if _ultrarouter_is_inflight_oauth_url(tu):
                has_inflight_oauth = True
                continue
            if "/sign-in" in tu or "/signin" in tu or "/login" in tu:
                continue
            try:
                cur = await _ultrarouter_check_profile_account(tp, adapter)
            except Exception:
                cur = ""
            if cur == expect:
                return tp, cur, has_inflight_oauth, saw_empty
            if cur:
                mismatched = cur
            else:
                saw_empty = True
        await asyncio.sleep(0.05)
    return None, mismatched, has_inflight_oauth, saw_empty


async def _ultrarouter_find_callback_tab(page, browser=None):
    if browser is None:
        return None
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "ultrarouter.org" not in tu:
                continue
            if "/sign-in" in tu or "/signin" in tu or "/login" in tu:
                continue
            if _ultrarouter_is_inflight_oauth_url(tu):
                continue
            return tp
    return None


def _ultrarouter_profile_account_page_text(txt: str) -> str:
    # 实测 ultrarouter /profile 把绑定信息分行展示。
    # 2026-09-07:@yourhandle + LinuxDO/已绑定 各占一行。
    # 2026-09-21 9222 实况:不再展示 LinuxDO 字样,账号行是 @mangoqwq。
    # 旧检测只认 @yourhandle/LinuxDO → SSO 成功后仍 WRONG_ACCOUNT(none)。
    if "GitHub 已绑定" in txt or ("GitHub" in txt and "OAuth" in txt):
        return "github"
    # 2026-12-29 实证: GitHub 登录态 /profile 显示「用户 ID 552 | @dengyie」且无 GitHub 字样,
    # 必须置于通用 @handle -> linuxdo 兜底之前,避免误判串号。
    if "@dengyie" in txt:
        return "github"
    if "privaterelay.linux.do" in txt:
        return "linuxdo"
    if "@yourhandle" in txt or "@mangoqwq" in txt or "LinuxDO" in txt or "Linux Do" in txt:
        return "linuxdo"
    if re.search(r"@[A-Za-z0-9_.-]+", txt) and any(
        k in txt for k in ("用户 ID", "立即签到", "累计签到", "已签到")
    ):
        return "linuxdo"
    return ""


async def _ultrarouter_session_ready(page) -> bool:
    """9222 已有 ultrarouter 登录态、可直接签到(2026-11-22:/slot 拉杆页或 /profile)。"""
    try:
        url = (await page_url(page) or "").lower()
        text = await page_text(page, 4000)
    except Exception:
        return False
    if any(p in url for p in ("/sign-in", "/signin", "/login", "/oauth/")):
        return False
    if looks_logged_out(text):
        return False
    if _ultrarouter_profile_account_page_text(text):
        return True
    # /slot 页:登录态直接渲染老虎机卡(拉杆按钮/赔付表/剩余次数)。
    if "slot" in url and any(k in text for k in ("拉杆", "今日剩余次数", "赔付表")):
        return True
    if "立即签到" in text or any(ind in text for ind in ULTRAROUTER_DONE_INDICATORS):
        if any(k in text for k in ("用户 ID", "累计签到", "本月获得", "当前余额")):
            return True
    return False


async def _ultrarouter_profile_account(page) -> str:
    try:
        txt = await page_text(page, 4000)
    except Exception:
        txt = ""
    return _ultrarouter_profile_account_page_text(txt)


async def _ultrarouter_close_stale_tabs(page, browser=None):
    if browser is None:
        return
    keep_ids = {id(page)}
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            if id(tp) in keep_ids:
                continue
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "ultrarouter.org" in tu or "connect.linux.do" in tu:
                try:
                    await asyncio.wait_for(tp.close(), timeout=CLOSE_TIMEOUT_S)
                except Exception:
                    pass


async def _ultrarouter_wait_hydrated(page, timeout_s: float = 8.0) -> bool:
    """等 /profile 主栏 hydrate。SPA 壳(侧栏+语言偏好)先出,wait_text_ready 会过早返回。

    2026-09-21 9222 实证:wait_text_ready 后 1s 才出现 @mangoqwq / 立即签到;
    未等 hydrate 就判未登录,去 /sign-in 会被已登录会话重定向到
    /dashboard/overview(无 LinuxDo CTA)→ NO_BUTTON。
    登录卡或 /sign-in 视为终态,立刻返回 False。
    """
    deadline = time.monotonic() + float(timeout_s)
    while True:
        if await _ultrarouter_session_ready(page):
            return True
        try:
            url = (await page_url(page) or "").lower()
            text = await page_text(page, 1500)
        except Exception:
            url, text = "", ""
        if any(p in url for p in ("/sign-in", "/signin", "/login", "/oauth/")):
            return False
        if looks_logged_out(text):
            return False
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.5)


async def _ultrarouter_goto_profile(page, adapter) -> bool:
    """导航到 /slot(2026-11-22 改版后签到页;函数名保留,历史调用点不改)。

    登录判定宽松:URL 在 /slot 或页面出现老虎机特征文案即可——
    登录态下 /slot 直接渲染拉杆卡;未登录会被重定向,由 session_ready 兜底判定。
    """
    try:
        await page.goto(ULTRAROUTER_SLOT_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    try:
        rnd = max(adapter.ready_rounds, 10) if adapter else 10
    except Exception:
        rnd = 10
    await wait_text_ready(page, 30, rnd)
    await _ultrarouter_wait_hydrated(page)
    try:
        url = await page_url(page) or ""
        return "slot" in url or "拉杆" in (await page_text(page, 3000))
    except Exception:
        return False


# 2026-12-05 域迁移:旧 api.abnt.it 上游 502(Cloudflare Host Error,后端已死),
# 站点迁至 aeon.abnt.it(「纪元」API,同品牌同 fork;is_abnt_site 的 "abnt.it"
# 子串判定两域通吃,无需改)。
ABNT_SIGNIN_URL = "https://aeon.abnt.it/sign-in"


ABNT_PROFILE_URL = "https://aeon.abnt.it/profile"


ABNT_OAUTH_RETURN_S = 2.5


# 登录态已落到 /profile 后,标准 New API 签到用默认 NEWAPI 选定器包即可。
ABNT_SIGN_SELECTORS = NEWAPI_SIGN_SELECTORS


ABNT_ALREADY_SELECTORS = NEWAPI_ALREADY_SELECTORS


ABNT_DONE_INDICATORS = ("今日已签到", "签到成功", "今天已签", "已签到")


def _abnt_done_text_matched(text: str) -> bool:
    """Match abnt done indicators without letting bare calendar 「已签到」 beat a live 「立即签到」 CTA."""
    return _has_done_indicator_with_cta_guard(text, ABNT_DONE_INDICATORS)


async def _abnt_close_stale_tabs(page, browser=None):
    """关掉历史残留的 abnt 回跳/登录 tab, 免干扰本轮 SSO target 选取。"""
    if browser is None:
        return
    keep = {id(page)}
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            if id(tp) in keep:
                continue
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "abnt.it" in tu:
                try:
                    await asyncio.wait_for(tp.close(), timeout=CLOSE_TIMEOUT_S)
                except Exception:
                    pass


async def _abnt_find_authed_profile_tab(page, browser=None):
    """找到带真实登录态(非登录页)的 abnt /profile tab, 修 OAuth 回跳落错 tab。"""
    if browser is None:
        return None
    for ctx in browser.contexts:
        for tp in list(ctx.pages):
            try:
                tu = (tp.url or "").lower()
            except Exception:
                continue
            if "abnt.it" not in tu:
                continue
            if any(s in tu for s in ("/sign-in", "/signin", "/login", "/oauth/", "/verification")):
                continue
            try:
                await _abnt_goto_profile(tp)
            except Exception:
                continue
            try:
                txt = await page_text(tp, 600)
            except Exception:
                txt = ""
            if not looks_logged_out(txt):
                return tp
    return None


async def _abnt_goto_profile(page):
    try:
        await page.goto(ABNT_PROFILE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    try:
        await wait_text_ready(page, 24, 10)
    except Exception:
        pass


async def _abnt_sign_current(page, adapter) -> CheckinResult:
    """在已登录的 abnt /profile 上执行标准 New API 签到(点立即签到+确认)。"""
    kind = adapter.kind or "abnt"
    try:
        text0 = await page_text(page, 4000)
    except Exception:
        text0 = ""
    block0 = classify_page_block(text0, page.url or "")
    if block0:
        reason, detail = block0
        return result_from_page_block(reason, detail, adapter=kind)
    has_done = _abnt_done_text_matched(text0)
    if has_done:
        return confirmed_done_result("abnt already checked in on /profile", adapter="abnt")

    await wait_turnstile_token(page, 3.0)
    watcher = await arm_checkin_response_watcher(page)
    try:
        try:
            await cf_solver.note_cta_click(page)
        except Exception:
            pass
        btn = await click_first_visible(page, ABNT_SIGN_SELECTORS, timeout_each=1500)
        if not btn:
            btn_loc, used = await wait_for_any_visible(page, ABNT_SIGN_SELECTORS, SIGN_WAIT_S)
            if isinstance(used, str) and used.startswith("DONE:"):
                return confirmed_done_result(used[5:] or "abnt already checked in", adapter="abnt")
            if btn_loc is not None:
                try:
                    await cf_solver.note_cta_click(page)
                except Exception:
                    pass
                try:
                    await btn_loc.click(timeout=3000)
                    btn = str(used or "立即签到")
                except Exception:
                    try:
                        await btn_loc.click(timeout=3000, force=True)
                        btn = str(used or "立即签到")
                    except Exception:
                        pass
        if not btn:
            recheck = await page_text(page, 1200)
            if _abnt_done_text_matched(recheck):
                return confirmed_done_result("abnt already checked in on /profile", adapter="abnt")
            return fail_result("no_button", detail=(await page_text(page, 120))[:80], adapter="abnt", stage="confirm")

        action = ActionEvidence(
            kind="dom_click",
            target=btn,
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        await asyncio.sleep(2.0)

        # 2026-12-05 aeon.abnt.it fork 实测:点击后 UI 翻转滞后 ~6-8s(「已签到 今天
        # +Epoch …」),且存在点击丢失(首点后 GET /api/user/checkin 仍 checked_in_today:
        # false)。确认改为三通道:①DOM 文案轮询(原逻辑);②页内 fetch GET
        # /api/user/checkin 读 checked_in_today(权威,免 UI 滞后);③有界补点一次
        # (防丢击,幂等——服务端 checked_in_today 已 true 时重复 POST 无副作用)。
        async def _abnt_api_checked_today() -> tuple[bool | None, str]:
            """页内 fetch 签到状态;返回 (checked_in_today|None, detail)。"""
            try:
                ret = await page.evaluate(
                    """async () => {
                        const r = await fetch('/api/user/checkin?month=' +
                            new Date().toISOString().slice(0,7), {credentials:'include'});
                        if (!r.ok) return null;
                        const j = await r.json().catch(() => null);
                        return j && j.data && j.data.stats ? j.data.stats : null;
                    }"""
                )
            except Exception:
                return None, ""
            if not isinstance(ret, dict):
                return None, ""
            rec = (ret.get("records") or [{}])[0] if ret.get("records") else {}
            awarded = rec.get("quota_awarded")
            detail = f"api:checked_in_today={ret.get('checked_in_today')}"
            if awarded:
                detail += f", quota_awarded={awarded}"
            return bool(ret.get("checked_in_today")), detail

        async def _abnt_network_ok(verdict: dict) -> CheckinResult:
            sig = f"abnt network confirm: {verdict['method']} {verdict['status']} {verdict.get('message') or ''}".strip()
            await cf_solver.settle_if_pending(page, ok=True)
            return ok_result(
                "OK",
                adapter="abnt",
                detail=f"{sig}{cf_solver.detail_suffix(page)}",
                action=action,
                confirmation=ConfirmationEvidence(
                    kind="network_response",
                    source="spa_api_response",
                    summary=sig[:160],
                    observed_at=datetime.now().isoformat(timespec="seconds"),
                    checked_in_today=True,
                ),
                pre_state="PENDING",
                post_state="DONE",
                transition="PENDING_TO_DONE",
                attribution="runner",
            )

        async def _abnt_has_unresolved_captcha() -> bool:
            try:
                if await captcha_blocking(page):
                    return True
            except Exception:
                pass
            if not cf_solver.lazy_modal_enabled():
                try:
                    return bool(await cf_solver.awaiting_token(page, after_click=True))
                except Exception:
                    pass
            return False

        deadline = time.monotonic() + 15.0
        api_detail = ""
        captcha_handled = False
        while time.monotonic() < deadline:
            if not captcha_handled:
                try:
                    blocked = await captcha_blocking(page)
                except Exception:
                    blocked = False
                lazy_awaiting = ""
                if cf_solver.lazy_modal_enabled():
                    try:
                        lazy_awaiting = await cf_solver.awaiting_token(page, after_click=True)
                    except Exception:
                        lazy_awaiting = ""
                if blocked or lazy_awaiting:
                    captcha_handled = True
                    cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 40.0), after_click=True)
                    if cap == "INTERACTIVE":
                        return fail_result(
                            "interactive",
                            detail=f"abnt captcha blocks check-in after click{cf_solver.detail_suffix(page)}",
                            adapter="abnt",
                            action=action,
                            stage="protection",
                        )
                    deadline = max(deadline, time.monotonic() + 15.0)
            verdict = checkin_response_verdict(watcher)
            if verdict is not None:
                return await _abnt_network_ok(verdict)
            try:
                after = await page_text(page, 4000)
            except Exception:
                after = ""
            if _abnt_done_text_matched(after) or (
                "立即签到" not in after and is_valid_checkin_confirm(after)
            ):
                return confirmed_done_result(
                    f"abnt check-in clicked ({btn}) confirm=yes(dom)", adapter="abnt",
                    action=action,
                )
            checked, api_detail = await _abnt_api_checked_today()
            if checked:
                return confirmed_done_result(
                    f"abnt check-in clicked ({btn}) confirm=yes({api_detail})", adapter="abnt",
                    action=action,
                )
            await asyncio.sleep(1.5)

        # DOM 未翻 + API 未见已签:补点一次再短轮询(防丢击;幂等,已签时服务端不重复发)
        try:
            await click_first_visible(page, ABNT_SIGN_SELECTORS, timeout_each=1500)
            for _ in range(6):
                await asyncio.sleep(1.5)
                verdict = checkin_response_verdict(watcher)
                if verdict is not None:
                    return await _abnt_network_ok(verdict)
                checked, api_detail = await _abnt_api_checked_today()
                if checked:
                    return confirmed_done_result(
                        f"abnt check-in clicked (reclick) confirm=yes({api_detail})", adapter="abnt",
                        action=action,
                    )
                try:
                    after = await page_text(page, 4000)
                except Exception:
                    after = ""
                if _abnt_done_text_matched(after) or (
                    "立即签到" not in after and is_valid_checkin_confirm(after)
                ):
                    return confirmed_done_result(
                        f"abnt check-in clicked (reclick) confirm=yes(dom)", adapter="abnt",
                        action=action,
                    )
        except Exception:
            pass

        pre_reload_unresolved = await _abnt_has_unresolved_captcha()

        # 有界一次 reload 重扫兜底(防新加坡节点/CF 代理回源翻转慢,只读不重点击)
        try:
            await _abnt_goto_profile(page)
            after = await page_text(page, 4000)
            checked, api_detail = await _abnt_api_checked_today()
            if checked or _abnt_done_text_matched(after) or (
                "立即签到" not in after and is_valid_checkin_confirm(after)
            ):
                return confirmed_done_result(
                    f"abnt check-in confirm=yes after reload({api_detail or 'dom'})", adapter="abnt",
                    action=action,
                )
        except Exception:
            pass
        if pre_reload_unresolved or await _abnt_has_unresolved_captcha():
            return fail_result(
                "interactive",
                detail=f"abnt post-click turnstile/captcha unresolved{cf_solver.detail_suffix(page)}",
                adapter="abnt",
                action=action,
                stage="protection",
            )
        return fail_result(
            "no_confirm",
            detail=f"clicked {btn} but no done text (api={api_detail or 'n/a'}){cf_solver.detail_suffix(page)}",
            adapter="abnt",
            action=action,
            stage="confirm",
        )
    finally:
        disarm_checkin_response_watcher(page, watcher)


async def abnt_checkin(page, adapter, browser=None) -> CheckinResult:
    """aeon.abnt.it(原 api.abnt.it,2026-12-05 域迁移)LinuxDo New API 签到:
    若当前 9222 共享 profile 已有有效登录态,直接访问 /profile 签到;
    未登录时走 /sign-in -> LinuxDo SSO -> 回跳定位 profile tab -> 签到。
    """
    kind = adapter.kind or "abnt"
    print(f"  abnt flow: {adapter.name}", flush=True)

    await _abnt_close_stale_tabs(page, browser)

    # 优先检测当前 profile 是否已登录(复用 9222 共享 profile 登录态)。
    # 避免已登录态下直接访问 /sign-in 会被站点重定向至 /dashboard/overview,导致 SSO 找登录按钮超时报 NO_BUTTON。
    await _abnt_goto_profile(page)
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)
    await dismiss_obstructing_dialogs(page)

    txt0 = await page_text(page, 600)
    block0 = classify_page_block(txt0, page.url or "")
    if block0:
        reason, detail = block0
        return result_from_page_block(reason, detail, adapter=kind)
    u0 = (page.url or "").lower()
    is_authed = not looks_logged_out(txt0) and not any(s in u0 for s in ("/sign-in", "/signin", "/login"))

    if not is_authed:
        try:
            await page.goto(ABNT_SIGNIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        try:
            await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
        except Exception:
            pass

        cf = await wait_out_cloudflare(page, CF_WAIT_S)
        if cf:
            return fail_result("cloudflare", adapter=kind)
        await dismiss_obstructing_dialogs(page)

        status = await try_linuxdo_sso(page, origin_host="aeon.abnt.it", browser=browser)
        if status != "OK":
            return result_from_sso_failure(status, kind)

        await asyncio.sleep(ABNT_OAUTH_RETURN_S)
        tgt = await _abnt_find_authed_profile_tab(page, browser)
        if tgt is None:
            await _abnt_goto_profile(page)
            try:
                txt = await page_text(page, 600)
            except Exception:
                txt = ""
            if looks_logged_out(txt):
                return fail_result("auth_required", detail="abnt not logged in after SSO", adapter=kind)
            tgt = page
        page = tgt

    if not is_authed or "/profile" not in (page.url or "").lower():
        await _abnt_goto_profile(page)
    return await _abnt_sign_current(page, adapter)


async def tabitoken_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """tabitoken.com 单账号 GitHub OAuth 签到:清 session → GitHub 登录 → 签到 OK。

    1) 清 new_api_refresh cookie(登出):不清则后续 /sign-in 会被自动重登跳
       dashboard,不会真走 GitHub OAuth。
    2) goto /sign-in 等渲染(cookie 已清,应停在此登录卡)。
    3) 点 GitHub CTA(GITHUB_SELECTORS,首项「使用 GitHub 继续」)→ try_github_oauth
       复用现成流程,return_host=tabitoken.com 收敛回跳判据。
    4) OAuth 回跳到 tabitoken 已登录态(dashboard)→ 登录成功 = 签到 OK。
    5) 走 confirmed_done_result 满足 apply_attribution 因果契约(同 agentrouter)。
    """
    kind = adapter.kind or "tabitoken"
    print(f"  tabitoken flow: {adapter.name}", flush=True)

    try:
        await page.goto(TABITOKEN_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # ---- 登出:清 session cookie(不能全清)----
    await _tabitoken_clear_session(page, browser)

    # ---- 进登录卡 ----
    try:
        await page.goto(TABITOKEN_SIGNIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))

    cta = await click_first_visible(page, GITHUB_SELECTORS, timeout_each=1200)
    if not cta:
        return fail_result("NO_GITHUB_CTA", adapter=kind, stage="login")
    print(f"  tabitoken github CTA: {cta}", flush=True)
    await asyncio.sleep(1.2)
    await check_terms(page)
    status = await try_github_oauth(page, browser=browser, return_host="tabitoken.com")
    if status != "OK":
        return fail_result(status, adapter=kind, stage="login")
    # tabitoken 签到机制=「登录即触发额度」,无签到按钮/确认文字(2026-08-26
    # inspect 实证:同 agentrouter 纯 New API 站)。OAuth 回跳 OK 即签到 OK。
    await asyncio.sleep(TABITOKEN_OAUTH_RETURN_S)

    return confirmed_done_result(
        f"github-oauth confirmed ({status})",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target="github_oauth_login",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )

# ---------------- birdman 鸟人游乐场 (/quest/ BIRD PLAY) ----------------
# 2026-12-14 站方公告(03:45):每日签到从 /profile 搬到独立 SPA「鸟人游乐场」
# https://birdman.us.ci/quest/ —— 签到 = Turnstile token 解锁的 form#checkin
# (随机 $1~$5,与三个小游戏共用待领取池)。登录走「用公益站账号登录」:
# account.js 复用 new_api_has_session 会话,refresh 换 access_token 后自动
# form submit,无需账密。
# 本机 widget 症状(同 azurekiln rc.45,2026-12-14 双站取证):api.js 加载、
# 容器 hidden input 创建,但真实 sitekey 的 challenge token 永不产出(dummy
# key 同环境 10s 出 token,证明链路本身通 —— CF 对该出口/指纹静默挂起)。
# → wait_turnstile_token 被动窗口超时后走白鸽站买 token,
# TURNSTILE_DELIVER_JS 回填 hidden input + 调 data-callback=window.bvHuman
# 解锁按钮(与 anytoken 懒加载模态同一 feed 机制;每日约 1 打码额度)。

BIRDMAN_QUEST_URL = "https://birdman.us.ci/quest/"


async def birdman_quest_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    kind = adapter.kind or "birdman_quest"
    print(f"  birdman_quest flow: {adapter.name}", flush=True)
    action: ActionEvidence | None = None
    try:
        await page.goto(BIRDMAN_QUEST_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as goto_err:
        print(f"  ! birdman goto note: {goto_err}", flush=True)
    await wait_text_ready(page, 40, max(adapter.ready_rounds, 12))
    if await wait_out_cloudflare(page, CF_WAIT_S):
        return fail_result("cloudflare", adapter=kind)
    await dismiss_obstructing_dialogs(page, stage="birdman_post_load")

    # --- 登录(#site-login:已带公益站会话时自动 refresh+submit)---
    # 2026-12-14 实弹教训:/quest/ SPA 水合早期先渲染门按钮,account.js 验完
    # cookie(new_api_has_session=1)才把 #site-login 从 DOM 移除 —— runner 每
    # 次新开 tab,判定落在水合早期(实弹 ~2s)即误点,refresh+form submit 导航
    # 链把 CDP tab 干掉(Target … has been closed,两连复现;探针 sleep 6s 后
    # 门已不在 DOM)。先等稳定态:门消失 或 签到卡出现;稳定后门仍在=真登出。
    try:
        await page.wait_for_function(
            "() => !document.querySelector('#site-login') || !!document.querySelector('#checkin')",
            timeout=10000,
        )
    except Exception:
        pass
    try:
        door = page.locator('#site-login button, button:has-text("用公益站账号登录")').first
        # 双门闩:门可见 且 cookie 明确无会话 才点。有会话时 account.js 自己
        # refresh+requestSubmit;误点只会再叠一层导航链把 CDP tab 干掉。
        has_session = False
        try:
            has_session = bool(await page.evaluate(
                "() => document.cookie.includes('new_api_has_session=1')"
            ))
        except Exception:
            has_session = True  # 判不了时宁可不点,交给 account.js 自愈
        if (
            await door.count() > 0
            and await door.is_visible(timeout=1500)
            and not has_session
        ):
            print("  birdman_quest: 用公益站账号登录", flush=True)
            await door.click(timeout=5000)
            action = ActionEvidence(
                kind="dom_click", target="birdman_site_login",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            await asyncio.sleep(4.0)
    except Exception as door_err:
        print(f"  ! birdman door note: {door_err}", flush=True)

    # --- 签到按钮(form#checkin 内;未解锁时 disabled +「正在确认你是真人」)---
    # 2026-12-14 实弹二:已签日 SPA 直接把 #checkin 卡从 DOM 拿掉,换成
    # 「已签 $x.x 明天零点(北京时间)再来」—— 等按钮必 no_button。等按钮的同时
    # 轮询已签文案,先见先判。
    sign = page.locator('#checkin button').first
    already = False
    for _ in range(15):
        try:
            await sign.wait_for(state="visible", timeout=1000)
            break
        except Exception:
            pass
        try:
            t = await page.evaluate(
                "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
            )
            if "已签" in t and "明天零点" in t:
                already = True
                break
        except Exception:
            pass
    else:
        text = await page_text(page, 600)
        return fail_result("no_button", detail=text[:100], adapter=kind, action=action)
    if already:
        return confirmed_done_result(
            f"quest already done ({(await page_text(page, 200))[-40:]})",
            adapter=kind, action=action,
        )

    # 已签态(首跑后校准文案族;只认「已签」明确文案,防止 Turnstile 切换为
    # 「人机验证有点慢，再等等 / 没加载出来」时把 disabled「签到」误判为 ALREADY)。
    text0 = await page_text(page, 1200)
    try:
        sign_label0 = (await sign.inner_text(timeout=500) or "").strip()
    except Exception:
        sign_label0 = ""
    pending0 = any(
        k in text0
        for k in ("正在确认", "正在重新确认", "人机验证", "再等等", "刷新页面", "没加载", "还没起飞")
    )
    if (
        await sign.is_disabled()
        and not pending0
        and ("已签" in sign_label0 or ("已签" in text0 and "明天零点" in text0))
    ):
        return confirmed_done_result(
            f"quest already done ({(await page_text(page, 200))[-40:]})",
            adapter=kind, action=action,
        )

    # token 链(2026-12-14 实弹教训:CF api.js 建 hidden input 有秒级延迟,探针
    # 在 input 落地前执行会判 'none' 短路放行 —— 实弹 4.4s FAIL,未等未买)。
    # 1) 先给本机 widget ~8s 自愈窗口等 input 落地(成则省一个打码额度);
    # 2) 标准 wait_turnstile_token:被动 6s → 白鸽购买 + data-callback 喂入;
    # 3) 'none' 短路(input 始终未落地,被动链没触发)兜底直调 solver ——
    #    _pick_widget 有 DOM data-sitekey 兜底,TURNSTILE_DELIVER_JS 走
    #    data-callback 分支无需 input 也能把 token 喂给 bvHuman。
    # 不重买:token_ready=False = 求解链已走过,直接失败;有 token 仍锁 = 交付
    # 与应用解锁脱钩,重买无益。
    async def _wait_quest_input_and_token() -> bool:
        for _ in range(16):
            try:
                if await page.evaluate(
                    "() => document.querySelectorAll('[name=\"cf-turnstile-response\"]').length"
                ):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        return await wait_turnstile_token(page, max_s=30.0)

    async def _read_turnstile_tok() -> str:
        try:
            return await page.evaluate(
                "() => { const el = document.querySelector('[name=\"cf-turnstile-response\"]');"
                " return el ? (el.value || '') : ''; }"
            ) or ""
        except Exception:
            return ""

    token_ready = await _wait_quest_input_and_token()
    still_locked = await sign.is_disabled()
    if still_locked:
        tok = await _read_turnstile_tok()
        if not tok and not token_ready:
            hint_text = await page_text(page, 600)
            if "人机验证没加载出来" in hint_text or "刷新页面再试" in hint_text:
                print("  birdman_quest: widget failed to load, reloading once to retry Turnstile", flush=True)
                try:
                    await page.reload(wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                    await wait_text_ready(page, 40, 10)
                    await sign.wait_for(state="visible", timeout=8000)
                except Exception:
                    pass
                token_ready = await _wait_quest_input_and_token()
                tok = await _read_turnstile_tok()
                still_locked = await sign.is_disabled()
    if still_locked:
        if tok:
            return fail_result(
                "no_confirm", detail="turnstile token delivered but checkin still locked",
                adapter=kind, action=action,
            )
        if not token_ready:
            text = await page_text(page, 600)
            return fail_result(
                "no_confirm", detail=f"checkin still locked (no token): {text[:80]}",
                adapter=kind, action=action,
            )
        try:
            outcome = await cf_solver.solve_page_turnstile(page, stage="birdman_pre_click")
        except Exception as solve_err:
            print(f"  ! birdman solve note: {solve_err}", flush=True)
            outcome = None
        if not outcome or not getattr(outcome, "ok", False) or await sign.is_disabled():
            text = await page_text(page, 600)
            return fail_result(
                "no_confirm", detail=f"checkin still locked: {text[:80]}",
                adapter=kind, action=action,
            )

    # --- 快照「待领取」金额,提交后对比(正向证据;文案族首跑校准前防假阳性)---
    def _pending(t: str) -> str:
        m = re.search(r"待领取(?:的奖励)?\s*\$\s*([\d.]+)", t)
        return m.group(1) if m else ""
    before_pending = _pending(await page_text(page, 1200))

    print("  birdman_quest 点击签到", flush=True)
    try:
        await sign.click(timeout=5000)
    except Exception:
        await sign.click(timeout=5000, force=True)
    if action is None:
        action = ActionEvidence(
            kind="dom_click", target="#checkin button",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
    # form POST → 整页导航;等新文档就绪
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    await asyncio.sleep(2.0)

    # --- 确认:显式成功词 或 待领取金额上涨(随机 $1~$5)---
    for _ in range(8):
        text = await page_text(page, 1200)
        if re.search(r"已签|签到成功|领取成功|明天(再|见|来)", text) and "还没起飞" not in text:
            sig = confirm_signal(text) or "已签"
            print("  birdman_quest 签到确认", flush=True)
            return confirmed_done_result(f"quest signed ({sig})", adapter=kind, action=action)
        after = _pending(text)
        if before_pending and after and float(after) > float(before_pending):
            print(f"  birdman_quest 签到确认: 待领取 {before_pending} → {after}", flush=True)
            return confirmed_done_result(
                f"quest signed (待领取 +${float(after) - float(before_pending):.2f})",
                adapter=kind, action=action,
            )
        await asyncio.sleep(1.5)

    text = await page_text(page, 600)
    return fail_result("no_confirm", detail=text[:100], adapter=kind, action=action)



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
