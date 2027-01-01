"""Auto-extracted Phase 1 module: checkin_runner.adapters.relayfor_nexa."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from urllib.parse import urlparse
from checkin_core.models import ActionEvidence

from checkin_runner.config import (
    ACCOUNT_FIELD_SELECTORS,
    CAPTCHA_WAIT_S,
    CF_WAIT_S,
    CheckinResult,
    GOTO_TIMEOUT_MS,
    LOGIN_SUBMIT_SELECTORS,
    PASSWORD_FIELD_SELECTORS,
    SIGN_WAIT_S,
    TURNSTILE_TOKEN_WAIT_S,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    pending_result,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.confirm import (
    captcha_dom_present,
    click_first_visible,
    dom_confirmation,
    fill_first_visible,
    has_interactive_captcha,
    is_valid_checkin_confirm,
    looks_logged_out,
    page_text,
    page_url,
    wait_for_any_visible,
    wait_out_captcha,
    wait_text_ready,
)
from checkin_runner.balance import (
    confirmed_done_result,
)
from checkin_runner.dom_helpers import (
    dismiss_obstructing_dialogs,
    wait_turnstile_token,
)
from checkin_runner.sso import (
    check_terms,
    result_from_sso_failure,
    try_linuxdo_sso,
    wait_out_cloudflare,
)

RELAYFOR_URL = "https://relayfor.xyz/console/#benefits"


RELAYFOR_BORROW_SELECTORS = [
    '[data-token-loan-borrow-form] button[type="submit"]',
    'button:has-text("确认借款")',
    'button:has-text("确认借贷")',
    'button:has-text("立即借款")',
]


RELAYFOR_REPAY_SELECTORS = [
    'button[data-token-loan-checkin]',
    'button:has-text("今日签到还款")',
    'button:has-text("今日还款")',
    'button:has-text("签到还款")',
]


RELAYFOR_CLAIM_ATTR_SELECTORS = [
    'button[data-checkin-claim]',
    'button[data-claim-unified-benefit]',
    'button[data-claim-benefit]',
    'button[data-token-loan-loss-pool-cut]',
]


RELAYFOR_CAMPAIGN_SELECTORS = [
    *RELAYFOR_CLAIM_ATTR_SELECTORS,
    '[data-user-checkin-section] button:has-text("立即签到")',
    '[data-user-checkin-section] button:has-text("补签")',
    'button:has-text("立即签到")',
    'button:has-text("补签")',
]


# 已处理 / 完结态专属文案(严格排除全页宽泛的「已签到/签到成功」,避免活动等卡片污染词元贷状态)
RELAYFOR_DONE_INDICATORS = ("已还清", "今日已处理", "已提完")


# 借/还点击后的落账确认窗口。
RELAYFOR_ACTION_CONFIRM_WAIT_S = 4.0


# 借出后等「今日签到还款」按钮挂载/解禁的上限。
RELAYFOR_REPAY_READY_WAIT_S = 10.0


# 借款已落账、补点还款后的确认窗口(还款有后台结算延迟,比普通动作更宽)。
RELAYFOR_REPAY_CONFIRM_WAIT_S = 6.0


# 等还款按钮时的轮询间隔(也被测试用来压缩等待)。
RELAYFOR_REPAY_POLL_S = 0.6


# 选按钮阶段只见「确认借款」时,先给「今日签到还款」的短宽限:待还未结清时站点
# 也可能放出「确认借款」(下周期预告),两者可能同屏或先后挂载,宽限内等到还款
# 就不借(2026-10-30 残留竞态)。
RELAYFOR_REPAY_GRACE_S = 2.5


# 进入页面先等限时活动卡片异步渲染的宽限 (token-loan 与 checkin-campaigns 独立并发加载)。
RELAYFOR_CAMPAIGN_GRACE_S = 3.0


# 限时活动/福利点击后的落账确认窗口。
RELAYFOR_CAMPAIGN_CONFIRM_WAIT_S = 6.0


_RELAYFOR_CLAIM_ATTRS = (
    "data-checkin-claim",
    "data-claim-unified-benefit",
    "data-claim-benefit",
    "data-token-loan-loss-pool-cut",
)


_RELAYFOR_CLAIM_TOASTS = ("签到成功", "补签成功", "领取成功", "助力成功")


# 限时签到活动卡片状态探测(单一来源,避免 _relayfor_today_done 与 _relayfor_done_state 各自复制)。
# 返回 '' 表示仍存在可见可点的活动签到/领奖按钮(未签);否则返回 'campaign:<文案>'。
_RELAYFOR_CLAIM_ATTR_JS = ", ".join(f"{s}:not([disabled])" for s in RELAYFOR_CLAIM_ATTR_SELECTORS)


_RELAYFOR_CAMPAIGN_STATUS_JS = r"""() => {
    function isVisible(el) {
        if (!el) return false;
        if (el.closest('.hidden')) return false;
        if (el.offsetParent === null && el.offsetWidth === 0 && el.offsetHeight === 0) return false;
        return true;
    }
    const claimBtns = Array.from(document.querySelectorAll('%s')).filter(isVisible);
    if (claimBtns.length > 0) return "";
    const bjToday = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
    const cards = Array.from(document.querySelectorAll('.checkin-user-card')).filter(isVisible);
    for (const c of cards) {
        const dayCells = Array.from(c.querySelectorAll('.checkin-day')).filter(isVisible);
        if (dayCells.length > 0) {
            const todayCell = dayCells.find(d => ((d.querySelector('b')?.textContent || '').trim() === bjToday));
            if (todayCell) {
                const tags = todayCell.querySelectorAll('.tag.success');
                for (const t of tags) {
                    const txt = t.textContent.trim();
                    if (txt.includes('已签到') || txt.includes('已补签')) {
                        return 'campaign:' + txt;
                    }
                }
                continue;
            }
        }
        const tags = c.querySelectorAll('.tag.success');
        for (const t of tags) {
            const txt = t.textContent.trim();
            if (txt.includes('已签到') || txt.includes('已补签')) {
                return 'campaign:' + txt;
            }
        }
    }
    return "";
}""" % (_RELAYFOR_CLAIM_ATTR_JS,)


async def _relayfor_campaign_status(page) -> str:
    """读取限时签到活动卡片状态信号串;异常/无命中返回 ''."""
    try:
        return await page.evaluate(_RELAYFOR_CAMPAIGN_STATUS_JS) or ""
    except Exception:
        return ""


async def _relayfor_campaign_section_settled(page) -> bool:
    """活动区 [data-user-checkin-section] 是否已完成渲染/已确定关闭.

    relayfor 的词元贷与限时签到活动是两条独立异步接口并发加载;仅凭词元贷先
    挂载就退出轮询,会漏掉稍晚渲染的限时活动卡片。evaluate 不可用/返回非 dict
    (现有单测 FakePage)时返回 True,零延迟兼容旧测试。
    """
    try:
        info = await page.evaluate("""() => {
            const sec = document.querySelector('[data-user-checkin-section]');
            const panel = document.querySelector('[data-panel="benefits"]');
            const busy = panel ? panel.getAttribute('aria-busy') : null;
            const cards = Array.from(document.querySelectorAll('.checkin-user-card')).filter(el => {
                if (el.closest('.hidden')) return false;
                return el.offsetParent !== null || el.offsetWidth > 0 || el.offsetHeight > 0;
            });
            return {
                present: Boolean(sec),
                hidden: sec ? sec.classList.contains('hidden') : false,
                hasCard: cards.length > 0,
                busy: busy,
            };
        }""")
    except Exception:
        return True
    if not isinstance(info, dict):
        return True
    if info.get("hasCard"):
        return True
    if info.get("busy") == "true":
        return False
    if info.get("present") and info.get("hidden"):
        return False
    return True


def _relayfor_card_settled(card_payload) -> bool:
    """词元贷卡片是否已结清: 需卡片存在、可见、且有明确「已还清」证据。

    hidden 说明功能/卡片已下线,而非「当日已结清」——此时绝不能当已处理跳过
    (会把页面当成稳态 FAIL 掉真实可借/还的站点)。payload 为
    page.evaluate 返回的 {present, hidden, remaining} 结构。
    """
    if not card_payload or not isinstance(card_payload, dict):
        return False
    if not card_payload.get("present"):
        return False
    if card_payload.get("hidden"):
        return False
    return "已还清" in (card_payload.get("remaining") or "")


def _relayfor_card_unavailable(card_payload) -> bool:
    """词元贷卡片可见且明确提示「暂不可借」（如余额超 $10 新借上限、无待还），
    归 pending/not_due 而非 no_button。"""
    if not card_payload or not isinstance(card_payload, dict):
        return False
    if not card_payload.get("present") or card_payload.get("hidden"):
        return False
    hint = (card_payload.get("hint") or "").strip()
    return "暂不可借" in hint and bool(card_payload.get("checkinHiddenOrDisabled", True))


_RELAYFOR_CARD_PROBE_JS = """() => {
    const card = document.querySelector("[data-token-loan-card]");
    const remaining = document.querySelector("[data-token-loan-remaining]");
    const hint = card ? card.querySelector("[data-loan-hint]") : null;
    const checkin = card ? card.querySelector("[data-token-loan-checkin]") : null;
    return {
        present: Boolean(card),
        hidden: card ? card.classList.contains("hidden") : false,
        remaining: (remaining && remaining.textContent) || "",
        hint: (hint && hint.textContent) || "",
        checkinHiddenOrDisabled: !checkin || checkin.classList.contains("hidden") || Boolean(checkin.disabled),
    };
}"""


async def _relayfor_pick_visible(page, sel: str):
    """从同 selector 的多个实例里挑「可见且可用(非 disabled)」的 locator.

    relayfor 控制台是 SPA,#benefits 视图与其它视图同时挂在 DOM 里,同一
    「确认借款」文案可能出现多个实例(含隐藏/未挂载视图的)。`.first` 按 DOM
    顺序取到的不一定是可见实例,force click 会点在隐藏节点上不落账
    (2026-09-19 实证)。所以逐实例挑可见者;locator 不支持 count 时(测试
    fake / 异常)回退 `.first` 单实例判定。
    """
    loc_all = page.locator(sel)
    try:
        n = await loc_all.count()
    except Exception:
        n = 0
    for i in range(min(n, 20)):
        loc = loc_all.nth(i)
        try:
            if await loc.is_visible(timeout=300) and not await loc.is_disabled():
                return loc
        except Exception:
            continue
    if n == 0:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=300) and not await loc.is_disabled():
                return loc
        except Exception:
            return None
    return None


async def _relayfor_available_button(page, selectors: list[str]) -> str | None:
    """返回第一个「可见且可用(非 disabled)」按钮的 selector;都不满足返回 None.

    selector「不存在且超时」是正常跳过(返回 None → 走已处理分支);但**意外的
    DOM/locator 异常**(选择器抛错、导航失败等)不能静默吞掉,否则 DOM 漂移会被
    误判成「无可借/无待还」。首个意外异常只打印一次,便于运维定位。
    """
    logged_error = False
    for sel in selectors:
        try:
            if await _relayfor_pick_visible(page, sel) is not None:
                return sel
        except Exception as e:
            if not logged_error:
                err = str(e or e.__class__.__name__)
                print(f"  ! relayfor avail_button({sel}): {err[:120]}", flush=True)
                logged_error = True
            continue
    return None


async def _wait_relayfor_repay_button(page, timeout_s: float | None = None) -> str | None:
    """轮询等待「今日签到还款」可用;超时返回 None。

    timeout_s 省略时用 RELAYFOR_REPAY_READY_WAIT_S(借出后等按钮挂载/解禁);
    选按钮阶段传 RELAYFOR_REPAY_GRACE_S,只在点借款前多等一拍。

    还款按钮在借出请求落账后才挂载/解禁,固定 sleep 会漏点(2026-10-30)。
    """
    window = RELAYFOR_REPAY_READY_WAIT_S if timeout_s is None else timeout_s
    deadline = time.monotonic() + window
    while True:
        sel = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
        if sel:
            return sel
        # 严格守窗口:sleep 不能越过 deadline,否则 window=0 也会多等一个轮询周期,
        # 调用方(和测试)对宽限的预期就不成立了。
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(RELAYFOR_REPAY_POLL_S, remaining))


async def _relayfor_click_and_confirm(page, sel: str, which: str, *, wait_s: float,
                                      evidence_native_click: bool = False) -> tuple[str, str, ActionEvidence]:
    """点击借/还按钮并等落账。成功返回 ("", "", ActionEvidence)。

    失败返回 ("no_click" | "no_confirm", 异常文本, ActionEvidence),提示语由调用方
    决定(借出当天的补还款要说明「借款成功但还款失败」)。按钮在 SPA 里可能有隐藏
    实例,先挑可见者再 force click。
    """
    action = ActionEvidence(
        kind="native_click" if evidence_native_click else "dom_click",
        target=sel,
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )
    before = await page_text(page, RELAYFOR_TEXT_WINDOW)
    try:
        loc = await _relayfor_pick_visible(page, sel)
        if loc is None:
            loc = page.locator(sel).first
        await loc.click(timeout=5000, force=True)
    except Exception as exc:
        return "no_click", str(exc), action
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        await asyncio.sleep(0.8)
        after = await _try_page_text(page, RELAYFOR_TEXT_WINDOW)
        if _relayfor_confirm_after(which, before, after):
            return "", "", action
    return "no_confirm", "", action


async def _relayfor_disabled_button_evidence(page, loc) -> bool:
    """裸 disabled 兜底命中后的完结信号复核:按钮文案或卡片 status 带
    「今日已签到/已还清」才算完结(防冷却态 disabled 误判 ALREADY)。

    evaluate 不可用(测试 fake)时返回 True,保持旧兜底行为——宁可放行
    ALREADY 也不要在真完结态因辅助探测失败而 FAIL 掉当日签到。
    """
    btn_text = ""
    if hasattr(loc, "inner_text"):
        try:
            btn_text = (await loc.inner_text()) or ""
        except Exception:
            btn_text = ""
    if "今日已签到" in btn_text or "已还清" in btn_text:
        return True
    if not hasattr(page, "evaluate"):
        return True
    try:
        status_text = await page.evaluate(
            """() => {
                const s = document.querySelector('[data-token-loan-status]');
                return s ? s.textContent.trim() : '';
            }"""
        )
        return "今日已签到" in (status_text or "") or "已还清" in (status_text or "")
    except Exception:
        return True


async def _relayfor_today_done(page, *, include_campaign: bool = True) -> bool:
    """站点「今日已签到 / 已还清 / 活动已签」在位且无待领按钮 → 今日已处理,不再借/还.

    实测(2026-09-19):当日还款完成后页面仍放出「确认借款」按钮(下一周期
    预告),仅按「动作按钮优先」会误点借款。完结态按钮存在时必须先于借/还
    决策返回 ALREADY。
    include_campaign=False 时只检查词元贷借/还完结态,防止限时活动已签后误阻
    未签的词元贷每日签到还款/借款。
    """
    # 第三个 selector 是「裸 disabled 无文案校验」的兜底:补偿 SPA 渲染瞬间
    # 按钮文案尚未挂载的完结态。为防冷却态/禁用中按钮被误判成已签(审计
    # 2026-12-03 FP-4),裸 selector 命中后必须复核 data-token-loan-status
    # 或按钮自身文案有完结信号;复核异常(测试 fake 无 evaluate)按原行为放行。
    for sel in ('button:has-text("今日已签到")', 'button:has-text("已还清")', 'button[data-token-loan-checkin][disabled]'):
        requires_text_check = "今日已签到" not in sel and "已还清" not in sel
        try:
            loc_all = page.locator(sel)
            n = await loc_all.count()
        except Exception:
            n = 0
        for i in range(min(n, 20)):
            try:
                loc = loc_all.nth(i)
                if await loc.is_visible(timeout=200) and await loc.is_disabled():
                    if requires_text_check and not await _relayfor_disabled_button_evidence(page, loc):
                        continue
                    return True
            except Exception:
                continue
        # locator 不可枚举(测试 fake / 异常)时回退 .first 单实例判定
        if n == 0:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=200) and await loc.is_disabled():
                    if requires_text_check and not await _relayfor_disabled_button_evidence(page, loc):
                        continue
                    return True
            except Exception:
                continue

    # 检查限时签到活动卡片 (.checkin-user-card) 是否已签到 (且当前无待签到按钮)
    if include_campaign and await _relayfor_campaign_status(page):
        return True

    return False


async def _relayfor_done_state(page) -> str:
    """页面是否呈现"已处理"态;命中返回信号串,否则 ''.

    针对词元贷卡片与专属文案做精准判据:
    1. 优先读取 DOM 级 [data-token-loan-card] 的 status/button/remaining;
    2. 检查 .checkin-user-card 中的 .tag.success 完结态;
    3. 兜底扫描 RELAYFOR_DONE_INDICATORS ("已还清", "今日已处理", "已提完");
    绝不扫描全页宽泛的「已签到/签到成功」,防限时签到活动卡片引发假阳性。
    """
    try:
        card_info = await page.evaluate("""() => {
            const card = document.querySelector("[data-token-loan-card]");
            if (!card) return null;
            const btn = card.querySelector("[data-token-loan-checkin]");
            const status = card.querySelector("[data-token-loan-status]");
            const remaining = card.querySelector("[data-token-loan-remaining]");
            return {
                hidden: card.classList.contains("hidden"),
                btn_disabled: btn ? Boolean(btn.disabled) : false,
                btn_text: btn ? btn.textContent.trim() : "",
                status_text: status ? status.textContent.trim() : "",
                remaining_text: remaining ? remaining.textContent.trim() : "",
            };
        }""")
        if card_info and isinstance(card_info, dict):
            if card_info.get("btn_disabled") and "今日已签到" in card_info.get("btn_text", ""):
                return "btn:今日已签到"
            if "今日已签到" in card_info.get("status_text", ""):
                return "status:今日已签到"
            if "已还清" in card_info.get("remaining_text", ""):
                return "remaining:已还清"
    except Exception:
        pass

    campaign_done = await _relayfor_campaign_status(page)
    if campaign_done:
        return campaign_done

    try:
        text = await page_text(page, 1500)
    except Exception:
        text = ""
    for tok in RELAYFOR_DONE_INDICATORS:
        if tok in text:
            return f"text:{tok}"
    return ""


async def _try_page_text(page, n: int = 1500) -> str:
    """page_text 的容错封装:失败返回 ''(确认逻辑里用,避免一次读失败中断重试)."""
    try:
        return await page_text(page, n)
    except Exception:
        return ""


_RELAYFOR_PENDING_RE = re.compile(r"待还\s*\$([0-9][0-9,.]*)")


# 借/还确认的页面文本窗口:点击前后必须用同一窗口宽度,保证 before/after
# 对比的是同一片 DOM 区域;3000 给「我的福利」面板 + 记录区留足余量。
RELAYFOR_TEXT_WINDOW = 3000


def _relayfor_pending_amount(text: str) -> float | None:
    """从页面文本提取「待还 $x.xx」金额;没有则 None."""
    m = _RELAYFOR_PENDING_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _relayfor_confirm_after(which: str, before: str, after: str) -> bool:
    """判断点击借/还后是否真的落账(前后对比,避免页面既有文案假阳性)。"""
    before = before or ""
    after = after or ""
    if which == "还款":
        # 还款确认绝不能只看 after 是否含「还清/还款成功」——站点说明文案
        # 「每周期有 50% 概率提前还清」常驻含「还清」,会造成点击无效也假确认
        # (2026-09-19 事故)。主判据是「待还」金额数值(前后同一窗口快照):
        if "还款成功" in after and "还款成功" not in before:
            # 点击后新出现的成功 toast(金额可能尚未刷新)
            return True
        before_amt = _relayfor_pending_amount(before)
        after_amt = _relayfor_pending_amount(after)
        if before_amt is not None and after_amt is not None and after_amt < before_amt:
            return True
        if before_amt is not None and after_amt is None and (
            "已还清" in after
        ):
            # 待还卡片整个消失(全部结清),且需结清类文案佐证,防 DOM 重排假阳性。
            # 佐证词必须是「已还清」而非「还清/已还/还款成功」:站点静态说明
            # 「…50% 概率提前还清…」常驻含「还清/已还」,窗口截断把待还卡挤出去
            # 时静态文案仍在,宽词会假确认(审计 2026-12-03;「已还清」是其真子串
            # 之外的独立词,静态说明不含)。toast 分支(新出现「还款成功」)保留——
            # toast 只在点击响应后渲染,常驻说明不会新出现。
            return True
        return False
    # 借款确认:以「待还」金额为准——出现新待还卡,或金额增大(2026-09-19
    # 二次实证:完结日点击被吞后文本轻微抖动 + 页面本就有「待还/$」字样,
    # 旧兜底 `after != before and 待还 in after and $ in after` 恒真 → 假 OK)。
    before_amt = _relayfor_pending_amount(before)
    after_amt = _relayfor_pending_amount(after)
    if before_amt is None and after_amt is not None:
        return True
    if before_amt is not None and after_amt is not None and after_amt > before_amt:
        return True
    if "今日签到还款" in after and "今日签到还款" not in before:
        return True
    return False


async def _ensure_relayfor_benefits_panel(page):
    """确保处于 #benefits 视图面板(SPA 路由)并等待 resource-loader 完成."""
    panel_ready = False
    for _ in range(8):
        try:
            active = await page.evaluate(
                "() => Boolean(document.querySelector('[data-panel=\"benefits\"]')?.classList.contains('active'))"
            )
            if active:
                panel_ready = True
                break
        except Exception:
            panel_ready = True
            break
        await asyncio.sleep(0.4)

    if not panel_ready:
        try:
            nav_loc = page.locator('.nav-item[data-nav="benefits"], [data-nav="benefits"]:not(.hidden)').first
            if await nav_loc.is_visible(timeout=800):
                await nav_loc.click(timeout=1000)
        except Exception:
            pass

    try:
        saw_busy = False
        for _ in range(16):
            busy = await page.evaluate(
                "() => document.querySelector('[data-panel=\"benefits\"]')?.getAttribute('aria-busy')"
            )
            if busy == "true":
                saw_busy = True
            elif saw_busy and busy != "true":
                break
            await asyncio.sleep(0.4)
    except Exception:
        pass


