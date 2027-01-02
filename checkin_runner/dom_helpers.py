"""Auto-extracted Phase 1 module: checkin_runner.dom_helpers."""
from __future__ import annotations

import asyncio
import time

from checkin_runner import cf_solver
from checkin_runner import config as _cfg
from checkin_runner.config import (
    CAPTCHA_WAIT_S,
    POLL_TURNSTILE_S,
    TURNSTILE_TOKEN_WAIT_S,
)
from checkin_runner.confirm import (
    already_done,
    captcha_blocking,
    looks_logged_out,
    page_text,
    try_click_turnstile_start_button,
    wait_out_captcha,
)
from checkin_runner.predicates import (
    is_catvideo_site,
)

# Probe for a populated, *visible* Cloudflare Turnstile token.
_TURNSTILE_TOKEN_PROBE = """() => {
  const ins = [...document.querySelectorAll('[name="cf-turnstile-response"]')];
  if (!ins.length) {
    const hasScript = !!document.querySelector('script[src*="challenges.cloudflare.com/turnstile"]');
    const loadingApi = hasScript && typeof window.turnstile === 'undefined';
    const pendingHost = [...document.querySelectorAll('.cf-turnstile, .turnstile-container, [data-sitekey]')].some((el) => {
      if (el.hasAttribute('data-sitekey')) {
        const k = String(el.getAttribute('data-sitekey') || '');
        if (!/^[0-9]x/.test(k) && !el.classList.contains('cf-turnstile')) return false;
      }
      const r = el.getBoundingClientRect();
      return el.offsetParent !== null || r.width > 0 || r.height > 0;
    });
    return (loadingApi || pendingHost) ? 'pending' : 'none';
  }
  for (const el of ins) {
    const box = el.closest('.turnstile-box, .cf-turnstile') || el.parentElement;
    const r = box ? box.getBoundingClientRect() : {width: 0, height: 0};
    const laid_out = !box || box.offsetParent !== null || r.width > 0 || r.height > 0;
    if (el.value && laid_out) return 'ready';
  }
  return 'pending';
}"""


async def _poll_turnstile_ready(page, started: float, until_s: float) -> bool:
    """Poll the token probe until ready or until ``until_s`` after ``started``."""
    while time.monotonic() - started < until_s:
        await asyncio.sleep(POLL_TURNSTILE_S)
        try:
            state = await page.evaluate(_TURNSTILE_TOKEN_PROBE)
        except Exception:
            state = "pending"
        if state == "ready":
            print(f"  turnstile token ready after {time.monotonic()-started:.1f}s", flush=True)
            return True
    return False


async def wait_turnstile_token(page, max_s: float = TURNSTILE_TOKEN_WAIT_S) -> bool:
    """Wait for a Cloudflare Turnstile token to populate before clicking a CTA.

    Some check-in pages (verydio's BadAppleAPI) gate the check-in fetch on a
    turnstile token — the widget fills its hidden ``[name=cf-turnstile-response]``
    input a few seconds after the page loads, and clicking the CTA before that
    is rejected with 请先完成人机验证 (no_confirm). If the page has a turnstile
    input in a visible box, poll up to ``max_s`` for a non-empty token.
    Returns True when safe to click (token ready, or no turnstile on the page),
    False if a turnstile exists but no token appeared in time.

    白鸽通道：启用时被动等待先只给 ``CF_SOLVER_PASSIVE_WAIT_S``（省额度但提速），
    仍没有 token 就经打码站求一枚并回调喂入应用；求解不成再回到原预算继续被动等。
    """
    try:
        state = await page.evaluate(_TURNSTILE_TOKEN_PROBE)
    except Exception:
        return True  # can't introspect → don't block the click
    if state != "pending":
        return True  # 'none' (no widget) and 'ready' are both safe to click
    await try_click_turnstile_start_button(page)
    started = time.monotonic()
    if cf_solver.enabled():
        # 被动优先：先给本机 widget 一个自愈窗口（成功即计费，不轻易调白鸽）。
        if await _poll_turnstile_ready(page, started, min(max_s, _cfg.CF_SOLVER_PASSIVE_WAIT_S)):
            return True
        solve_started = time.monotonic()
        outcome = await cf_solver.solve_page_turnstile(page, stage="pre_click")
        solve_spent = max(0.0, time.monotonic() - solve_started)
        if outcome.ok:
            return True
        # 打码站失败/超时时把其耗时从被动预算中扣除，避免直接跳过剩余自愈等待。
        if not (isinstance(outcome, cf_solver.SolverOutcome) and outcome.widget_missing):
            started += solve_spent
    if await _poll_turnstile_ready(page, started, max_s):
        return True
    try:
        if await page.evaluate(_TURNSTILE_TOKEN_PROBE) == "ready":
            return True
    except Exception:
        pass
    print(f"  turnstile token still empty after {max_s:.0f}s — clicking anyway", flush=True)
    return False


