"""Auto-extracted Phase 1 module: checkin_runner.balance."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from checkin_core.models import ActionEvidence
from checkin_core.models import BalanceEvidence

from checkin_runner.config import (
    CheckinResult,
)
from checkin_runner.models import (
    SiteAdapter,
    ok_result,
)
from checkin_runner.predicates import (
    is_fengwind_site,
    is_relayfor_name,
    is_relayfor_site,
)
from checkin_runner.confirm import (
    _extract_reward_from_text,
    confirm_signal_line,
    dom_confirmation,
    page_text,
    reward_context_summary,
)

def confirmed_done_result(
    detail: str,
    *,
    adapter: str,
    action: ActionEvidence | None = None,
) -> CheckinResult:
    """Build a fully attributable result for a live done-state observation."""
    post_click = action is not None and action.kind != "none"
    return ok_result(
        "OK" if post_click else "ALREADY",
        adapter=adapter,
        detail=detail,
        action=action or ActionEvidence(kind="none"),
        confirmation=dom_confirmation(detail, done_state=True),
        pre_state="PENDING" if post_click else "DONE",
        post_state="DONE",
        transition="PENDING_TO_DONE" if post_click else "NONE",
        attribution="runner" if post_click else "precheck",
    )


# Post-click reward enrichment: a fresh grant toast never opens with a date,
# so any date-bearing parse is a history/calendar record line — never claim it
# as today's reward (「10-26 签到成功 +¥2.6」 style rows).
_REWARD_DATE_PREFIX_RE = re.compile(r"\d{1,2}[-/]\d{1,2}|\d{1,2}月\d{1,2}日")


async def _postclick_enriched_done_result(
    page, sig: str, *, kind: str, action: ActionEvidence | None
) -> CheckinResult:
    """confirmed_done_result + reward context recovered from the wide page text.

    Post-click done-state confirms resolve to bare snippets (「签到成功」):
    the strong-text gate only reads a 900-char window that long sidebar-first
    pages push the ~2.8s reward toast out of, so the already-path's wider
    2000-char read matches first — and confirm_signal drops the toast's
    「获得 ¥N」 tail. Re-read the same wide window and prefer the reward-bearing
    line so _enrich_result_balance can parse the fresh grant into reward_text
    (grok-heavy/guxiaomo/hcnsec 2026-10 审计: 月漏采 16/16/12 天). Only applies
    to post-click results — pre-click ALREADY has no fresh grant to attribute,
    and record/calendar amounts must never be claimed as today's reward.
    Lines carrying a date prefix (「10-26 签到成功 +¥2.6」历史记录) are rejected:
    a fresh toast never opens with a date, so a date-bearing parse is a history
    record, not today's grant.
    """
    result = confirmed_done_result(sig, adapter=kind, action=action)
    if action is None or action.kind == "none":
        return result
    if _extract_reward_from_text(sig):
        return result
    try:
        text_wide = await page_text(page, 2000)
    except Exception:
        return result
    line = confirm_signal_line(text_wide, sig)
    if not _extract_reward_from_text(line):
        line = reward_context_summary(text_wide, sig)
    if (
        _extract_reward_from_text(line)
        and line != sig
        and not _REWARD_DATE_PREFIX_RE.search(line)
    ):
        result.confirmation = dom_confirmation(line, done_state=True)
    return result


async def _extract_newapi_balance(page) -> BalanceEvidence | None:
    """Fetch user quota from New-API / One-API in page context.
    
    Robust strategy:
    1. Read localStorage['user'] to directly parse cached quota (immune to 401).
    2. Fallback to fetch('/api/user/self') with headers Authorization / New-Api-User if available.
    3. Inspect page text for today's checkin reward increment.
    """
    try:
        quota_data = await page.evaluate(
            r"""async () => {
                let quota = null;
                let rewardText = '';

                // 1. 尝试从 localStorage 读取已缓存的用户信息
                try {
                    const uStr = localStorage.getItem('user');
                    if (uStr) {
                        const u = JSON.parse(uStr);
                        if (u && typeof u.quota === 'number') {
                            quota = u.quota;
                        }
                    }
                } catch (e) {}

                // 2. 若未从缓存拿到 quota，尝试发送带鉴权头的 fetch 请求
                if (quota === null) {
                    try {
                        const headers = {};
                        const token = localStorage.getItem('token');
                        if (token) headers['Authorization'] = 'Bearer ' + token;
                        const uid = localStorage.getItem('uid') || localStorage.getItem('user_id');
                        if (uid) headers['New-Api-User'] = uid;

                        const r = await fetch('/api/user/self', { credentials: 'include', headers });
                        if (r.ok) {
                            const j = await r.json();
                            if (j && j.data && typeof j.data.quota === 'number') {
                                quota = j.data.quota;
                            }
                        }
                    } catch (e) {}
                }

                // 3. 抓取页面可能渲染的今日签到增量文案 (如 "今天 +BTC 0.8435" 或 "今日签到 +$0.50")
                try {
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let node;
                    const reReward = /(?:今天|今日)\s*\+\s*[¥$￥€A-Za-z0-9.]+/i;
                    while ((node = walker.nextNode())) {
                        const t = (node.textContent || '').trim();
                        if (t && t.length <= 60 && reReward.test(t)) {
                            rewardText = t;
                            break;
                        }
                    }
                } catch (e) {}

                return { quota, rewardText };
            }"""
        )
        if isinstance(quota_data, dict) and quota_data.get("quota") is not None:
            quota = int(quota_data["quota"])
            dollars = round(quota / 500000.0, 4)
            raw_text = f"${dollars:.2f}"
            reward_text = _extract_reward_from_text(str(quota_data.get("rewardText") or ""))
            return BalanceEvidence(
                amount=dollars,
                raw_text=raw_text,
                currency="USD",
                quota_raw=quota,
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="api",
                reward_text=reward_text,
            )
    except Exception:
        pass
    return None


async def _extract_glados_balance(page) -> BalanceEvidence | None:
    """Fetch user points and VIP remaining days from GLaDOS status API."""
    try:
        status_data = await page.evaluate(
            """async () => {
                try {
                    const r = await fetch('/api/user/status', { credentials: 'include' });
                    if (!r.ok) return null;
                    const j = await r.json();
                    if (!j || !j.data) return null;
                    return {
                        points: j.data.points !== undefined ? Number(j.data.points) : null,
                        leftDays: j.data.leftDays !== undefined ? String(j.data.leftDays) : null,
                    };
                } catch (e) {
                    return null;
                }
            }"""
        )
        if isinstance(status_data, dict) and status_data.get("points") is not None:
            pts = float(status_data["points"])
            left_days = status_data.get("leftDays")
            raw_text = f"{int(pts)} 积分" if pts.is_integer() else f"{pts} 积分"
            if left_days:
                raw_text += f" (剩 {left_days} 天)"
            return BalanceEvidence(
                amount=pts,
                raw_text=raw_text,
                currency="POINTS",
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="api",
                reward_text="+1 积分",
            )
    except Exception:
        pass
    return None


async def _extract_dom_balance(page) -> BalanceEvidence | None:
    """Fallback extractor inspecting rendered DOM text for balance, credit tokens, and reward."""
    try:
        extracted = await page.evaluate(
            r"""() => {
                try {
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    let node;
                    const reMoney = /(?:当前余额|当前餘額|可用额度|可用額度|账户余额|帳戶餘額|我的余额|我的餘額|钱包余额|錢包餘額|可用代币|可用代幣|总代币|總代幣|可用金额|可用金額|餘額)\s*[:：]?\s*([¥$€￥]?\s*[\d,]+(?:\.\d+)?(?:\s*[MkBKb]|\s*Tokens?|\s*点|\s*分)?)/i;
                    const rePoints = /(?:剩余积分|剩餘積分|我的积分|我的積分|当前积分|當前積分|可用积分|可用積分)\s*[:：]?\s*([\d,]+(?:\.\d+)?)/i;
                    const reLabelMoney = /(?:当前余额|当前餘額|可用额度|可用額度|账户余额|帳戶餘額|我的余额|我的餘額|钱包余额|錢包餘額|可用代币|可用代幣|总代币|總代幣|可用金额|可用金額|餘額)/i;
                    const reLabelPoints = /(?:剩余积分|剩餘積分|我的积分|我的積分|当前积分|當前積分|可用积分|可用積分)/i;
                    const reValMoney = /([¥$€￥]\s*[\d,]+(?:\.\d+)?(?:\s*[MkBKb]|\s*Tokens?|\s*点|\s*分)?|[\d,]+(?:\.\d+)?\s*(?:元|刀|tokens?|[MkBKb]))/i;
                    const reValPoints = /([\d,]+(?:\.\d+)?)\s*(?:积分|points?)/i;
                    const reReward = /(?:今天|今日)\s*\+\s*[¥$￥€A-Za-z0-9.]+|获得[\d.]+\s*(?:元|刀|积分|点|个鸡腿|罐头)/i;

                    let balanceResult = null;
                    let rewardText = '';

                    while ((node = walker.nextNode())) {
                        const text = (node.textContent || '').trim();
                        if (!text || text.length > 80) continue;

                        if (!rewardText && reReward.test(text)) {
                            rewardText = text;
                        }
                        
                        // 1. 单节点内包含完整 "当前余额: $10.00"
                        if (!balanceResult) {
                            const mMoney = text.match(reMoney);
                            if (mMoney) {
                                balanceResult = { type: 'money', raw: mMoney[0], val: mMoney[1] };
                                continue;
                            }
                            const mPoints = text.match(rePoints);
                            if (mPoints) {
                                balanceResult = { type: 'points', raw: mPoints[0], val: mPoints[1] };
                                continue;
                            }

                            // 2. 现代组件库父级容器穿透: <span>当前余额</span> <span>¥128.50</span>
                            //    以及「label div + value div」兄弟卡片结构(pap.pmcat.top
                            //    钱包页 <div>当前余额</div><div>$0.106</div> 同级),
                            //    parentElement 取不到值时上溯一层 grandparent(≤120 字符);
                            //    grandparent 层仅接受 label 锚定匹配, 裸金额兜底(reValMoney/
                            //    reValPoints)只留在 parent 层, 防止大容器把兄弟指标的值错误关联。
                            if (reLabelMoney.test(text) && node.parentElement) {
                                let hop = node.parentElement;
                                for (let i = 0; i < 2 && hop && !balanceResult; i++) {
                                    const pText = (hop.innerText || hop.textContent || '').trim();
                                    hop = hop.parentElement;
                                    if (!pText || pText.length > 120) continue;
                                    const mP = i === 0
                                        ? (pText.match(reMoney) || pText.match(reValMoney))
                                        : pText.match(reMoney);
                                    if (mP) {
                                        balanceResult = { type: 'money', raw: mP[0], val: mP[1] };
                                    }
                                }
                                if (balanceResult) continue;
                            }
                            if (reLabelPoints.test(text) && node.parentElement) {
                                let hop = node.parentElement;
                                for (let i = 0; i < 2 && hop && !balanceResult; i++) {
                                    const pText = (hop.innerText || hop.textContent || '').trim();
                                    hop = hop.parentElement;
                                    if (!pText || pText.length > 120) continue;
                                    const mP = i === 0
                                        ? (pText.match(rePoints) || pText.match(reValPoints))
                                        : pText.match(rePoints);
                                    if (mP) {
                                        balanceResult = { type: 'points', raw: mP[0], val: mP[1] };
                                    }
                                }
                                if (balanceResult) continue;
                            }
                        }
                    }
                    if (balanceResult) {
                        balanceResult.rewardText = rewardText;
                        return balanceResult;
                    }
                    if (rewardText) {
                        return { type: 'reward_only', rewardText };
                    }
                } catch (e) {}
                return null;
            }"""
        )
        if isinstance(extracted, dict):
            raw = str(extracted.get("raw") or "").strip()
            val_str = str(extracted.get("val") or "").replace(",", "").strip()
            raw_combined = (raw + " " + val_str).lower()
            reward_text = _extract_reward_from_text(str(extracted.get("rewardText") or ""))
            m_cur = re.search(r"([¥$€￥])", val_str)
            cur = "USD"
            if m_cur:
                sym = m_cur.group(1)
                cur = "CNY" if sym in ("¥", "￥") else ("EUR" if sym == "€" else "USD")
            elif "元" in raw_combined or "cny" in raw_combined or "rmb" in raw_combined:
                cur = "CNY"
            elif "€" in raw_combined or "eur" in raw_combined:
                cur = "EUR"
            elif "刀" in raw_combined or "$" in raw_combined or "usd" in raw_combined or "token" in raw_combined:
                cur = "USD"

            # 提取干净的浮点数部分
            m_num = re.search(r"(\d+(?:\.\d+)?)", val_str)
            amt = None
            if m_num:
                try:
                    amt = float(m_num.group(1))
                except ValueError:
                    amt = None
            if (
                extracted.get("type") == "points"
                or "积分" in raw_combined
                or "point" in raw_combined
                or "分" in val_str
                or re.search(r"[\d,]+(?:\.\d+)?\s*分", raw_combined)
            ):
                cur = "POINTS"
            return BalanceEvidence(
                amount=amt,
                raw_text=raw or val_str,
                currency=cur,
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="dom",
                reward_text=reward_text,
            )
    except Exception:
        pass
    return None


NEWAPI_COMPATIBLE_KINDS = {
    "newapi_profile", "bohe", "relayfor", "relayfor_go", "pool", "mzlone", "abnt", "darkforger",
}


async def _extract_emrank_balance(page) -> BalanceEvidence | None:
    """Extract account balance and check-in reward from EMRank.

    1. Reads /api/account in page context for authoritative quota.
       EMRank uses 1 M = 1,000,000 Token.
    2. Inspects page DOM and /api/account/check-ins for incremental reward text.
    """
    try:
        data = await page.evaluate(
            r"""async () => {
                let amount = null;
                let raw_text = "";
                let rewardText = "";
                try {
                    const res = await fetch("/api/account");
                    if (res.ok) {
                        const accData = await res.json();
                        const quota = accData?.quota;
                        if (quota != null) {
                            const val = Number(quota) / 1000000;
                            amount = val;
                            raw_text = `${val.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")} M`;
                        }
                    }
                } catch (e) {}

                try {
                    const alertEl = document.querySelector(".MuiAlert-message");
                    if (alertEl && alertEl.innerText) {
                        rewardText = alertEl.innerText.trim();
                    }
                    if (!rewardText) {
                        const ckRes = await fetch("/api/account/check-ins");
                        if (ckRes.ok) {
                            const ckData = await ckRes.json();
                            const recs = ckData?.records || [];
                            const today = ckData?.today;
                            const todayRec = recs.find(r => r.day === today);
                            if (todayRec && todayRec.reward) {
                                const rNum = Number(todayRec.reward) / 1000000;
                                rewardText = `到账 ${rNum.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")} M Token`;
                            }
                        }
                    }
                } catch (e) {}

                return { amount, raw_text, rewardText };
            }"""
        )
        if isinstance(data, dict) and data.get("amount") is not None:
            amt = float(data["amount"])
            raw = str(data.get("raw_text") or f"{amt} M")
            reward = _extract_reward_from_text(str(data.get("rewardText") or ""))
            return BalanceEvidence(
                amount=amt,
                raw_text=raw,
                currency="USD",
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="api",
                reward_text=reward,
            )
    except Exception as e:
        print(f"  emrank balance extraction note: {e}", flush=True)
    return None


async def _extract_404api_balance(page) -> BalanceEvidence | None:
    """Extract account balance and check-in reward from 404API (wb.404-found.uk).

    1. Reads /hb/api/v1/me in page context for authoritative balance and checkin info.
       Points are in integer '分' (currency: POINTS).
    2. If checkin is done, extracts today's points reward text.
    """
    try:
        data = await page.evaluate(
            r"""async () => {
                let amount = null;
                let raw_text = "";
                let rewardText = "";
                try {
                    const res = await fetch("/hb/api/v1/me");
                    if (res.ok) {
                        const meData = await res.json();
                        const bal = meData?.account?.balance;
                        if (bal != null) {
                            amount = Number(bal);
                            raw_text = `${bal} 分`;
                        }
                        const ck = meData?.checkin;
                        if (ck && ck.done && ck.today_points) {
                            rewardText = `到账 ${ck.today_points} 分`;
                        }
                    }
                } catch (e) {}

                if (!rewardText) {
                    try {
                        const card = Array.from(document.querySelectorAll(".card")).find(c => c.textContent && c.textContent.includes("每日签到"));
                        if (card) {
                            const m = card.innerText.match(/本次\s*\+(\d+)\s*分/);
                            if (m) {
                                rewardText = `到账 ${m[1]} 分`;
                            }
                        }
                    } catch (e) {}
                }

                return { amount, raw_text, rewardText };
            }"""
        )
        if isinstance(data, dict) and data.get("amount") is not None:
            amt = float(data["amount"])
            raw = str(data.get("raw_text") or f"{int(amt)} 分")
            reward = _extract_reward_from_text(str(data.get("rewardText") or ""))
            return BalanceEvidence(
                amount=amt,
                raw_text=raw,
                currency="POINTS",
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="api",
                reward_text=reward,
            )
    except Exception as e:
        print(f"  404api balance extraction note: {e}", flush=True)
    return None


async def _extract_leileihog_balance(page) -> BalanceEvidence | None:
    """Extract account balance and lottery draw reward from 一梦五千年 (fapi.leileihog.top).

    1. Exchanges cookie session via POST /api/user/auth/refresh for access token and initial quota.
    2. Fallbacks to /api/user/self if user.quota is missing in refresh response.
       Quota is converted from New-API standard 500,000 / $1.00 ratio.
    3. Queries /api/lottery/status with Authorization header to extract today's prize (my_draw.quotaAmount -> +$X).
    """
    try:
        data = await page.evaluate(
            r"""async () => {
                let quota = null;
                let rewardText = "";
                try {
                    const refreshRes = await fetch("/api/user/auth/refresh", { method: "POST" });
                    if (refreshRes.ok) {
                        const refreshData = await refreshRes.json();
                        const token = refreshData?.data?.access_token || refreshData?.data?.token;
                        if (refreshData?.data?.user?.quota != null) {
                            quota = refreshData.data.user.quota;
                        } else if (refreshData?.data?.quota != null) {
                            quota = refreshData.data.quota;
                        }
                        if (token) {
                            if (quota == null) {
                                const selfRes = await fetch("/api/user/self", {
                                    headers: { "Authorization": "Bearer " + token }
                                });
                                if (selfRes.ok) {
                                    const selfData = await selfRes.json();
                                    if (selfData?.data?.quota != null) {
                                        quota = selfData.data.quota;
                                    }
                                }
                            }
                            const lotRes = await fetch("/api/lottery/status", {
                                headers: { "Authorization": "Bearer " + token }
                            });
                            if (lotRes.ok) {
                                const lotData = await lotRes.json();
                                const myDraw = lotData?.data?.my_draw;
                                if (myDraw && myDraw.quotaAmount != null && myDraw.quotaAmount > 0) {
                                    const dollars = myDraw.quotaAmount / 500000.0;
                                    rewardText = "+$" + (dollars % 1 === 0 ? dollars.toFixed(0) : dollars.toFixed(2));
                                } else if (myDraw && myDraw.prizeLabel) {
                                    rewardText = myDraw.prizeLabel.startsWith("+") ? myDraw.prizeLabel : "+" + myDraw.prizeLabel;
                                }
                            }
                        }
                    }
                } catch (e) {}
                return { quota, rewardText };
            }"""
        )
        if isinstance(data, dict) and data.get("quota") is not None:
            quota = int(data["quota"])
            dollars = round(quota / 500000.0, 4)
            raw = f"${dollars:.2f}"
            reward = _extract_reward_from_text(str(data.get("rewardText") or ""))
            if not reward and data.get("rewardText"):
                reward = str(data["rewardText"])
            return BalanceEvidence(
                amount=dollars,
                raw_text=raw,
                currency="USD",
                quota_raw=quota,
                captured_at=datetime.now().isoformat(timespec="seconds"),
                source="api",
                reward_text=reward,
            )
    except Exception as e:
        print(f"  leileihog balance extraction note: {e}", flush=True)
    return None


async def _extract_relayfor_balance(page) -> BalanceEvidence | None:
    """提取 RelayFor 站点余额 (USD) 及当日签到奖励."""
    try:
        data = await page.evaluate(r"""() => {
            let raw = document.querySelector('[data-balance-total], [data-user-quota], [data-balance-timed]')?.textContent?.trim() || '';
            if (!raw) {
                const btn = document.querySelector('button.balance-trigger');
                if (btn) {
                    const aria = btn.getAttribute('aria-label') || '';
                    const m = aria.match(/\$([0-9,.]+)/);
                    if (m) raw = '$' + m[1];
                }
            }
            let reward = '';
            const bjToday = new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 10);
            const doneDays = Array.from(document.querySelectorAll('.checkin-day')).filter(
                d => d.querySelector('.tag.success')
            );
            const todayCell = doneDays.find(d => ((d.querySelector('b')?.textContent || '').trim() === bjToday));
            const dayContainer = todayCell || (doneDays.length ? doneDays[doneDays.length - 1] : null);
            if (dayContainer) {
                const text = dayContainer.textContent || '';
                // 优先取显式增量「+$N」;否则退化为该容器首个 $N
                const inc = text.match(/[+＋]\s*\$([0-9,.]+)/);
                if (inc) {
                    reward = '+$' + inc[1];
                } else {
                    const m = text.match(/\$([0-9,.]+)/);
                    if (m) {
                        reward = '+$' + m[1];
                    }
                }
            }
            return { raw, reward };
        }""")
        if not data or not data.get("raw"):
            return None
        raw_text = data["raw"]
        clean_num = raw_text.replace("$", "").replace(",", "").strip()
        amt = float(clean_num)
        reward_text = data.get("reward") or None
        # 收益大于余额必然解析误取(如把容器内其它大额 $ 当成当日奖励),丢弃;否则会污染 account_balances
        if reward_text:
            try:
                reward_num = float(reward_text.replace("$", "").replace("+", "").replace(",", "").strip())
                if reward_num > amt:
                    reward_text = None
            except Exception:
                reward_text = None
        return BalanceEvidence(
            amount=amt,
            raw_text=raw_text,
            currency="USD",
            captured_at=datetime.now().isoformat(timespec="seconds"),
            source="dom",
            reward_text=reward_text,
        )
    except Exception as e:
        print(f"  relayfor balance extraction note: {e}", flush=True)
        return None


async def _extract_fengwind_balance(page) -> BalanceEvidence | None:
    """Fengwind API 福利站 (api-welfalre.fengwind.com): 提取当日签到奖励。"""
    try:
        data = await page.evaluate(r"""async () => {
            let rewardText = '';
            // 1. 尝试从页内 /api/checkin/status 接口提取当日奖励
            try {
                const tok = localStorage.getItem('welfare_token');
                if (tok) {
                    const r = await fetch('/api/checkin/status', {
                        headers: {'Accept':'application/json', 'Authorization':'Bearer ' + tok}
                    });
                    if (r.ok) {
                        const j = await r.json();
                        const today = j?.data?.today;
                        if (today && today.amount !== undefined && today.amount !== null) {
                            rewardText = '+$' + Number(today.amount).toFixed(2);
                        }
                    }
                }
            } catch (e) {}

            // 2. DOM 兜底: 「本次获得 \n $5.17」或「获得 $3.40」
            if (!rewardText) {
                const text = document.body ? document.body.innerText : '';
                const m = text.match(/本次(?:获得|奖励)\s*[:：]?\s*\$([0-9,.]+)/) || text.match(/获得\s*\$([0-9,.]+)/);
                if (m) {
                    rewardText = '+$' + m[1];
                }
            }
            return { rewardText };
        }""")
        if not data:
            return None
        reward_text = data.get("rewardText") or None
        if not reward_text:
            return None
        return BalanceEvidence(
            amount=None,
            raw_text="",
            currency="USD",
            captured_at=datetime.now().isoformat(timespec="seconds"),
            source="api",
            reward_text=reward_text,
        )
    except Exception as e:
        print(f"  fengwind balance extraction note: {e}", flush=True)
        return None


async def _extract_ajimage_balance(page) -> BalanceEvidence | None:
    """ajimage(image.a-j.app): 会话内 GET /api/user/check-in 拿当日奖励与积分余额。

    只在新领(PENDING→DONE)时调用: `reward_points` 是当日应发积分(实测 10),
    而页面 DOM 里同时常驻「连续签到奖励 第 7 天 +20」「奖励:20 积分」等
    非当日金额,通用文本启发式会误采成 +20(2026-11-12 首跑实证)。余额单位
    是积分而非货币,所以这里只写 reward_text,不写 amount/currency。
    """
    try:
        data = await page.evaluate(
            """async () => {
              try {
                const r = await fetch('/api/user/check-in', {credentials: 'include'});
                if (!r.ok) return null;
                return await r.json();
              } catch (e) { return null; }
            }"""
        )
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("checked_in"):
        return None
    reward = data.get("reward_points")
    if not isinstance(reward, (int, float)):
        return None
    shown = int(reward) if float(reward).is_integer() else reward
    return BalanceEvidence(
        reward_text=f"+{shown} 积分",
        source="api",
        captured_at=datetime.now().isoformat(timespec="seconds"),
    )


async def _extract_apikeycasa_balance(page) -> BalanceEvidence | None:
    """apikey.casa(redeem 版): 会话内 GET /api/v1/redeem/checkin 拿当日美元奖励。

    通用 DOM 启发式只能采到侧栏「当前余额 $20.00」(amount),当日奖励采成
    reward_text="+0"(2026-11-13 首跑实证);真实当日发放以接口
    `data.reward` 为准(美元计余额,页面文案「今日奖励：$N」,实测 10)。
    响应包一层 {code,message,data:{reward,checked_in,date}};鉴权走
    localStorage auth_token(Bearer JWT),裸 fetch 需手动带头。
    只在新领(PENDING→DONE)时调用,ALREADY 复跑不得重复归因。
    reward 单位是美元,写 amount+currency。
    """
    try:
        data = await page.evaluate(
            """async () => {
              try {
                const token = localStorage.getItem('auth_token');
                const r = await fetch('/api/v1/redeem/checkin', {
                  credentials: 'include',
                  headers: token ? {'Authorization': 'Bearer ' + token} : {},
                });
                if (!r.ok) return null;
                return await r.json();
              } catch (e) { return null; }
            }"""
        )
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    if not payload.get("checked_in"):
        return None
    reward = payload.get("reward")
    if not isinstance(reward, (int, float)) or reward <= 0:
        return None
    shown = f"{reward:.2f}".rstrip("0").rstrip(".") if isinstance(reward, float) else str(reward)
    return BalanceEvidence(
        reward_text=f"+${shown}",
        amount=reward,
        currency="USD",
        source="api",
        captured_at=datetime.now().isoformat(timespec="seconds"),
    )


async def _do_extract_balance(
    page, adapter: SiteAdapter, result: CheckinResult | None = None
) -> BalanceEvidence | None:
    kind = getattr(adapter, "kind", "browser")
    if kind == "glados":
        b = await _extract_glados_balance(page)
        if b:
            return b

    if getattr(adapter, "name", "") == "ajimage":
        # Fresh grant only; ALREADY reruns must not attribute reward_points.
        if result is not None and result.pre_state == "PENDING":
            b = await _extract_ajimage_balance(page)
            if b:
                return b

    if getattr(adapter, "name", "") == "apikey.casa" or "apikey.casa" in getattr(adapter, "url", ""):
        # Fresh grant only; ALREADY reruns must not re-attribute the daily reward.
        if result is not None and result.pre_state == "PENDING":
            b = await _extract_apikeycasa_balance(page)
            if b:
                return b

    if getattr(adapter, "name", "") == "emrank" or "emrank.tech" in getattr(adapter, "url", ""):
        b = await _extract_emrank_balance(page)
        if b:
            return b

    if getattr(adapter, "name", "") == "404api" or "404-found.uk" in getattr(adapter, "url", ""):
        b = await _extract_404api_balance(page)
        if b:
            return b

    if getattr(adapter, "name", "") == "leileihog" or "leileihog.top" in getattr(adapter, "url", ""):
        b = await _extract_leileihog_balance(page)
        if b:
            return b

    if is_relayfor_name(getattr(adapter, "name", "")) or is_relayfor_site(getattr(adapter, "url", "")):
        b = await _extract_relayfor_balance(page)
        if b:
            return b

    if is_fengwind_site(getattr(adapter, "url", "")) or getattr(adapter, "name", "") == "fengwind":
        b = await _extract_fengwind_balance(page)
        if b:
            return b

    # 严格门禁：仅对已确认兼容 New-API / One-API 架构的站点尝试 /api/user/self 接口
    if kind in NEWAPI_COMPATIBLE_KINDS or "newapi" in kind or "/profile" in getattr(adapter, "url", ""):
        b = await _extract_newapi_balance(page)
        if b:
            return b

    # DOM 文本启发式兜底
    return await _extract_dom_balance(page)


async def extract_balance_safely(
    page, adapter: SiteAdapter, result: CheckinResult | None = None
) -> BalanceEvidence | None:
    """Safely extract account balance with strict 3.0s timeout and soft fallback."""
    if page is None:
        return None
    try:
        return await asyncio.wait_for(
            _do_extract_balance(page, adapter, result), timeout=3.0
        )
    except Exception:
        return None


async def _enrich_result_balance(page, adapter: SiteAdapter, result: CheckinResult) -> CheckinResult:
    """Safely enrich a successful checkin result with balance and incremental reward evidence."""
    if not result.ok:
        return result
    try:
        # 2026-12-05: 流程内自挂的 balance(如 yunzhi 云机有效期)不允许被
        # 无 extractor 站点的 None 结果抹掉——仅在实际提取到证据时覆盖。
        _extracted = await extract_balance_safely(page, adapter, result)
        if _extracted is not None:
            result.balance = _extracted
    except Exception:
        pass
    reward_candidate = _extract_reward_from_text(result.detail or "")
    if not reward_candidate and getattr(result, "confirmation", None):
        reward_candidate = _extract_reward_from_text(getattr(result.confirmation, "summary", "") or "")
    if reward_candidate:
        if result.balance is None:
            result.balance = BalanceEvidence(
                reward_text=reward_candidate,
                source="detail",
                captured_at=datetime.now().isoformat(timespec="seconds"),
            )
        elif not result.balance.reward_text:
            result.balance.reward_text = reward_candidate
    return result



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