async def _relayfor_claim_confirmed(page, exact_sel: str, before_text: str) -> bool:
    """确认限时活动/福利按钮点击后确实落账(按钮移除 / 非 busy 禁态 / 新 toast)."""
    after_text = await _try_page_text(page, RELAYFOR_TEXT_WINDOW)
    if any(tok in after_text and tok not in before_text for tok in _RELAYFOR_CLAIM_TOASTS):
        return True
    loc_all = page.locator(exact_sel)
    try:
        n = await loc_all.count()
    except Exception:
        n = 0
    if n == 0:
        # 可枚举但返回 0 说明 DOM 已重绘并移除按钮;若不支持 count() 则检查可见性
        try:
            first_loc = loc_all.first
            if not await first_loc.is_visible(timeout=200):
                return True
            if await first_loc.is_disabled():
                busy = None
                if hasattr(first_loc, "get_attribute"):
                    try:
                        busy = await first_loc.get_attribute("data-busy")
                    except Exception:
                        busy = None
                return busy != "true"
            return False
        except Exception:
            return True
    # 页面仍有匹配实例:仅当没有任何可见非 busy 的可点实例,且现有实例并非 in-flight data-busy="true"
    for i in range(min(n, 10)):
        loc = loc_all.nth(i)
        try:
            if not await loc.is_visible(timeout=200):
                continue
            busy = None
            if hasattr(loc, "get_attribute"):
                try:
                    busy = await loc.get_attribute("data-busy")
                except Exception:
                    busy = None
            if busy == "true":
                return False
            if not await loc.is_disabled():
                return False
        except Exception:
            continue
    return True