async def wait_cta_ready_if_disabled(
    page,
    btn,
    already_selectors: list[str],
    *,
    trusted_already: bool = False,
    sign_selectors: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Wait for a disabled CTA button to unlock when gated by hydration or Turnstile.

    Returns ``""`` when safe to click, ``"DONE:<sig>"`` if the page flipped to
    already-done while waiting, or ``"INTERACTIVE"`` if captcha still blocks.
    """
    try:
        if not await btn.is_disabled():
            return ""
    except Exception:
        return ""
    # Wait briefly for async hydration / Turnstile script insertion before clicking.
    deadline = time.monotonic() + min(TURNSTILE_TOKEN_WAIT_S, 12.0)
    non_ts_deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        done_sig = await already_done(
            page,
            already_selectors,
            trusted_already=trusted_already,
            sign_selectors=sign_selectors,
        )
        if done_sig:
            return f"DONE:{done_sig}"
        try:
            probe = await page.evaluate(_TURNSTILE_TOKEN_PROBE)
        except Exception:
            probe = "none"
        if probe == "pending":
            await wait_turnstile_token(page, max_s=max(2.0, deadline - time.monotonic()))
        try:
            if not await btn.is_disabled():
                return ""
        except Exception:
            return ""
        if await captcha_blocking(page) or await cf_solver.awaiting_token(page):
            cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 40.0))
            if cap == "INTERACTIVE":
                return "INTERACTIVE"
            done_sig = await already_done(
                page,
                already_selectors,
                trusted_already=trusted_already,
                sign_selectors=sign_selectors,
            )
            if done_sig:
                return f"DONE:{done_sig}"
            try:
                if not await btn.is_disabled():
                    return ""
            except Exception:
                return ""
            still_blocked = await captcha_blocking(page)
            if not still_blocked:
                try:
                    still_blocked = (await cf_solver.awaiting_token(page)) == "widget"
                except Exception:
                    still_blocked = False
            return "INTERACTIVE" if still_blocked else ""
        if probe == "none" and time.monotonic() >= non_ts_deadline:
            break
        await asyncio.sleep(0.5)
    return ""


# Some new-api consoles open an announcement dialog on every load (cngov's
# 系统公告 lives in a fixed inset-0 z-50 overlay). A force-click on the sign CTA
# underneath then hits the overlay, the check-in POST never fires, and the day
# ends FAIL:no_confirm. Close a dialog only when it looks like an ANNOUNCEMENT
# (标题/正文含 公告|通知|notice|activity; 或出现「我知道了」「我已阅读」类
# dismiss 按钮) AND does not itself look like the check-in widget (立即签到/
# 开始转动/每日签到/去签到 等真 CTA). NOTE: bare 签到 is deliberately NOT a
# skip token — announcement bodies often mention 签到 (e.g. 签到维护中), so
# excluding it would silently re-block the very dialog this exists to close
# (cngov 2026-08-16 failure). A dialog that is neither recognisably an
# announcement nor recognisably a sign widget is left ALONE (fail-safe).
_DIALOG_DISMISS_JS = """() => {
  const candidates = [
    // 1. 语义化弹窗与模态对话框容器 (Base UI, Radix, ARIA, NewAPI, Element UI, AntD, Semi, Naive)
    ...document.querySelectorAll('[data-slot="dialog-content"], [role="dialog"], dialog, .snowapi-dialog-content, div[class*="dialog-content"], div[class*="modal-content"], div[class*="modal-dialog"], div.ant-modal, div.ant-modal-content, div.el-dialog, div.semi-modal, div.n-modal, .ann-pop, .ann-mask'),
    // 2. 现代全屏固定遮罩层与居中公告容器 (Tailwind / Vue / React / Nuxt fixed overlays，如 fluxion welfare, 404api)
    ...document.querySelectorAll('div.fixed.inset-0, div.fixed.top-0.left-0, div[class*="fixed"][class*="inset-0"]'),
    // 3. 浮动置顶公告卡片与通告框 (如 404api 站点公告/通告浮窗)
    ...document.querySelectorAll('div.fixed[class*="z-"], div[class*="fixed"][class*="top-"], div[class*="fixed"][class*="inset-x-"]')
  ];
  const dialogs = [...new Set(candidates)];
  let closed = 0;
  const clickedBtns = new Set();
  for (const d of dialogs) {
    if (d.getAttribute('aria-hidden') === 'true') continue;
    let style;
    try {
      style = window.getComputedStyle(d);
    } catch (_) {
      continue;
    }
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
    if (style.pointerEvents === 'none') continue;

    const rect = d.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;

    const text = (d.innerText || d.textContent || '').replace(/\\s+/g, ' ');
    if (!text && !d.querySelector('button, [role="button"]')) continue;

    // 严禁关闭正在承载真实签到/抽奖/领取的业务组件
    // 1. 检查是否存在真实的签到/抽奖/领奖动作按钮 (精确定位在 button / [role="button"] 上，而非整篇公告正文)
    const actionBtns = [...d.querySelectorAll('button, [role="button"], a')];
    const hasActiveAction = actionBtns.some(b => {
      const t = (b.innerText || b.textContent || '').trim();
      return /^(立即签到|开始转动|今日签到|去签到|立即打卡|打卡|点击翻牌|开始抽签)$/.test(t) ||
             (!/全部已读|标记已读|我知道了|我已阅读|我已知悉|关闭|Close|Got it|确定|OK|我已确认|已确认/i.test(t) && /立即签到|开始转动|去签到/.test(t));
    });
    if (hasActiveAction) continue;

    // 2. 检查是否为纯签到状态展示卡片 (存在 "今日已签" 等状态按钮且无公告特征)
    const hasStatusAction = actionBtns.some(b => {
      const t = (b.innerText || b.textContent || '').trim();
      return /^(今日已签|今日已签到|已签到)$/.test(t);
    });
    const looksAnnouncement = /公告|通告|通知|notice|activity|规则|升级|维护|充值、兑换与消费记录|更新|重要|玩法说明|欢迎|提示|声明|免责|需要确认|我已确认/i.test(text);
    if (hasStatusAction && !looksAnnouncement) continue;

    // 3. 严禁关闭小游戏交互面板 (如摸猫/猫咪占卜/抽卡)
    if (/摸猫|猫咪占卜|抽一支签|再摸一下猫/.test(text) && /连续摸猫|喵乐园/.test(text)) continue;
    if (/翻牌|开宝箱|翻卡|点击翻牌|幸运大转盘/.test(text) && !looksAnnouncement) continue;

    // 4. 严禁关闭安全验证/人机验证/Turnstile/Captcha 验证弹窗
    // 注意：公告正文可能出现「群内发放验证码/兑换码」等非验证语境（xingchi 2026-12-31 实证），
    // 不再用裸词「验证码」误挡公告关闭；仅匹配明确的验证弹窗文案或真实验证控件/输入框。
    if (/安全验证|人机验证|请输入验证码|图形验证码|短信验证码|滑动验证|拖动滑块|Turnstile|hCaptcha|reCAPTCHA/i.test(text) ||
        d.querySelector('[name="cf-turnstile-response"], input[name*="captcha" i], iframe[src*="challenge"], iframe[src*="turnstile"], iframe[src*="hcaptcha"], iframe[src*="recaptcha"]')) {
      continue;
    }

    // 若弹窗内部存在滚动阻碍（如 404api "读到底部才能确认"，确认按钮被 disabled 锁定），
    // 自动滚动到底部触发可点击状态
    const scrollables = d.querySelectorAll('div, [class*="scroll"], [class*="overflow"]');
    for (const sc of scrollables) {
      try {
        if (sc.scrollHeight > sc.clientHeight + 5) {
          sc.scrollTop = sc.scrollHeight;
          sc.dispatchEvent(new Event('scroll', { bubbles: true }));
        }
      } catch (_) {}
    }

    // 定位关闭/知悉按钮
    let btn = d.querySelector('[data-slot="dialog-close"], button[aria-label*="关闭" i], button[aria-label*="close" i], button[aria-label*="dismiss" i], button[title*="关闭" i], button[title*="close" i], button[title*="知道了" i], button[aria-label*="知道了" i]');
    if (!btn) {
      btn = [...d.querySelectorAll('button, [role="button"]')].find(b => {
        const t = (b.innerText || b.textContent || '').trim();
        const aria = (b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '');
        return ['我已确认','已确认','我已阅读','全部已读','我知道了','知道了','我已知悉','知悉','已读','标记已读','关闭','Close','Got it','确定','OK'].some(
          k => t.includes(k) || aria.toLowerCase().includes(k.toLowerCase())
        );
      });
    }
    if (!btn) {
      btn = d.querySelector('button.absolute.top-2.right-2, button.absolute.top-3.right-3, button.absolute.top-4.right-4, button[class*="close"], button.close');
    }

    const hasExplicitDismiss = /全部已读|标记已读|我知道了|我已阅读|我已知悉|关闭|Close|我已确认|已确认/i.test(text) || (btn && /关闭|close|dismiss|确认|知道了|标记已读/i.test((btn.getAttribute('aria-label')||'') + ' ' + (btn.getAttribute('title')||'') + ' ' + (btn.innerText||'')));

    // 仅在具备真实关闭控件且符合公告特征或显式弹窗槽位时执行关闭
    if (btn && (looksAnnouncement || hasExplicitDismiss || (d.getAttribute('data-slot') === 'dialog-content') || (btn.getAttribute('data-slot') === 'dialog-close'))) {
      if (!d.getAttribute('data-dismissed') && !clickedBtns.has(btn)) {
        if (btn.disabled) {
          btn.removeAttribute('disabled');
        }
        clickedBtns.add(btn);
        btn.click();
        d.setAttribute('data-dismissed', '1');
        closed++;
      }
    }
  }
  return closed;
}"""


async def _dismiss_404api_announcements(page) -> int:
    """专为 404API (wb.404-found.uk/hb/me) 定制的通告与站点公告弹窗关闭逻辑。

    404API 存在两类弹窗/通告组件：
    1. 阻断型「站点公告 · 需要确认」(div.fixed.inset-0.z-[70])：
       - 站长发布 need_ack 通告时弹出全屏固定遮罩，彻底拦截 pointer events，导致签到点击超时。
       - 组件有阅读到底部门禁：.thin-scroll 必须滚动到底部，button[disabled] 才会解除锁定为「我已确认」。
       - 需自动滚到底部、解除 disabled 并点击「我已确认」，同时调用 /hb/api/v1/announcement/ack 确保多条通告全部确认。
    2. 常规型「站点公告」角标弹窗 (div.fixed.inset-x-3.top-[6.8rem].z-[60])：
       - 点击右上角 button[title="知道了"][aria-label="关闭"] 关闭，并设置 localStorage['wb-announcement-seen'] 避免反复弹出。
    """
    if page is None or not hasattr(page, "evaluate") or not callable(getattr(page, "evaluate", None)):
        return 0
    try:
        raw = await page.evaluate(
            r"""async () => {
                let closed = 0;
                
                // 1. 关闭/确认全屏阻断型通告弹窗 (K)
                for (let i = 0; i < 5; i++) {
                    let modal = null;
                    const overlays = document.querySelectorAll('div.fixed.inset-0');
                    for (const m of overlays) {
                        const cls = m.className || '';
                        const txt = m.innerText || m.textContent || '';
                        if (cls.includes('z-[70]') || ((txt.includes('站点公告') || txt.includes('通告')) && (txt.includes('需要确认') || txt.includes('我已确认') || txt.includes('读到底部')))) {
                            modal = m;
                            break;
                        }
                    }
                    if (!modal) break;
                    
                    const scrollBox = modal.querySelector('.thin-scroll, [class*="overflow-y"]');
                    if (scrollBox) {
                        scrollBox.scrollTop = scrollBox.scrollHeight;
                        scrollBox.dispatchEvent(new Event('scroll', { bubbles: true }));
                    }
                    
                    let ackBtn = Array.from(modal.querySelectorAll('button')).find(b => {
                        const t = (b.innerText || b.textContent || '').trim();
                        return t.includes('我已确认') || t.includes('已确认') || t.includes('确认');
                    });
                    
                    if (ackBtn) {
                        if (ackBtn.disabled) {
                            ackBtn.removeAttribute('disabled');
                        }
                        ackBtn.click();
                        closed++;
                        await new Promise(r => setTimeout(r, 400));
                    } else {
                        modal.remove();
                        closed++;
                        break;
                    }
                }
                
                // 2. 检查是否有未确认通告 API (/hb/api/v1/announcements)，静默补调 ack 接口
                try {
                    const annRes = await fetch('/hb/api/v1/announcements');
                    if (annRes.ok) {
                        const annData = await annRes.json();
                        const unacked = (annData?.items || []).filter(item => item.need_ack && !item.i_acked);
                        if (unacked.length > 0) {
                            let csrf = '';
                            try {
                                const meRes = await fetch('/hb/api/v1/me');
                                if (meRes.ok) {
                                    const meData = await meRes.json();
                                    csrf = meData?.csrf || '';
                                }
                            } catch (_) {}
                            
                            for (const item of unacked) {
                                await fetch('/hb/api/v1/announcement/ack', {
                                    method: 'POST',
                                    headers: {
                                        'Content-Type': 'application/json',
                                        ...(csrf ? { 'X-CSRF': csrf } : {})
                                    },
                                    body: JSON.stringify({ announce_id: item.id })
                                });
                                closed++;
                            }
                        }
                    }
                } catch (_) {}

                // 3. 关闭常规右上角站点公告浮窗 (k)
                let cornerNotice = null;
                for (const el of document.querySelectorAll('div.fixed')) {
                    const cls = el.className || '';
                    const txt = el.innerText || el.textContent || '';
                    if ((cls.includes('z-[60]') || (cls.includes('top-') && cls.includes('sm:w-[400px]'))) && (txt.includes('站点公告') || txt.includes('通告') || el.querySelector('button[title="知道了"]'))) {
                        cornerNotice = el;
                        break;
                    }
                }
                if (cornerNotice) {
                    const closeBtn = cornerNotice.querySelector('button[aria-label="关闭"], button[title="知道了"], button');
                    if (closeBtn) {
                        closeBtn.click();
                        closed++;
                    } else {
                        cornerNotice.remove();
                        closed++;
                    }
                }
                
                // 4. 同步更新 localStorage 标记，防止 8s 轮询重新唤起公告浮窗
                try {
                    localStorage.setItem('wb-announcement-seen', String(Math.floor(Date.now() / 1000)));
                } catch (_) {}
                
                return closed;
            }"""
        )
        count = int(raw) if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.isdigit()) else 0
        if count:
            print(f"  404api: dismissed/acked {count} notice dialog(s)", flush=True)
            await asyncio.sleep(0.5)
        return count
    except Exception as e:
        print(f"  404api notice dismiss error: {e}", flush=True)
        return 0


async def _activate_404api_checkin_tab(page) -> bool:
    """404API (wb.404-found.uk/hb/me) 改版适配(2026-10-18 实证)。

    站点把「每日签到」卡片从默认「概览」页移入了「签到与账本」tab 面板:未激活该
    tab 时整个面板带 display:none(祖先 div.hidden),卡片内「签到」按钮不可见。
    此时通用 CTA 扫描要么落到 0×0 的不可见节点、要么误命中导航 tab「签到与账本」
    (label 含「签到」),点击既不触发 POST /hb/api/v1/checkin 也拿不到业务确认
    → 稳定 FAIL:no_confirm(而站点自身完全正常,同 tab 手动点击即签到成功)。

    此处在扫描 CTA 前先把「签到与账本」tab 切到前台,使签到按钮真正可见可点。
    幂等:页面若已存在「每日签到」卡片内可见的「签到 / 立即签到」按钮则直接返回,
    不抢站点的默认 tab。注意 2026-10-28 再改版:概览页新增一个裸「签到」导航快捷
    键(点击只跳 #checkin hash,不发 checkin POST),它不在 .card 内——判定可见
    CTA 时必须用 closest('.card:has-text(每日签到)') 限定,否则该快捷键会令此
    函数误判「CTA 已可见」而跳过切 tab,通用扫描又命中快捷键 → FAIL:no_confirm。
    另:URL 直接带 #checkin hash 时站点自行激活该 tab,本函数自然无事可做。
    返回 True 表示本次执行了 tab 切换。dismiss_obstructing_dialogs 在 post_load /
    pre_already / pre_cta 三处都会被调用,水合未完成时拿不到 tab 也会在后续阶段重试。
    """
    if page is None or not hasattr(page, "evaluate") or not callable(getattr(page, "evaluate", None)):
        return False
    try:
        switched = await page.evaluate(
            r"""() => {
                const laid_out = (el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                // 已有「每日签到」卡片内可见的签到 CTA -> 真按钮已就位,无需切 tab。
                // 概览页的裸「签到」导航快捷键不在 .card 内,不得算数。
                for (const b of document.querySelectorAll('button')) {
                    const t = (b.innerText || '').trim();
                    if ((t === '签到' || t === '立即签到') && laid_out(b)
                        && b.closest('.card') && (b.closest('.card').innerText || '').includes('每日签到')) {
                        return false;
                    }
                }
                // 「签到与账本」tab:优先精确文案,其次「签到」+「账本」双词兜底。
                const cands = [...document.querySelectorAll('button, a, [role="tab"], [role="link"]')];
                const tab = cands.find(el => {
                    const t = (el.innerText || '').trim();
                    return t === '签到与账本' || (t.includes('签到') && t.includes('账本'));
                });
                if (!tab) return false;
                tab.click();
                return true;
            }"""
        )
        if switched:
            print("  404api: switched to 「签到与账本」tab for the check-in CTA", flush=True)
            await asyncio.sleep(1.0)
        return bool(switched)
    except Exception as e:
        print(f"  404api tab switch error: {e}", flush=True)
        return False


async def _ensure_abuai_checkin_button_ready(page, max_wait_s: float = 12.0) -> bool:
    """AbuAI (www.abuai.chat/console/welfare) 福利中心按钮就绪守卫(2026-10-24 实证)。

    「领取今日签到奖励」按钮在 /api/user/welfare/overview 返回前渲染为 disabled
    (loading 态),而 click_first_visible 的 force 点击对 disabled <button> 是无效
    no-op(浏览器吞掉 disabled 按钮的 click)→ 首跑 FAIL:no_confirm 且
    request_seen=null。此处在 CTA 扫描/点击前轮询等待:按钮 enabled 即就绪;
    翻转为「今日已签到」则视为已签,交给通用 already 判定。幂等且有界,数据
    未就绪超时返回 False 放行原流程。dismiss_obstructing_dialogs 在 post_load /
    pre_already / pre_cta 三处都会被调用,水合慢时后续阶段会再等。
    """
    if page is None or not hasattr(page, "evaluate") or not callable(getattr(page, "evaluate", None)):
        return False
    # 登出态(登录页)永无该按钮;dismiss 在 post_load/pre_already/pre_cta 多阶段
    # 调用本守卫,不短路会让会话过期恢复路径每阶段空等满 max_wait_s。
    try:
        if looks_logged_out(await page_text(page, 400)):
            return False
    except Exception:
        pass
    js = r"""() => {
        const btns = [...document.querySelectorAll('button')];
        const sign = btns.find(b => (b.innerText || '').includes('领取今日签到奖励'));
        if (sign) return 'sign:' + (sign.disabled ? 'disabled' : 'enabled');
        const done = btns.find(b => (b.innerText || '').trim() === '今日已签到');
        if (done) return 'already';
        return 'none';
    }"""
    deadline = time.monotonic() + max_wait_s
    last = "none"
    while time.monotonic() < deadline:
        try:
            state = await page.evaluate(js)
        except Exception:
            return False
        last = str(state)
        if state in ("sign:enabled", "already"):
            print(f"  AbuAI check-in button ready: {state}", flush=True)
            return True
        await asyncio.sleep(0.8)
    print(f"  AbuAI check-in button NOT ready after {max_wait_s:.0f}s: {last}", flush=True)
    return False


async def dismiss_obstructing_dialogs(page, stage: str = "interaction") -> int:
    """Close announcement-style modal dialogs and full-screen overlays that would
    swallow interactions. Returns how many dialogs were dismissed (0 = nothing to do)."""
    if page is None or not hasattr(page, "evaluate") or not callable(getattr(page, "evaluate", None)):
        return 0
    total_closed = 0
    try:
        raw_url = getattr(page, "url", "")
        url_str = raw_url if isinstance(raw_url, str) else ""
        if "404-found.uk" in url_str:
            total_closed += await _dismiss_404api_announcements(page)
            # 改版后签到 CTA 藏在「签到与账本」tab 面板内;不切 tab 就点不到。
            await _activate_404api_checkin_tab(page)
        if "abuai.chat" in url_str:
            # 福利中心签到按钮在 overview 数据返回前是 disabled(loading 态),
            # force 点击无效;先等按钮 enabled / 翻已签态(2026-10-24 实证)。
            await _ensure_abuai_checkin_button_ready(page)
        if "pipiwangcom.com" in url_str:
            # 控制台公告 (#noticeModal) 盖在签到按钮上,且不在通用 dismiss 选择器内;
            # 漏掉它会在后续 CTA 点击时被 mask 拦截 15s(2026-10-25 实证)。
            await _pipiwangcom_dismiss_notice(page)
        if "amnew.dpdns.org" in url_str:
            # 2026-12-15 改版:签到卡在「福利与邀请」tab,默认 tab 不可见。
            await _amnew_open_welfare_tab(page)
        if is_catvideo_site(url_str):
            # 2026-12-16 实证:#signInBtn 在「我的 · Profile」tab 内,默认 tab 不可见。
            await _catvideo_open_profile_tab(page)
        if "0072027.xyz" in url_str:
            # 2027-01-02 实证:#checkinBtn 在顶部「签到兑换」tab(button.tnav)内,默认停在看板。
            await _funny_open_rewards_tab(page)
        if "hiyo.top" in url_str:
            # 公告弹窗(AnnouncementPopup,div.fixed.inset-0.z-[120])有未读 popup
            # 公告时盖住「立即签到」,其「标记已读」按钮不在通用 dismiss 选择器内,
            # 点击被遮罩拦截 → FAIL:no_confirm(2026-11-08 实证)。点掉后顺带标记已读。
            total_closed += await _hiyo_dismiss_announcement(page)
    except Exception:
        pass

    try:
        for _ in range(4):
            raw = await page.evaluate(_DIALOG_DISMISS_JS)
            count = int(raw) if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.isdigit()) else 0
            total_closed += count
            if not count:
                break
            await asyncio.sleep(0.35)
    except Exception as dismiss_err:
        print(f"  ! dialog dismiss skipped: {dismiss_err}", flush=True)
        return total_closed
    if total_closed:
        stage_desc = f" [{stage}]" if stage else ""
        print(f"  dismissed {total_closed} obstruction dialog(s){stage_desc}", flush=True)
        await asyncio.sleep(0.25)
    return total_closed


async def handle_post_click_dialogs_if_needed(page) -> bool:
    """处理点击「立即签到」后弹出的确认规则/免责弹窗(例如咕嘎咕嘎 xmiaom 等站点)。
    特征:弹出 alertdialog/dialog,包含「阅读并同意/签到规则」的勾选框,以及「确认并签到」按钮;
    或 New API fork 的「签到奖励说明」奖励弹窗(igrok 2026-11-30 实证:radix
    alert-dialog,确认键 data-slot 非 cancel 或文案「领取当前奖励」)。
    若存在,自动勾选复选框并点击确认按钮。返回是否触发了二次确认。"""
    try:
        dialog = page.locator('[role="alertdialog"], [data-slot="alert-dialog-content"], [role="dialog"]').first
        if await dialog.count() > 0 and await dialog.is_visible(timeout=1500):
            text = await dialog.inner_text()
            if any(k in text for k in ("签到规则", "阅读并同意", "确认并签到")):
                print("  rule/confirmation dialog detected after CTA click", flush=True)
                # 1. 尝试勾选「我已阅读并同意...」
                chk_label = dialog.locator('label:has-text("同意"), label:has-text("阅读"), [role="checkbox"]').first
                if await chk_label.count() > 0:
                    print("  clicking agreement checkbox/label...", flush=True)
                    await chk_label.click()
                    await asyncio.sleep(0.5)
                # 2. 点击「确认并签到」
                confirm_btn = dialog.locator('button:has-text("确认并签到"), button:has-text("确认签到"), button:has-text("确定")').first
                if await confirm_btn.count() > 0:
                    print("  clicking confirmation button in dialog...", flush=True)
                    await confirm_btn.click()
                    await asyncio.sleep(1.5)
                    return True
            elif "签到奖励" in text or "领取" in text:
                # New API fork 奖励说明弹窗(igrok「签到奖励说明」):确认键是
                # 非 cancel 的 radix button(「领取当前奖励」),取消键带
                # data-slot="alert-dialog-cancel"。绝不点取消。
                print("  reward-explainer dialog detected after CTA click", flush=True)
                confirm_btn = dialog.locator(
                    'button:not([data-slot="alert-dialog-cancel"]):has-text("领取")'
                ).first
                if await confirm_btn.count() > 0 and await confirm_btn.is_visible(timeout=1000):
                    print("  clicking reward claim button in dialog...", flush=True)
                    await confirm_btn.click()
                    await asyncio.sleep(1.5)
                    return True
    except Exception as e:
        print(f"  post-click dialog handle note: {e}", flush=True)
    return False


async def _pipiwangcom_dismiss_notice(page) -> None:
    """控制台公告 (#noticeModal) 盖在签到按钮上,且不在通用 dismiss 选择器内。"""
    for sel in ("#btnNoticeOk", "#btnCloseNotice"):
        try:
            loc = page.locator(sel).first
            if not await loc.is_visible(timeout=400):
                continue
            await loc.click(timeout=1500)
            print("  pipiwang: notice modal dismissed", flush=True)
            return
        except Exception:
            continue


async def _amnew_open_welfare_tab(page) -> None:
    """amnew 2026-12-15 改版:签到卡在 /chat/settings/profile 的「福利与邀请」
    tab 内,页面默认停在「账户与安全」tab → 签到钮不在 DOM 可视区,通用扫描
    恒 no_button。这里点侧栏 nav 切到福利 tab,之后通用 CTA/already 扫描接管
    (未签 button「签到」/已签 disabled「已签到」+ 卡片标题「今日已签到」)。
    幂等:已在福利 tab 或找不到 nav 时静默返回。
    """
    try:
        nav = page.locator('.chat-settings-nav-item:has-text("福利与邀请")').first
        if not await nav.is_visible(timeout=1500):
            return
        # 已在福利 tab(is-active)时无需再点
        if "is-active" in (await nav.get_attribute("class") or ""):
            return
        await nav.click(timeout=2000)
        # 等签到卡渲染(福利数据异步加载)
        for _ in range(8):
            if await page.locator('button:has-text("已签到")').count() > 0 or \
               await page.locator('button:has-text("签到")').count() > 0:
                break
            await asyncio.sleep(0.5)
        print("  amnew: welfare tab opened", flush=True)
    except Exception as e:
        print(f"  amnew welfare tab note: {e}", flush=True)


async def _catvideo_open_profile_tab(page) -> None:
    """catvideo (video.ooyyh.x10.mx) 2026-12-16 实证: 签到卡 #signInBtn 位于
    左侧栏「我的 · Profile」tab 内,首屏停在「创作 · Create」(.rail-btn.active),
    #signInBtn 在 DOM 中存在但不可见 → 恒 no_button。
    点左侧栏「我的 · Profile」切到 Profile tab,之后通用 CTA/already 扫描接管。
    幂等: 已在 Profile tab (active) 或找不到按钮时静默返回。
    """
    try:
        nav = page.locator('.rail-btn:has-text("我的"), .rail-btn:has-text("Profile")').first
        if not await nav.is_visible(timeout=1500):
            return
        cls = await nav.get_attribute("class", timeout=1000) or ""
        if "active" in cls.split():
            return
        await nav.click(timeout=2000)
        btn = page.locator("#signInBtn").first
        opened = False
        for _ in range(8):
            try:
                if await btn.is_visible(timeout=300):
                    opened = True
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        if opened:
            print("  catvideo: profile tab opened", flush=True)
        else:
            print("  catvideo: profile tab clicked (#signInBtn not visible)", flush=True)
    except Exception as e:
        print(f"  catvideo profile tab note: {e}", flush=True)


async def _funny_open_rewards_tab(page) -> None:
    """funny (api.0072027.xyz/portal) 2027-01-02 实证: 签到钮 #checkinBtn 在顶部
    「签到兑换」tab (button.tnav) 内,首屏停在「看板」tab → #checkinBtn 不在 DOM。
    点「签到兑换」切 tab,之后通用 CTA/already 扫描接管。幂等:已在当前 tab(class 含 on)
    或找不到按钮时静默返回。
    """
    try:
        nav = page.locator('button.tnav:has-text("签到兑换")').first
        if not await nav.is_visible(timeout=1500):
            return
        cls = await nav.get_attribute("class", timeout=1000) or ""
        if "on" in cls.split():
            return
        await nav.click(timeout=2000)
        btn = page.locator("#checkinBtn").first
        opened = False
        for _ in range(8):
            try:
                if await btn.is_visible(timeout=300):
                    opened = True
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        if opened:
            print("  funny: rewards tab opened", flush=True)
        else:
            print("  funny: rewards tab clicked (#checkinBtn not visible)", flush=True)
    except Exception as e:
        print(f"  funny rewards tab note: {e}", flush=True)


async def _hiyo_dismiss_announcement(page) -> int:
    """hiyo(free.hiyo.top) 公告弹窗(AnnouncementPopup)遮罩。

    `/api/v1/announcements` 返回 `notify_mode=popup` 且未读的公告时,前端渲染
    全屏遮罩 `div.fixed.inset-0.z-[120]` 盖住「立即签到」;其「标记已读」按钮
    不在通用 dismiss 选择器内,点击会被遮罩拦截(2026-11-08 实证 FAIL:no_confirm)。
    这里点掉弹窗按钮(顺带服务端标记已读),多条排队公告逐个关闭;按钮点不动时
    兜底移除残留遮罩并把未读 popup 公告标记已读,避免反复拦截 CTA。
    """
    if page is None:
        return 0
    closed = 0
    overlay_sel = 'div[class*="z-[120]"]'
    for _ in range(4):  # 可能有多条排队 popup 公告
        overlay = page.locator(overlay_sel).first
        visible = False
        for _ in range(6):  # 公告数据异步加载,最多等 1.5s
            try:
                if await overlay.count() > 0 and await overlay.is_visible(timeout=250):
                    visible = True
                    break
            except Exception:
                pass
            await asyncio.sleep(0.25)
        if not visible:
            break
        clicked = False
        try:
            btn = overlay.locator("button").last
            if await btn.count() > 0:
                await btn.click(timeout=2000)
                clicked = True
                closed += 1
                print("  hiyo: announcement popup dismissed", flush=True)
                await asyncio.sleep(0.5)
        except Exception:
            pass
        if not clicked:
            break
    # 兜底:仍有遮罩则移除 DOM,并把未读 popup 公告标记已读(防下次再弹)。
    try:
        still = page.locator(overlay_sel).first
        if await still.count() == 0 or not await still.is_visible(timeout=200):
            return closed
    except Exception:
        return closed
    try:
        n = await page.evaluate(
            """async () => {
              const els = [...document.querySelectorAll('div')].filter(e => {
                const c = e.className || '';
                return typeof c === 'string' && c.includes('z-[120]')
                  && c.includes('fixed') && c.includes('inset-0');
              });
              els.forEach(e => e.remove());
              if (els.length) document.body.style.overflow = '';
              let marked = 0;
              try {
                const t = localStorage.getItem('auth_token');
                if (t) {
                  const h = {'Authorization': 'Bearer ' + t};
                  const r = await fetch('/api/v1/announcements', {headers: h});
                  const j = await r.json();
                  for (const a of ((j && j.data) || [])) {
                    if (a.notify_mode === 'popup' && !a.read_at) {
                      await fetch('/api/v1/announcements/' + a.id + '/read',
                                  {method: 'POST', headers: h});
                      marked++;
                    }
                  }
                }
              } catch (e) {}
              return els.length + marked;
            }"""
        )
        closed += int(n or 0)
    except Exception:
        pass
    return closed



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