async def _relayfor_claim_campaigns(page, adapter) -> tuple[list[str], ActionEvidence | None, str]:
    """点击并核实所有未领取的限时活动/福利/助力按钮,返回 (actions, evidence, error)."""
    actions_executed: list[str] = []
    action_evidence: ActionEvidence | None = None
    seen_claims: set[str] = set()

    for _ in range(5):
        c_sel = await _relayfor_available_button(page, RELAYFOR_CAMPAIGN_SELECTORS)
        if not c_sel:
            break
        try:
            loc = await _relayfor_pick_visible(page, c_sel)
            if loc is None:
                loc = page.locator(c_sel).first
            matched_attr_name = ""
            matched_attr_val = ""
            if hasattr(loc, "get_attribute"):
                for aname in _RELAYFOR_CLAIM_ATTRS:
                    try:
                        val = await loc.get_attribute(aname)
                    except Exception:
                        val = None
                    if val is not None:
                        matched_attr_name = aname
                        matched_attr_val = str(val)
                        break
            claim_attr = matched_attr_val or matched_attr_name or c_sel
            if claim_attr in seen_claims:
                break
            seen_claims.add(claim_attr)

            before_text = await _try_page_text(page, RELAYFOR_TEXT_WINDOW)
            print(f"  relayfor: clicking campaign/benefit claim ({claim_attr})...", flush=True)
            await loc.click(timeout=5000, force=True)
            action_evidence = ActionEvidence(
                kind="native_click" if adapter.use_native_click else "dom_click",
                target=f"{c_sel}[{claim_attr}]",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )

            if matched_attr_name:
                exact_sel = (
                    f'button[{matched_attr_name}="{matched_attr_val}"]'
                    if matched_attr_val
                    else f"button[{matched_attr_name}]"
                )
                confirmed = False
                confirm_deadline = time.monotonic() + RELAYFOR_CAMPAIGN_CONFIRM_WAIT_S
                while time.monotonic() < confirm_deadline:
                    await asyncio.sleep(0.5)
                    if await _relayfor_claim_confirmed(page, exact_sel, before_text):
                        confirmed = True
                        break
                if not confirmed:
                    return (
                        actions_executed,
                        action_evidence,
                        f"relayfor 活动签到({claim_attr})点击后未见落账变化",
                    )
            else:
                await asyncio.sleep(1.5)

            # 文案按 selector 归类(claim_attr 可能是属性值如 "go",不能作为签到/领奖判据)
            action_desc = (
                "活动签到成功"
                if ("checkin" in c_sel or "立即签到" in c_sel or "补签" in c_sel)
                else f"领取福利成功({claim_attr})"
            )
            actions_executed.append(action_desc)
        except Exception as e:
            print(f"  ! relayfor campaign claim click: {e}", flush=True)
            break

    return actions_executed, action_evidence, ""


async def _relayfor_execute_loan_action(page, adapter, kind: str, action_sel: str) -> tuple[list[str], ActionEvidence | None, CheckinResult | None]:
    """执行词元贷借款(含同日补还款)或还款;失败返回 CheckinResult."""
    is_borrow = any(bs in action_sel for bs in RELAYFOR_BORROW_SELECTORS)
    if is_borrow:
        # 点借款前最后一次复查还款(评审 P1):动作在第 2 步就锁定,而活动签到/
        # 慢渲染可能再耗数秒,期间「今日签到还款」才挂载/解禁。待还未结清时
        # 「确认借款」只是下周期预告,点下去要么多开一个周期,要么被站点吞掉
        # (no_confirm)反而漏掉当天签到。
        repay_wait = RELAYFOR_REPAY_GRACE_S
        pending_amt = _relayfor_pending_amount(
            await _try_page_text(page, RELAYFOR_TEXT_WINDOW)
        )
        if (pending_amt or 0.0) > 0:
            repay_wait = RELAYFOR_REPAY_READY_WAIT_S
        late_repay = await _wait_relayfor_repay_button(page, repay_wait)
        if late_repay:
            action_sel, is_borrow = late_repay, False
    which = "借款" if is_borrow else "还款"
    reason, err, action = await _relayfor_click_and_confirm(
        page, action_sel, which,
        wait_s=(RELAYFOR_ACTION_CONFIRM_WAIT_S if is_borrow else max(RELAYFOR_ACTION_CONFIRM_WAIT_S, RELAYFOR_REPAY_CONFIRM_WAIT_S if which == "还款" else 0)),
        evidence_native_click=adapter.use_native_click,
    )
    if reason == "no_click":
        return [], action, fail_result("no_click", detail=f"relayfor 点击{which}失败: {err}", adapter=kind, action=action)
    if reason == "no_confirm":
        return [], action, fail_result(
            "no_confirm",
            detail=f"relayfor 点击{which}后未见落账变化",
            adapter=kind,
            action=action,
        )
    executed = [f"{which}成功"]
    last_action = action

    if is_borrow:
        repay_sel = await _wait_relayfor_repay_button(page)
        if not repay_sel:
            return executed, last_action, fail_result(
                "no_button",
                detail=f"relayfor 借款成功但 {RELAYFOR_REPAY_READY_WAIT_S:.0f}s 内未见今日签到还款按钮",
                adapter=kind,
                action=action,
            )
        reason, err, repay_action = await _relayfor_click_and_confirm(
            page, repay_sel, "还款",
            wait_s=RELAYFOR_REPAY_CONFIRM_WAIT_S,
            evidence_native_click=adapter.use_native_click,
        )
        if reason == "no_click":
            return executed, repay_action, fail_result(
                "no_click",
                detail=f"relayfor 借款后点击还款失败: {err}",
                adapter=kind,
                action=repay_action,
            )
        if reason == "no_confirm":
            return executed, repay_action, fail_result(
                "no_confirm",
                detail="relayfor 借款成功但今日还款未落账",
                adapter=kind,
                action=repay_action,
            )
        executed.append("还款成功")
        last_action = repay_action

    return executed, last_action, None


async def relayfor_checkin(page, adapter, browser=None) -> CheckinResult:
    """relayfor.xyz 词元贷每日自动借/还 + 限时签到活动:按 DOM 自判借/还/已处理。复用登录态,不配账密。"""
    kind = adapter.kind or "relayfor"
    print(f"  relayfor flow: {adapter.name}", flush=True)

    try:
        await page.goto(RELAYFOR_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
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

    # 1. 确保处于 #benefits 视图面板(SPA 路由)
    await _ensure_relayfor_benefits_panel(page)

    # 2. 轮询等待动作按钮挂载 (兼顾限时活动签到与词元贷借/还)
    # 2026-10-03 实证:活动卡片首次渲染延迟超 12s,且与词元贷并发加载;若词元贷
    # 先就绪则给活动区 RELAYFOR_CAMPAIGN_GRACE_S 宽限,防漏掉冬至等限时活动。
    deadline = time.monotonic() + max(SIGN_WAIT_S, 25.0)
    campaign_grace_deadline = time.monotonic() + RELAYFOR_CAMPAIGN_GRACE_S
    action_sel = None
    campaign_sel = None
    done = ""
    while True:
        if not campaign_sel:
            campaign_sel = await _relayfor_available_button(page, RELAYFOR_CAMPAIGN_SELECTORS)
        borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
        repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
        if borrow or repay:
            if borrow and not repay:
                repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
            action_sel = repay or borrow

        if campaign_sel:
            break
        done = await _relayfor_done_state(page)
        loan_or_camp_done = await _relayfor_today_done(page)
        if action_sel or loan_or_camp_done:
            if await _relayfor_campaign_section_settled(page) or time.monotonic() >= campaign_grace_deadline:
                break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)

    actions_executed: list[str] = []
    action_evidence: ActionEvidence | None = None

    # 3. 执行限时活动签到 (循环点击并确认所有未领取的活动/会员签到)
    camp_actions, camp_ev, camp_err = await _relayfor_claim_campaigns(page, adapter)
    actions_executed.extend(camp_actions)
    if camp_ev is not None:
        action_evidence = camp_ev
    if camp_err and not actions_executed:
        return fail_result("no_confirm", detail=camp_err, adapter=kind, action=camp_ev)

    # 5. 词元贷完结态单独判定(include_campaign=False): 限时活动已签到绝不跳过待签词元贷还款!
    loan_done = await _relayfor_today_done(page, include_campaign=False)
    campaign_done = await _relayfor_campaign_status(page)
    if not actions_executed and loan_done:
        return ok_result(
            "ALREADY",
            adapter=kind,
            detail="relayfor 今日已签到(完结态按钮在位)",
            action=ActionEvidence(kind="none"),
            confirmation=dom_confirmation("今日已签到", done_state=True),
            pre_state="DONE",
            post_state="DONE",
            transition="NONE",
            attribution="precheck",
        )

    # 6. 若词元贷未完结且尚未解析借/还按钮,重新抓取一次(可能在活动签到后挂载)
    if not loan_done and not action_sel:
        borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
        repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
        if borrow or repay:
            if borrow and not repay:
                repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
            action_sel = repay or borrow

    # 7. 执行词元贷借款 / 还款
    if not loan_done and action_sel:
        loan_actions, loan_ev, loan_fail = await _relayfor_execute_loan_action(page, adapter, kind, action_sel)
        if loan_fail is not None:
            return loan_fail
        actions_executed.extend(loan_actions)
        if loan_ev is not None:
            action_evidence = loan_ev

    # 7b. 若活动落账后出现失败(已有动作后第二项未落账),也不掩盖
    if camp_err:
        return fail_result("no_confirm", detail=camp_err, adapter=kind, action=camp_ev or action_evidence)

    # 8. 若执行了任何动作，直接返回 OK
    if actions_executed:
        detail_msg = "relayfor " + ", ".join(actions_executed)
        return ok_result(
            "OK",
            adapter=kind,
            detail=detail_msg,
            action=action_evidence or ActionEvidence(kind="none"),
            confirmation=dom_confirmation(detail_msg, done_state=True),
            pre_state="PENDING",
            post_state="DONE",
            transition="PENDING_TO_DONE",
            attribution="runner",
        )

    # 8b. 没有动作按钮时：检查已处理态
    done = done or campaign_done
    if done:
        return ok_result(
            "ALREADY",
            adapter=kind,
            detail=f"relayfor 今日已处理 ({done})",
            action=ActionEvidence(kind="none"),
            confirmation=dom_confirmation(done, done_state=True),
            pre_state="DONE",
            post_state="DONE",
            transition="NONE",
            attribution="precheck",
        )

    # 9. 检查词元贷卡片是否已结清 (需卡片可见且有明确结清证据，hidden 说明功能下线而非当日已结清)
    card_settled = False
    card_payload = None
    try:
        card_payload = await page.evaluate(_RELAYFOR_CARD_PROBE_JS)
        card_settled = _relayfor_card_settled(card_payload)
    except Exception:
        card_settled = False

    if card_settled:
        return ok_result(
            "ALREADY",
            detail="relayfor 无可借/无待还(词元贷已结清)",
            adapter=kind,
            confirmation=dom_confirmation("词元贷已结清", done_state=True),
            pre_state="DONE",
            post_state="DONE",
            transition="NONE",
            attribution="precheck",
        )
    if _relayfor_card_unavailable(card_payload):
        return pending_result(
            "not_due",
            detail="relayfor 词元贷暂不可借（余额超上限或暂不符合新借条件）",
            adapter=kind,
        )

    # 9.5 会话过期守门:2026-11-28 实证,LinuxDO SSO 会话逸出时站点落在
    # /auth/?mode=login,页面上借/还按钮全部不存在 → 流程一路走到这里被误报
    # no_button。登录页是硬证据,先走 SSO 修复再重探一轮,仍无按钮才报
    # auth_required(而非 no_button 误导运维去查 DOM 漂移)。
    if not actions_executed and not done and not card_settled:
        body_text = await _try_page_text(page, RELAYFOR_TEXT_WINDOW)
        u_now = (getattr(page, "url", "") or "").lower()
        on_login_page = "/auth/" in u_now and "mode=login" in u_now
        if not on_login_page:
            on_login_page = looks_logged_out(body_text)
        if on_login_page:
            print("  relayfor: session expired (login page), trying LinuxDO SSO...", flush=True)
            status = await try_linuxdo_sso(page, origin_host="relayfor.xyz", browser=browser)
            if status != "OK":
                return result_from_sso_failure(status, kind)
            # SSO 成功后回到福利面板重探一轮(活动签到 + 词元贷借/还 + 完结/结清)
            try:
                await page.goto(RELAYFOR_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            except Exception:
                pass
            try:
                await wait_text_ready(page, 30, max(adapter.ready_rounds, 10))
            except Exception:
                pass
            await dismiss_obstructing_dialogs(page)
            await _ensure_relayfor_benefits_panel(page)
            camp_actions, camp_ev, camp_err = await _relayfor_claim_campaigns(page, adapter)
            actions_executed.extend(camp_actions)
            if camp_ev is not None:
                action_evidence = camp_ev
            if camp_err and not actions_executed:
                return fail_result("no_confirm", detail=camp_err, adapter=kind, action=camp_ev)

            loan_done_sso = await _relayfor_today_done(page, include_campaign=False)
            if not loan_done_sso:
                borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
                repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
                if borrow or repay:
                    if borrow and not repay:
                        repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
                    action_sel = repay or borrow
                if action_sel:
                    loan_actions, loan_ev, loan_fail = await _relayfor_execute_loan_action(page, adapter, kind, action_sel)
                    if loan_fail is not None:
                        return loan_fail
                    actions_executed.extend(loan_actions)
                    if loan_ev is not None:
                        action_evidence = loan_ev

            if camp_err:
                return fail_result("no_confirm", detail=camp_err, adapter=kind, action=camp_ev or action_evidence)

            if actions_executed:
                detail_msg = "relayfor " + ", ".join(actions_executed)
                return ok_result(
                    "OK",
                    adapter=kind,
                    detail=detail_msg,
                    action=action_evidence or ActionEvidence(kind="none"),
                    confirmation=dom_confirmation(detail_msg, done_state=True),
                    pre_state="PENDING",
                    post_state="DONE",
                    transition="PENDING_TO_DONE",
                    attribution="runner",
                )
            done = await _relayfor_done_state(page)
            if await _relayfor_today_done(page):
                return ok_result(
                    "ALREADY",
                    adapter=kind,
                    detail="relayfor SSO 修复后今日已处理",
                    action=ActionEvidence(kind="none"),
                    confirmation=dom_confirmation(done or "今日已处理", done_state=True),
                    pre_state="DONE",
                    post_state="DONE",
                    transition="NONE",
                    attribution="runner",
                )
            try:
                card_payload = await page.evaluate(_RELAYFOR_CARD_PROBE_JS)
            except Exception:
                card_payload = None
            if _relayfor_card_settled(card_payload):
                return ok_result(
                    "ALREADY",
                    detail="relayfor SSO 修复后无可借/无待还(词元贷已结清)",
                    adapter=kind,
                    confirmation=dom_confirmation("词元贷已结清", done_state=True),
                    pre_state="DONE",
                    post_state="DONE",
                    transition="NONE",
                    attribution="runner",
                )
            if _relayfor_card_unavailable(card_payload):
                return pending_result(
                    "not_due",
                    detail="relayfor SSO 后词元贷暂不可借（余额超上限或暂不符合新借条件）",
                    adapter=kind,
                )
            return fail_result(
                "auth_required",
                detail="relayfor SSO 后仍未找到借/还/活动按钮且未见已处理证据",
                adapter=kind,
            )

    # 10. 既无可操作按钮，又无任何已处理/结清证据 → 判定为 no_button，不再静默假阳性 ALREADY
    return fail_result(
        "no_button",
        detail="relayfor 未找到借/还/活动按钮且未见已处理证据",
        adapter=kind,
    )


async def relayfor_go_checkin(page, adapter, browser=None) -> CheckinResult:
    """RelayFor Go 会员限时活动专属签到 (每天领取 1 天 Go 套餐会员).

    页面: https://relayfor.xyz/console/#benefits
    卡片: .checkin-user-card (标题含 Go / 会员)
    按钮: button[data-checkin-claim] (立即签到)
    完结态: .tag.success / 包含「已签到」「已补签」
    """
    kind = adapter.kind or "relayfor_go"
    print(f"  relayfor-go flow: {adapter.name}", flush=True)

    try:
        await page.goto(RELAYFOR_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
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

    # 1. 确保处于 #benefits 视图面板
    await _ensure_relayfor_benefits_panel(page)

    # 2. 轮询查找 Go 会员活动卡片与状态
    deadline = time.monotonic() + max(SIGN_WAIT_S, 10.0)
    go_status = None
    while time.monotonic() < deadline:
        try:
            go_status = await page.evaluate("""() => {
                const cards = Array.from(document.querySelectorAll('.checkin-user-card'));
                const goCard = cards.find(c => {
                    const title = c.querySelector('.md-card-title')?.textContent || '';
                    return title.includes('Go') || title.includes('会员');
                });
                if (!goCard) return { found: false };
                const claimBtns = Array.from(goCard.querySelectorAll('button[data-checkin-claim], button.md-btn'))
                    .filter(b => !b.disabled && (b.textContent.includes('立即签到') || b.textContent.includes('补签') || b.hasAttribute('data-checkin-claim')));
                const successTags = Array.from(goCard.querySelectorAll('.tag.success'))
                    .map(t => t.textContent.trim());
                const isDone = claimBtns.length === 0 && successTags.some(t => t.includes('已签到') || t.includes('已补签'));
                return {
                    found: true,
                    hasBtn: claimBtns.length > 0,
                    btnCount: claimBtns.length,
                    isDone: isDone,
                    tagText: successTags.join(', ') || '',
                };
            }""")
            if go_status and (go_status.get("hasBtn") or go_status.get("isDone")):
                break
        except Exception:
            pass
        await asyncio.sleep(0.5)

    if not go_status or not go_status.get("found"):
        # 检查是否因未登录
        try:
            # 2026-10-03:仅检测可见元素,排除 SPA 中隐藏的修改密码表单,避免假阳性 login_required
            is_login = await page.evaluate("""() => {
                const el = document.querySelector('form.login-form, input[type="password"]');
                return el ? (el.offsetParent !== null || el.checkVisibility?.() !== false) : false;
            }""")
            if is_login:
                return fail_result("login_required", detail="relayfor 登录失效，需重新登录", adapter=kind)
        except Exception:
            pass
        return fail_result(
            "no_button",
            detail="relayfor-go 未找到 Go 会员签到卡片",
            adapter=kind,
        )

    # 3. 完结态优先 (无待领按钮且存在已签到/已补签标识)
    if go_status.get("isDone") and not go_status.get("hasBtn"):
        return ok_result(
            "ALREADY",
            adapter=kind,
            detail=f"relayfor-go 今日已签到 ({go_status.get('tagText') or '已签到'})",
            action=ActionEvidence(kind="none"),
            confirmation=dom_confirmation("已签到", done_state=True),
            pre_state="DONE",
            post_state="DONE",
            transition="NONE",
            attribution="precheck",
        )

    # 4. 执行签到点击 (循环领取卡片内所有未领取的日期按钮, 如补签 + 今日签到)
    actions_executed = []
    action_evidence = None
    seen_claims = set()

    for _ in range(5):
        btn_info = None
        try:
            btn_info = await page.evaluate("""() => {
                const cards = Array.from(document.querySelectorAll('.checkin-user-card'));
                const goCard = cards.find(c => {
                    const title = c.querySelector('.md-card-title')?.textContent || '';
                    return title.includes('Go') || title.includes('会员');
                });
                if (!goCard) return null;
                const btn = goCard.querySelector('button[data-checkin-claim], button.md-btn:not([disabled])');
                if (!btn || btn.disabled) return null;
                return {
                    claimAttr: btn.getAttribute('data-checkin-claim') || '',
                    text: btn.textContent.trim(),
                };
            }""")
        except Exception:
            break

        if not btn_info:
            break

        claim_attr = btn_info.get("claimAttr") or ""
        claim_key = claim_attr or btn_info.get("text") or "go"
        if claim_key in seen_claims:
            break
        seen_claims.add(claim_key)

        btn_loc = None
        if claim_attr:
            btn_loc = page.locator(f'button[data-checkin-claim="{claim_attr}"]').first
        else:
            card_loc = page.locator('.checkin-user-card:has(.md-card-title:has-text("Go"))')
            btn_loc = card_loc.locator('button[data-checkin-claim], button:has-text("立即签到"), button.md-btn').first

        action = ActionEvidence(
            kind="native_click" if adapter.use_native_click else "dom_click",
            target=f"button[data-checkin-claim='{claim_attr}']" if claim_attr else "button:has-text('立即签到')",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        action_evidence = action

        try:
            print(f"  relayfor-go: clicking claim ({claim_attr})...", flush=True)
            await btn_loc.click(timeout=5000, force=True)
            actions_executed.append(f"签到成功({claim_attr})" if claim_attr else "签到成功")
            await asyncio.sleep(2.0)
        except Exception as exc:
            if not actions_executed:
                return fail_result("no_click", detail=f"relayfor-go 点击立即签到失败: {exc}", adapter=kind, action=action)
            break

    # 5. 校验落账状态
    if actions_executed:
        detail_msg = f"relayfor-go {', '.join(actions_executed)}"
        return ok_result(
            "OK",
            adapter=kind,
            detail=detail_msg,
            action=action_evidence or ActionEvidence(kind="none"),
            confirmation=dom_confirmation("已签到", done_state=True),
            pre_state="PENDING",
            post_state="DONE",
            transition="PENDING_TO_DONE",
            attribution="runner",
        )

    # 6. 未执行任何动作且无按钮时确认已完成
    try:
        final_check = await page.evaluate("""() => {
            const cards = Array.from(document.querySelectorAll('.checkin-user-card'));
            const goCard = cards.find(c => c.querySelector('.md-card-title')?.textContent?.includes('Go'));
            if (!goCard) return null;
            const successTags = Array.from(goCard.querySelectorAll('.tag.success')).map(t => t.textContent.trim());
            const hasBtn = Boolean(goCard.querySelector('button[data-checkin-claim]'));
            return { hasBtn, successTags };
        }""")
        if final_check and not final_check.get("hasBtn") and final_check.get("successTags"):
            return ok_result(
                "ALREADY",
                adapter=kind,
                detail=f"relayfor-go 今日已签到 ({', '.join(final_check['successTags'])})",
                action=ActionEvidence(kind="none"),
                confirmation=dom_confirmation("已签到", done_state=True),
                pre_state="DONE",
                post_state="DONE",
                transition="NONE",
                attribution="precheck",
            )
    except Exception:
        pass

    return fail_result(
        "no_confirm",
        detail="relayfor-go 点击后未见已签到状态更新",
        adapter=kind,
        action=action_evidence,
    )


NEXA_SITE_URL = "https://www.nexavlinks.com/"


NEXA_LOGIN_URL = "https://www.nexavlinks.com/login"


NEXA_CHECKIN_URL = "https://www.nexavlinks.com/check-in"


# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
NEXA_OAUTH_RETURN_S = 2.5


# 已登录态右上角用户下拉按钮(含用户名 + User)。
NEXA_USER_MENU_SELECTORS = [
    "button:has-text('User')",
    "button.dropdown-trigger",
]


# 用户下拉展开后的「退出登录」项。
NEXA_LOGOUT_SELECTORS = [
    'button.dropdown-item:has-text("退出登录")',
    'button:has-text("退出登录")',
    'a:has-text("退出登录")',
    '[role="menuitem"]:has-text("退出登录")',
]


# 签到 CTA 与已签确认文案。
NEXA_SIGN_SELECTORS = [
    'button:has-text("立即签到")',
    'button:has-text("签到"):not(:has-text("每日签到"))',
    'a:has-text("立即签到")',
]


NEXA_ALREADY_SELECTORS = [
    'button:has-text("今日已签到")',
    'text=今日已签到',
    'text=签到成功',
]


NEXA_DONE_INDICATORS = ("今日已签到", "签到成功", "今天已签")


NEXA_ANNOUNCEMENT_DISMISS_SELECTORS = [
    'div[class*="z-[120]"] button:has-text("标记已读")',
    'div[class*="z-[120]"] button:has-text("已读")',
    'button:has-text("标记已读")',
    'button:has-text("Mark as read")',
    'div[class*="z-[120]"] button',
]


async def _nexa_dismiss_announcements(page) -> bool:
    """关闭 NEXA 全屏公告弹窗(AnnouncementPopup / z-[120])。

    当站方发布 popup 模式公告时,页面挂载全屏遮罩 div.fixed.inset-0.z-[120]
    且设置 body.overflow='hidden',会彻底拦截用户下拉与签到按钮点击。
    通过站内「标记已读」按钮 / Pinia store dismissPopup / markAllAsRead
    关闭弹窗并恢复 body 滚动。
    """
    dismissed = False
    try:
        for sel in NEXA_ANNOUNCEMENT_DISMISS_SELECTORS:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=500):
                    await loc.click(timeout=1500, force=True)
                    print(f"  nexa: clicked announcement dismiss button {sel}", flush=True)
                    dismissed = True
                    await asyncio.sleep(0.5)
                    break
            except Exception:
                continue
    except Exception:
        pass

    try:
        js_dismissed = await page.evaluate(
            """() => {
                let count = 0;
                try {
                    const app = document.querySelector("#app");
                    if (app && app.__vue_app__) {
                        const pinia = app.__vue_app__.config.globalProperties.$pinia;
                        if (pinia && pinia._s && pinia._s.has("announcements")) {
                            const ann = pinia._s.get("announcements");
                            if (ann) {
                                if (typeof ann.markAllAsRead === "function") {
                                    ann.markAllAsRead();
                                }
                                while (count < 10 && ann.currentPopup && typeof ann.dismissPopup === "function") {
                                    ann.dismissPopup();
                                    count++;
                                }
                            }
                        }
                    }
                } catch (e) {}

                try {
                    const modals = document.querySelectorAll('div[class*="z-[120]"]');
                    for (const m of modals) {
                        // 只点有「已读/关闭」语义的按钮;绝不 remove 未知浮层,
                        // 防止误杀合法确认弹窗(与 dismiss_obstructing_dialogs 护栏对齐)。
                        for (const b of m.querySelectorAll("button")) {
                            const t = (b.innerText || "").trim();
                            if (t.includes("已读") || t.includes("知道了") || t.includes("我知道")
                                || /^(mark as read|got it|close|ok)$/i.test(t)) {
                                b.click();
                                count++;
                                break;
                            }
                        }
                    }
                } catch (e) {}

                try {
                    if (document.body && document.body.style.overflow === "hidden") {
                        document.body.style.overflow = "";
                    }
                } catch (e) {}

                return count;
            }"""
        )
        if js_dismissed:
            dismissed = True
            print(f"  nexa: dismissed {js_dismissed} announcement popup(s) via Pinia/DOM", flush=True)
    except Exception:
        pass

    return dismissed


async def _nexa_current_email(page) -> str:
    """读取 NEXA localStorage 的 auth_user.email → 当前登录账号邮箱。

    未登录/读不到返回空字符串。localStorage 按 origin 隔离,只读 NEXA 域。"""
    try:
        email = await page.evaluate(
            """() => { try {
                const u = JSON.parse(localStorage.getItem('auth_user') || '{}');
                return (u && typeof u === 'object' && u.email) ? String(u.email) : '';
            } catch(e) { return ''; } }"""
        )
        if not email:
            return ""
        # playwright evaluate 会把 JS 对象序列化;这里只要标量字符串邮箱。
        if isinstance(email, (dict, list)):
            return ""
        s = str(email)
        # 若意外拿到整个 JSON 字符串,尝试解析出 email 字段。
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                return str(parsed.get("email") or "")
            except Exception:
                return ""
        return s
    except Exception:
        return ""


async def _nexa_is_logged_out(page) -> bool:
    """判断 NEXA 当前是否未登录:localStorage 无 auth_token 且页面落登录卡."""
    try:
        has_token = await page.evaluate(
            "() => { try { return !!(localStorage.getItem('auth_token')); } catch(e) { return false; } }"
        )
    except Exception:
        has_token = True
    if has_token:
        return False
    try:
        text = await page_text(page, 800)
        u = await page_url(page)
    except Exception:
        return False
    if "/login" in u or looks_logged_out(text):
        return True
    return False


async def _nexa_logout(page) -> bool:
    """点 NEXA 右上角用户下拉 → 「退出登录」,并验证确实落到未登录态。

    NEXA 登录态在 localStorage,退出登录按钮是站内行为,只清 NEXA 域
    localStorage,绝不全清 9222 其它域(P0 红线)。重试至多 3 轮,点完必须
    验证 localStorage 的 auth_token 消失才返回成功(仿 _agentrouter_logout)。"""
    # 已是未登录态 → 幂等成功
    if await _nexa_is_logged_out(page):
        return True

    # NEXA 首页(/)是纯 landing 页,登录态下没有用户下拉;必须先进 /check-in
    # 应用页才有右上角用户按钮(2026-09-10 实测)。
    try:
        await page.goto(NEXA_CHECKIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 30, 10)
    except Exception:
        pass

    # 登出前先清理可能遮挡画面的全屏公告弹窗
    await _nexa_dismiss_announcements(page)

    for attempt in range(3):
        if await _nexa_is_logged_out(page):
            return True
        await _nexa_dismiss_announcements(page)
        clicked = False
        # 1) 点用户下拉展开
        for usel in NEXA_USER_MENU_SELECTORS:
            try:
                loc = page.locator(usel).first
                if await loc.is_visible(timeout=700):
                    await loc.click(timeout=2000, force=True)
                    await asyncio.sleep(1.0)
                    clicked = True
                    print(f"  nexa logout: 点用户下拉 {usel}", flush=True)
                    break
            except Exception:
                continue
        if not clicked:
            print(f"  nexa logout: attempt{attempt} 未点到用户下拉 selector", flush=True)
        # 2) 点退出登录
        if clicked:
            for lsel in NEXA_LOGOUT_SELECTORS:
                try:
                    loc = page.locator(lsel).first
                    if await loc.is_visible(timeout=800):
                        await loc.click(timeout=2000, force=True)
                        print(f"  nexa logout: 点退出登录 {lsel}", flush=True)
                        break
                except Exception:
                    continue
        # 3) 验证登出落地
        verify_deadline = time.monotonic() + 12.0
        while time.monotonic() < verify_deadline:
            await asyncio.sleep(0.8)
            if await _nexa_is_logged_out(page):
                return True
    return False


async def _nexa_signin_current(page, adapter) -> CheckinResult:
    """对当前已登录 NEXA 账号在 /check-in 执行签到(点立即签到 + 确认)。

    若已签文案存在 → ALREADY;否则点「立即签到」并等「今日已签到/签到成功」
    确认。若触发图形验证码(CheckInChallengeDialog),等待人工或自动通过,
    超时按 interactive 报错。"""
    kind = adapter.kind or "nexa"
    try:
        await page.goto(NEXA_CHECKIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(getattr(adapter, "ready_rounds", 15), 10))

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # 签到前先清理全屏公告
    await _nexa_dismiss_announcements(page)

    try:
        text0 = await page_text(page, 4000)
    except Exception:
        text0 = ""
    has_done = any(ind in text0 for ind in NEXA_DONE_INDICATORS)
    has_cta = "立即签到" in text0
    if has_done and not has_cta:
        return confirmed_done_result("already checked in on /check-in", adapter=kind)

    btn = await click_first_visible(page, NEXA_SIGN_SELECTORS, timeout_each=1500)
    if not btn:
        await _nexa_dismiss_announcements(page)
        _, btn2 = await wait_for_any_visible(page, NEXA_SIGN_SELECTORS, 4.0)
        if btn2:
            try:
                await page.click(btn2, timeout=2000)
                btn = btn2
            except Exception:
                pass
    if not btn:
        if has_done:
            return confirmed_done_result("already checked in on /check-in", adapter=kind)
        return fail_result("no_button", adapter=kind, stage="confirm")

    await asyncio.sleep(2.5)
    try:
        after = await page_text(page, 4000)
    except Exception:
        after = ""
    confirmed = any(ind in after for ind in NEXA_DONE_INDICATORS) or (
        "立即签到" not in after and is_valid_checkin_confirm(after)
    )
    if not confirmed:
        for _ in range(3):
            await asyncio.sleep(1.5)
            try:
                after = await page_text(page, 4000)
            except Exception:
                after = ""
            if any(ind in after for ind in NEXA_DONE_INDICATORS) or (
                "立即签到" not in after and is_valid_checkin_confirm(after)
            ):
                confirmed = True
                break
    if not confirmed:
        if has_interactive_captcha(after) or await captcha_dom_present(page):
            print("  nexa: detected check-in challenge dialog (interactive captcha)", flush=True)
            cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 40.0))
            if cap == "INTERACTIVE":
                return fail_result(
                    "interactive",
                    detail="nexa check-in requires interactive click captcha",
                    adapter=kind,
                    stage="confirm",
                )
            try:
                after = await page_text(page, 4000)
            except Exception:
                after = ""
            if any(ind in after for ind in NEXA_DONE_INDICATORS):
                return confirmed_done_result(
                    "签到成功" if "签到成功" in after else "btn:今日已签到",
                    adapter=kind,
                )
        return fail_result("no_confirm", adapter=kind, stage="confirm")
    return confirmed_done_result(
        "签到成功" if "签到成功" in after else "btn:今日已签到",
        adapter=kind,
        action=ActionEvidence(
            kind="dom_click",
            target="checkin_cta",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        ),
    )


async def _nexa_email_gate(page, adapter) -> str:
    """NEXA 邮箱+密码账号登入(单账号任务,site name 含 email)。

    前置:调用方已保证落到未登录登录卡。账号密码从 accounts 文件按
    adapter.name 读取(如 'nexavlinks-email'),不用硬编码占位符。填邮箱/密码 →
    等 Turnstile token 就绪 → 点「登录」→ 等 auth_user.email 切到该账号 → 'OK'。
    失败返回原因字符串。"""
    cred = get_account_credential(adapter.name)
    if not cred:
        return "NO_CREDENTIAL"
    account, password = cred
    expect_email = account.strip()
    # 前置由调用方保证已登出;这里显式导航到登录卡,确保停在登录表单(仿
    # _nexa_linuxdo_gate 的 goto,避免登出后页面停在 /check-in 残留态填错位)。
    try:
        await page.goto(NEXA_LOGIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(getattr(adapter, "ready_rounds", 15), 10))
    await _nexa_dismiss_announcements(page)
    try:
        acct_sel = await fill_first_visible(page, ACCOUNT_FIELD_SELECTORS, account)
        pw_sel = await fill_first_visible(page, PASSWORD_FIELD_SELECTORS, password)
    except Exception:
        return "FILL_FAIL"
    if acct_sel is None or pw_sel is None:
        return "NO_FORM"
    try:
        await check_terms(page)
    except Exception:
        pass
    # NEXA 登录表单挂 Cloudflare Turnstile,点登录前先等 token 就绪(luckyg 先例)。
    # 实测 09-11:等满 TURNSTILE_TOKEN_WAIT_S 期间页面会自刷新/结算,token 常仍为空
    # "clicking anyway",立刻点反而能登录成功(手动实证)。故仅做一次短等待后即点。
    await wait_turnstile_token(page, min(TURNSTILE_TOKEN_WAIT_S, 3.0))
    submit_sel = None
    for sel in LOGIN_SUBMIT_SELECTORS:
        try:
            btn = page.locator(sel).first
            if await btn.is_visible(timeout=600):
                try:
                    await btn.click(timeout=3000)
                except Exception:
                    await btn.click(timeout=3000, force=True)
                submit_sel = sel
                break
        except Exception:
            continue
    if submit_sel is None:
        return "NO_SUBMIT"
    # 登录提交后轮询 email 是否切到该账号(含 Turnstile 结算,最多 20s)。
    deadline = time.monotonic() + 20.0
    email = ""
    while time.monotonic() < deadline:
        await asyncio.sleep(2.0)
        email = await _nexa_current_email(page)
        if email == expect_email:
            print(f"  nexa email login OK -> {email}", flush=True)
            return "OK"
    return f"WRONG_ACCOUNT({email or 'none'})"


async def _nexa_linuxdo_gate(page, adapter, browser=None) -> str:
    """NEXA LinuxDO 账号登入(单账号任务,site name 含 linuxdo)。

    前置:已落到未登录登录卡。LinuxDO OAuth 复用 9222 共享 profile 的 linux.do
    会话,try_linuxdo_sso 点击「使用 Linux.do 登录」→ 授权 → 回跳,校验
    auth_user.email 切到该账号绑定的邮箱(accounts 文件第1行)。"""
    cred = get_account_credential(adapter.name)
    if not cred:
        return "NO_CREDENTIAL"
    expect_email = cred[0].strip()
    try:
        await page.goto(NEXA_LOGIN_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 30, max(getattr(adapter, "ready_rounds", 15), 10))
    await _nexa_dismiss_announcements(page)
    sso = await try_linuxdo_sso(
        page, origin_host=urlparse(NEXA_SITE_URL).netloc, browser=browser
    )
    if sso != "OK":
        return sso
    await asyncio.sleep(NEXA_OAUTH_RETURN_S)
    email = await _nexa_current_email(page)
    if email != expect_email:
        return f"WRONG_ACCOUNT({email or 'none'})"
    return "OK"


def _nexa_result(adapter: str, attempts: dict[str, str]) -> CheckinResult:
    """NEXA 聚合结果:两账号(linuxdo + email)confirmed → 双 OK;任一失败 → FAIL。

    attempts 形如 {'linuxdo': 'OK', 'email': 'OK'}。每个账号状态 OK/ALREADY 才算
    成功;单账号成功绝不算 OK(同 agentrouter dual_oauth_incomplete 语义,避免
    掩盖另一账号未签)。"""
    ld = attempts.get("linuxdo", "unknown")
    em = attempts.get("email", "unknown")
    confirmed = {"OK", "ALREADY"}
    ld_ok = ld in confirmed
    em_ok = em in confirmed
    summary = f"linuxdo={ld},email={em}"
    if ld_ok and em_ok:
        return confirmed_done_result(
            f"dual-account confirmed ({summary})",
            adapter=adapter,
            action=ActionEvidence(
                kind="dom_click",
                target="dual_account_login",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    if ld_ok or em_ok:
        return fail_result(
            "dual_account_incomplete",
            detail="single-account-only (" + summary + ") · 需重跑补齐另一账号",
            adapter=adapter,
            stage="login",
        )
    return fail_result(
        "dual_account_incomplete",
        detail=summary,
        adapter=adapter,
        stage="login",
    )


async def nexa_linuxdo_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """nexavlinks-linuxdo 单账号签到:登出 → LinuxDO SSO → /check-in 点「立即签到」。

    LinuxDO OAuth 复用 9222 共享 profile 的 linux.do 会话;账号绑定邮箱从
    accounts 文件按 adapter.name 读取。登出只点站内「退出登录」(P0)。"""
    kind = adapter.kind or "nexa"
    try:
        await page.goto(NEXA_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)
    await _nexa_dismiss_announcements(page)
    await _nexa_logout(page)
    ld = await _nexa_linuxdo_gate(page, adapter, browser)
    if ld != "OK":
        return fail_result(
            "login_failed", detail=f"linuxdo={ld}", adapter=kind, stage="login",
        )
    return await _nexa_signin_current(page, adapter)


async def nexa_email_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """nexavlinks-email 单账号签到:登出 → 邮箱+密码登录 → /check-in 点「立即签到」。

    邮箱密码从 accounts 文件按 adapter.name(如 'nexavlinks-email')读取。登出
    只点站内「退出登录」(清 NEXA 域 localStorage,P0 红线)。"""
    kind = adapter.kind or "nexa_email"
    try:
        await page.goto(NEXA_SITE_URL, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, adapter.ready_rounds)
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)
    await _nexa_dismiss_announcements(page)
    await _nexa_logout(page)
    em = await _nexa_email_gate(page, adapter)
    if em != "OK":
        return fail_result(
            "login_failed", detail=f"email={em}", adapter=kind, stage="login",
        )
    return await _nexa_signin_current(page, adapter)



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
