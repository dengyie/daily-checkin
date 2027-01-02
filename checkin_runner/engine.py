"""Auto-extracted Phase 1 module: checkin_runner.engine."""
from __future__ import annotations

import sys
import asyncio
import os
import re
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import argparse
import cdp_launch
from checkin_runner import _runtime as _rt
from checkin_runner import config as _cfg
from checkin_core.models import ActionEvidence
from checkin_core.models import ConfirmationEvidence
from checkin_core.models import evidence_is_confirming
from checkin_core.providers import LegacyBrowserProvider
from checkin_core.providers import ProviderContext
from checkin_core.providers import WisartProvider
from checkin_core.notify import notify_daily_summary
from checkin_core.outbox import (
    EventOutbox,
    enqueue_best_effort,
    outbox_enabled,
)
from checkin_core.registry import ProviderRegistry
from checkin_core.store import build_run_item_payload, store_from_env
from checkin_core.sync_protocol import (
    current_node_name,
    push_outbox_events,
    resolve_sync_callback_url,
    sync_mode,
)
if sys.platform != 'win32':
    import fcntl
else:
    fcntl = None

from checkin_runner.config import (
    BATCH_CLEANUP_RESERVE_S,
    BATCH_TIMEOUT_S,
    CAPTCHA_WAIT_S,
    CDP_HTTP,
    CF_WAIT_S,
    CHECKIN_LOG_DIR,
    CTA_WAIT_S,
    CheckinResult,
    GOTO_TIMEOUT_MS,
    OVERLAY_ZAPPER_JS,
    PROVIDER_ENGINE,
    RUN_LOCK_PATH,
    SIGN_WAIT_S,
    SITE_TIMEOUT_S,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    pending_result,
    result_from_page_block as _result_from_page_block,
)
from checkin_runner.predicates import (
    is_91token_name,
    is_91token_site,
    is_abnt_site,
    is_agentrouter_site,
    is_arkengine_site,
    is_bohe_site,
    is_chatflows_name,
    is_chatflows_site,
    is_cross_site,
    is_darkforger_site,
    is_fengwind_site,
    is_glados_name,
    is_glados_site,
    is_gorouter_site,
    is_howtofix_name,
    is_howtofix_site,
    is_ilovecat_name,
    is_ilovecat_site,
    is_jianzhile_name,
    is_jianzhile_site,
    is_justwoker_site,
    is_leileihog_site,
    is_liuguang_name,
    is_liuguang_site,
    is_llmroutes_site,
    is_mengmaai_site,
    is_mulink_site,
    is_mzlone_site,
    is_nexa_email_name,
    is_nexa_name,
    is_nexa_site,
    is_novalyte_site,
    is_pipiwangcom_site,
    is_pmcat_site,
    is_pool_site,
    is_relayfor_go_name,
    is_relayfor_site,
    is_sub2api_name,
    is_sub2api_site,
    is_switched_site,
    is_tabitoken_site,
    is_ultrarouter_name,
    is_ultrarouter_site,
    is_xiebanle_site,
    is_xmiaom_name,
    is_xmiaom_site,
    is_yunzhi_name,
    is_yunzhi_site,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.cdp import (
    PlaywrightHolder,
    _probe_cdp_http,
    close_extra_pages,
    discover_cdp_endpoint,
    ensure_connected,
    ensure_shared_cdp_endpoint,
    find_temp_page,
    page_ids,
    safe_connect,
    safe_disconnect,
    set_cdp_http,
    silent_close_tab,
    silent_open_tab,
)
from checkin_runner.confirm import (
    _enabled_sign_cta_visible,
    already_done,
    arm_checkin_response_watcher,
    captcha_blocking,
    checkin_balance_cap_verdict,
    checkin_business_ineligible_verdict,
    checkin_response_verdict,
    classify_missing_checkin_feature,
    classify_navigation_error,
    classify_page_block,
    confirm_signal,
    confirm_signal_line,
    disarm_checkin_response_watcher,
    dom_confirmation,
    first_visible,
    is_auth_gated_empty,
    is_auth_page,
    is_auth_page_url,
    is_valid_checkin_confirm,
    looks_logged_out,
    page_text,
    page_url,
    reward_context_summary,
    wait_for_any_visible,
    wait_out_captcha,
    wait_text_ready,
)
from checkin_runner import cf_solver
from checkin_runner.catalog import (
    SITE_ADAPTERS,
    resolve_site,
)
from checkin_runner.balance import (
    _enrich_result_balance,
    _postclick_enriched_done_result,
    confirmed_done_result,
)
from checkin_runner.task_projection import (
    append_checkin_log,
    apply_task_failure,
    apply_task_success,
    classify_run_scope,
    default_task_file_path,
    ensure_daily_task_file,
    filter_unhealthy_rows,
    finalize_batch_status,
    is_manual_row,
    parse_all_daily_tasks,
    parse_open_tasks,
    record_site_health_best_effort,
    resolved_target_site_names,
    select_db_failed_rows,
    select_retry_auto_fail_rows,
    should_update_business_run,
    validate_task_projection_sink,
    write_last_run_status,
)
from checkin_runner.dom_helpers import (
    dismiss_obstructing_dialogs,
    handle_post_click_dialogs_if_needed,
    wait_cta_ready_if_disabled,
    wait_turnstile_token,
)
from checkin_runner.sso import (
    _attempt_account_login_then_reload,
    _ensure_account_logged_in,
    bypass_chrome_interstitial_if_needed,
    is_terminal_sso_failure,
    maybe_sso_if_needed,
    result_from_sso_failure,
    sso_fail_msg,
    wait_out_cloudflare,
)
from checkin_runner.adapters.oauth_newapi import (
    abnt_checkin,
    agentrouter_checkin,
    arkengine_checkin,
    birdman_quest_checkin,
    gorouter_checkin,
    justwoker_checkin,
    llmroutes_checkin,
    mzlone_checkin,
    tabitoken_checkin,
    ultrarouter_checkin,
)
from checkin_runner.adapters.relayfor_nexa import (
    nexa_email_checkin,
    nexa_linuxdo_checkin,
    relayfor_checkin,
    relayfor_go_checkin,
)
from checkin_runner.adapters.spin_and_web import (
    _pipiwangcom_console_ready,
    _pipiwangcom_login,
    bohe_click_spin,
    cross_checkin,
    darkforger_checkin,
    lucky_flip_if_needed,
    mengmaai_checkin,
    nailao_checkin,
    novalyte_checkin,
    pool_checkin,
    receler_checkin,
    sub2api_checkin,
    switched_checkin,
    tianji_checkin,
    xiebanle_checkin,
)
from checkin_runner.adapters.slider_captcha import (
    _91token_checkin,
    howtofix_checkin,
    jianzhile_checkin,
    liuguang_checkin,
    mulink_checkin,
    xmiaom_checkin,
)
from checkin_runner.adapters.direct_api import (
    _ensure_fengwind_logged_in,
    _fengwind_fetch_status,
    fengwind_status_guard,
    glados_checkin,
    ilovecat_checkin,
    maybe_select_fengwind_validity,
    pmcat_checkin,
    signin_api_result,
    try_signin_api,
    yunzhi_checkin,
)


async def _postclick_blocked(page, adapter: SiteAdapter) -> bool:
    """点击业务按钮后是否需要进入人机等待。

    ``captcha_blocking`` 之外再认一种：New API 系签到先发不带 token 的请求、被拒后才弹
    「安全验证」，控件这时才懒加载——不挡签到按钮，文案里也没有「人机验证」，既有判定
    认不出来，打码站就永远接不到。只认这次点击之后才渲染的控件 / 还在加载的 api.js，
    页面自带的常驻 widget 不算；且只在配了同出口 ``CF_SOLVER_PROXY`` 时启用——这类
    弹窗的站点校验 token 的出口 IP，不配代理买了一定被拒（``cf_solver.lazy_modal_enabled``）。
    """
    if await captcha_blocking(page):
        return True
    if not cf_solver.lazy_modal_enabled():
        return False
    try:
        if not await cf_solver.awaiting_token(page, after_click=True):
            return False
        # 「页面在等一枚 token」只说明有这个控件：签到其实已经成功的页面不能进来买 token
        # （成功后还留着控件的站点会被白买一枚、还把成功改判成 interactive）。
        if is_valid_checkin_confirm(await page_text(page, 900)):
            return False
        return not await already_done(
            page,
            adapter.already_selectors,
            trusted_already=adapter.trusted_already_selectors,
            sign_selectors=adapter.sign_selectors,
        )
    except Exception:
        return False


async def _run_site_with_timeout(coro, timeout: float, page) -> CheckinResult:
    """``asyncio.wait_for`` 的站点版：打码站花掉的时间（等控件渲染 + 求解）不占站点 wall clock。

    慢 Cloudflare 的日子，点击后弹窗里的控件十几秒才渲染、再交给打码站求解十几秒，
    固定的站点预算会把一次就要成功的签到掐断（求解还在跑，额度照扣）。顺延的只有
    ``cf_solver.charged_seconds`` 记下的那部分——等控件加载有上限、每页最多解 2 次、
    每次求解有超时——其余路径的预算与 ``wait_for`` 一字不差。
    """
    task = asyncio.ensure_future(coro)
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline + cf_solver.charged_seconds(page) - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError
            done, _pending = await asyncio.wait({task}, timeout=left)
            if done:
                return task.result()
    except BaseException:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        raise

async def _weak_preexisting_without_progress(
    page,
    sig: str,
    *,
    pre_click_sig: str,
    watcher,
    adapter: SiteAdapter,
) -> bool:
    """Reject weak 'today+weak' confirm when it already existed pre-click,
    no server check-in POST succeeded, and an enabled sign CTA remains visible."""
    if sig != "today+weak" or pre_click_sig != "today+weak":
        return False
    if checkin_response_verdict(watcher):
        return False
    return bool(
        await _enabled_sign_cta_visible(page, sign_selectors=adapter.sign_selectors)
    )


async def _click_cta_and_confirm(
    page, btn, used, adapter: SiteAdapter, action: ActionEvidence,
    attempt: int = 0,
) -> CheckinResult:
    """Click a located CTA, then poll for the business confirm with captcha
    recovery.  Extracted so the auth-gate SSO retry path and the main path
    share identical click+captcha+confirm semantics — never OK on click alone.
    The caller builds `action` before the call so that, if the click itself
    raises, the outer exception handler still has the action evidence.
    Returns the terminal CheckinResult (OK / ALREADY / interactive / no_confirm)."""
    kind = adapter.kind
    site_url = adapter.url
    if not await wait_turnstile_token(page):
        return fail_result(
            "interactive",
            detail="turnstile token not ready; business CTA not clicked",
            adapter=kind,
            stage="protection",
        )
    # 记下这一刻的 widget 序号基线：点击之后才渲染的 Turnstile 才是这次点击触发的验证
    try:
        await cf_solver.note_cta_click(page)
    except Exception as exc:
        print(f"  cf-solver: click note failed ({type(exc).__name__})", flush=True)
    # Announcement dialogs (cngov 系统公告) open over the page and swallow the
    # CTA click, so the check-in POST never fires. Close them before clicking.
    await dismiss_obstructing_dialogs(page, stage="pre_click")
    # Fengwind: 签到前先勾选额度有效期(2天)
    await maybe_select_fengwind_validity(page, site_url)
    # 2026-12-14 no_confirm 服务端核对:点击前挂响应监听,捕获页面 SPA 自己带鉴权
    # 发出的 /api/user/checkin 响应(会话 token 只在 SPA 内存,页外自补请求 401,
    # 见 confirm.CheckinResponseWatcher)。定罪 no_confirm 前用它改判真成功。
    if not adapter.use_native_click:
        prep = await wait_cta_ready_if_disabled(
            page, btn, adapter.already_selectors,
            trusted_already=adapter.trusted_already_selectors,
            sign_selectors=adapter.sign_selectors,
        )
        if prep.startswith("DONE:"):
            detail = prep[5:] or "done-before-click"
            print(f"  confirm(before click): {detail}", flush=True)
            return confirmed_done_result(detail, adapter=kind)
        if prep == "INTERACTIVE":
            return fail_result(
                "interactive",
                detail="captcha blocks disabled CTA before click",
                adapter=kind,
                stage="protection",
            )
    try:
        pre_click_text = await page_text(page, 2000)
    except Exception:
        pre_click_text = ""
    pre_click_sig = confirm_signal(pre_click_text)
    watcher = await arm_checkin_response_watcher(page)
    if adapter.use_native_click:
        # wxiai uses a Semi/React delegated handler. Under CDP,
        # Playwright's forced locator click can move focus without
        # reaching the component's onClick; native DOM click does.
        print("  native DOM click: wxiai", flush=True)
        await btn.evaluate("(el) => el.click()")
    else:
        # Prefer the standard actionability-aware click: it waits for the
        # element to be stable and the hit target to be clear, so a freshly
        # mounted / mid-animation button is clicked only once it truly accepts
        # input (wisart's el-button can 'accept' a force click while still
        # transitioning, and the check-in POST then never fires — silent
        # no_confirm). Fall back to the old force click only if a normal click
        # is impossible (offscreen / covered), never as the first choice.
        try:
            await btn.click(timeout=3000)
        except Exception as click_err:
            print(f"  normal click unavailable, force: {click_err}", flush=True)
            await btn.click(timeout=3000, force=True)
    await asyncio.sleep(2.0)

    # 薄荷 adapter: 点「今日」后必须再点「开始转动」
    if kind == "bohe" or is_bohe_site(site_url):
        bohe_result = await bohe_click_spin(page)
        bohe_result.action = action
        if bohe_result.ok and bohe_result.confirmation is None:
            bohe_result.confirmation = dom_confirmation(
                bohe_result.detail or bohe_result.status,
                done_state=bohe_result.status == "ALREADY",
            )
        if bohe_result.status == "OK" and bohe_result.confirmation is not None:
            bohe_result.pre_state = "PENDING"
            bohe_result.post_state = "DONE"
            bohe_result.transition = "PENDING_TO_DONE"
            bohe_result.attribution = "runner"
        return bohe_result

    # 弹窗二次确认(如 xmiaom 规则免责确认框)
    await handle_post_click_dialogs_if_needed(page)

    # STRICT: poll for business confirm — never OK on click alone / button gone.
    # Some sites (abrdns) load a hCaptcha slider-challenge after the sign click;
    # auto-clicking it just yields 请再试一次, so hand human-solvable blocking
    # over to wait_out_captcha instead of misreporting FAIL:no_confirm.
    captcha_recovery_attempted = False
    recovery_polls = 0
    for _ in range(10):
        if not captcha_recovery_attempted and await _postclick_blocked(page, adapter):
            captcha_recovery_attempted = True
            print("  captcha appeared after click → wait for human/auto clear", flush=True)
            cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 40.0), after_click=True)
            if cap == "INTERACTIVE":
                disarm_checkin_response_watcher(page, watcher)
                return fail_result(
                    "interactive",
                    detail=f"captcha blocks check-in after click{cf_solver.detail_suffix(page)}",
                    adapter=kind, action=action,
                )
        text2 = await page_text(page, 900)
        if is_valid_checkin_confirm(text2):
            sig = confirm_signal(text2)
            if not sig or await _weak_preexisting_without_progress(
                page, sig, pre_click_sig=pre_click_sig, watcher=watcher, adapter=adapter
            ):
                await asyncio.sleep(0.8)
                continue
            print(f"  confirm: {sig}", flush=True)
            # lucky0625:签到成功后必须再翻第一片四叶草才算完成。
            flip = await lucky_flip_if_needed(page, site_url)
            if flip is not None:
                await cf_solver.settle_if_pending(page, ok=True)
                disarm_checkin_response_watcher(page, watcher)
                return flip
            summary_line = confirm_signal_line(text2, sig)
            await cf_solver.settle_if_pending(page, ok=True)
            disarm_checkin_response_watcher(page, watcher)
            return ok_result(
                "OK", adapter=kind, detail=f"{sig}{cf_solver.detail_suffix(page)}", action=action,
                confirmation=dom_confirmation(reward_context_summary(text2, summary_line)),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )
        already_sig = await already_done(
            page,
            adapter.already_selectors,
            trusted_already=adapter.trusted_already_selectors,
            sign_selectors=adapter.sign_selectors,
        )
        if already_sig and not await _weak_preexisting_without_progress(
            page, already_sig, pre_click_sig=pre_click_sig, watcher=watcher, adapter=adapter
        ):
            print(f"  confirm(already): {already_sig}", flush=True)
            await cf_solver.settle_if_pending(page, ok=True)
            disarm_checkin_response_watcher(page, watcher)
            return await _postclick_enriched_done_result(
                page, already_sig, kind=kind, action=action
            )
        if captcha_recovery_attempted:
            recovery_polls += 1
            has_post = any(r.get("method") == "POST" for r in getattr(watcher, "records", ()))
            if not has_post and recovery_polls >= 4 and attempt < 1:
                # Inline Turnstile sites (loxo/ajimage) only populate the token or
                # enable the CTA after captcha clears — re-click on the live page
                # rather than reloading and discarding the freshly solved token.
                break
        await asyncio.sleep(0.8)

    text3 = await page_text(page, 900)
    if captcha_recovery_attempted and await captcha_blocking(page):
        disarm_checkin_response_watcher(page, watcher)
        return fail_result(
            "interactive",
            detail=f"captcha still blocks check-in after recovery{cf_solver.detail_suffix(page)}",
            adapter=kind, action=action,
        )
    post_block = classify_page_block(text3, await page_url(page))
    if post_block:
        reason, detail = post_block
        disarm_checkin_response_watcher(page, watcher)
        return _result_from_page_block(reason, detail, adapter=kind, action=action)

    async def _reload_and_rescan_confirm() -> CheckinResult | None:
        try:
            await page.goto(site_url, wait_until="commit", timeout=min(GOTO_TIMEOUT_MS, 15000))
            await wait_text_ready(page, 40, 12)
            for _ in range(4):
                text_r = await page_text(page, 2000)
                if is_valid_checkin_confirm(text_r):
                    sig = confirm_signal(text_r)
                    if sig and not await _weak_preexisting_without_progress(
                        page, sig, pre_click_sig=pre_click_sig, watcher=watcher, adapter=adapter
                    ):
                        print(f"  confirm(after reload): {sig}", flush=True)
                        summary_line = confirm_signal_line(text_r, sig)
                        await cf_solver.settle_if_pending(page, ok=True)
                        return ok_result(
                            "OK", adapter=kind, detail=f"{sig}{cf_solver.detail_suffix(page)}", action=action,
                            confirmation=dom_confirmation(reward_context_summary(text_r, summary_line)),
                            pre_state="PENDING", post_state="DONE",
                            transition="PENDING_TO_DONE", attribution="runner",
                        )
                already_r = await already_done(
                    page,
                    adapter.already_selectors,
                    trusted_already=adapter.trusted_already_selectors,
                    sign_selectors=adapter.sign_selectors,
                )
                if already_r and not await _weak_preexisting_without_progress(
                    page, already_r, pre_click_sig=pre_click_sig, watcher=watcher, adapter=adapter
                ):
                    print(f"  confirm(already after reload): {already_r}", flush=True)
                    return await _postclick_enriched_done_result(
                        page, already_r, kind=kind, action=action
                    )
                await asyncio.sleep(1.5)
        except Exception as reload_err:
            print(f"  ! reload confirm skipped: {reload_err}", flush=True)
        return None

    has_post_after_wait = any(r.get("method") == "POST" for r in getattr(watcher, "records", ()))
    reloaded_confirm = False
    if not (captcha_recovery_attempted and attempt < 1 and not has_post_after_wait):
        reloaded_confirm = True
        reload_res = await _reload_and_rescan_confirm()
        if reload_res is not None:
            disarm_checkin_response_watcher(page, watcher)
            return reload_res

    # The page/reload still shows a live sign CTA: the first click may have been
    # swallowed by a transient overlay, a pre-Turnstile button click, or slow
    # backend. Try once more against the same strict done-state gate.
    if attempt < 1:
        btn2, used2 = await wait_for_any_visible(
            page, adapter.sign_selectors, 8.0,
            allow_generic_sign_cta=True,
            trusted_sign=adapter.trusted_sign_selectors,
        )
        if isinstance(used2, str) and used2.startswith("DONE:"):
            detail = used2[5:] or "done-cta"
            print(f"  confirm(retry scan): {detail}", flush=True)
            disarm_checkin_response_watcher(page, watcher)
            return confirmed_done_result(detail, adapter=kind, action=action)
        if btn2 is not None:
            print(f"  retry CTA click: {used2}", flush=True)
            action2 = ActionEvidence(
                kind="native_click" if adapter.use_native_click else "dom_click",
                target=str(used2 or "dom-cta-retry")[:160],
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            disarm_checkin_response_watcher(page, watcher)
            return await _click_cta_and_confirm(
                page, btn2, used2, adapter, action2, attempt=attempt + 1,
            )
        if not reloaded_confirm:
            reload_res = await _reload_and_rescan_confirm()
            if reload_res is not None:
                disarm_checkin_response_watcher(page, watcher)
                return reload_res

    # 2026-12-14 no_confirm 定罪前最后核对:UI 确认可能被 toast 短暂/覆盖层/滚动
    # 位置吞掉,但站点自己的签到响应已回来(HTTP 2xx + success/checked_in_today)。
    # 只认服务端响应体成功 —— 点击本身依旧不单独定罪。改判 OK 时不信 quota 文案,
    # 走标准 ok_result;余额由 _enrich_result_balance 照常补。
    verdict = checkin_response_verdict(watcher)
    cap_verdict = checkin_balance_cap_verdict(watcher)
    inelig_verdict = checkin_business_ineligible_verdict(watcher)
    disarm_checkin_response_watcher(page, watcher)
    if verdict:
        sig = f"network confirm: {verdict['method']} {verdict['status']} {verdict['message']}".strip()
        print(f"  confirm(network): {sig}", flush=True)
        await cf_solver.settle_if_pending(page, ok=True)
        return ok_result(
            "OK", adapter=kind,
            detail=f"{sig}{cf_solver.detail_suffix(page)}", action=action,
            confirmation=ConfirmationEvidence(
                kind="network_response", source="spa_api_response",
                summary=sig[:160],
                observed_at=datetime.now().isoformat(timespec="seconds"),
                checked_in_today=True,
            ),
            pre_state="PENDING", post_state="DONE",
            transition="PENDING_TO_DONE", attribution="runner",
        )
    if cap_verdict:
        sig = f"balance cap: {cap_verdict['message']}".strip()
        print(f"  pending(balance cap): {sig}", flush=True)
        return pending_result(
            "not_due",
            detail=f"{sig}{cf_solver.detail_suffix(page)}",
            adapter=kind,
            action=action,
        )
    if inelig_verdict:
        sig = f"business ineligible: {inelig_verdict['message']}".strip()
        print(f"  pending(business ineligible): {sig}", flush=True)
        return pending_result(
            "business_ineligible",
            detail=f"{sig}{cf_solver.detail_suffix(page)}",
            adapter=kind,
            action=action,
        )

    return fail_result(
        "no_confirm", detail=f"{text3[:100]}{cf_solver.detail_suffix(page)}", adapter=kind, action=action,
    )


_LOADING_PLACEHOLDERS = ("检测登录状态中", "正在加载签到状态")


async def _settle_loading_state(
    page, text: str, max_s: float = 8.0, limit: int = 900,
) -> str:
    """Wait briefly when static HTML renders an explicit loading banner before auth/state fetch finishes."""
    if not text or not any(tok in text for tok in _LOADING_PLACEHOLDERS):
        return text
    deadline = time.monotonic() + max(0.0, float(max_s))
    cur = text
    while time.monotonic() < deadline:
        await asyncio.sleep(0.5)
        try:
            cur = await page_text(page, limit)
        except Exception:
            break
        if cur and not any(tok in cur for tok in _LOADING_PLACEHOLDERS):
            break
    return cur


async def legacy_checkin_on_page(
    page,
    adapter: SiteAdapter,
    browser=None,
) -> CheckinResult:
    site_url = adapter.url
    sign_selectors = adapter.sign_selectors
    already_selectors = adapter.already_selectors
    kind = adapter.kind
    # 站点级 SSO 开关:leileihog 用户明确要求只用账密登录,禁用 LinuxDO SSO。
    sso_disabled = is_leileihog_site(site_url)
    action: ActionEvidence | None = None
    try:
        if kind == "cross" or is_cross_site(site_url):
            return await cross_checkin(page, adapter, browser=browser)
        if kind == "arkengine" or is_arkengine_site(site_url):
            return await arkengine_checkin(page, adapter, browser=browser)
        if kind == "mengmaai" or is_mengmaai_site(site_url):
            return await mengmaai_checkin(page, adapter, browser=browser)
        if kind == "agentrouter" or is_agentrouter_site(site_url):
            return await agentrouter_checkin(page, adapter, browser=browser)
        if kind == "birdman_quest":
            # birdman 2026-12-14 签到搬 /quest/ 鸟人游乐场(Turnstile 解锁 form#checkin)。
            return await birdman_quest_checkin(page, adapter, browser=browser)
        if kind == "tabitoken" or is_tabitoken_site(site_url):
            return await tabitoken_checkin(page, adapter, browser=browser)
        if kind == "justwoker" or is_justwoker_site(site_url):
            return await justwoker_checkin(page, adapter, browser=browser)
        if kind == "gorouter" or is_gorouter_site(site_url):
            return await gorouter_checkin(page, adapter, browser=browser)
        if kind == "mzlone" or is_mzlone_site(site_url):
            return await mzlone_checkin(page, adapter, browser=browser)
        if kind == "llmroutes" or is_llmroutes_site(site_url):
            return await llmroutes_checkin(page, adapter, browser=browser)
        if kind == "ultrarouter" or is_ultrarouter_site(site_url) or is_ultrarouter_name(site_url or adapter.name):
            return await ultrarouter_checkin(page, adapter, browser=browser)
        if kind == "nexa" or is_nexa_site(site_url) or is_nexa_name(site_url or adapter.name):
            # nexavlinks 自 2026-09-11 拆分为两个独立单账号任务:名字含 linuxdo →
            # LinuxDO OAuth 签到;含 email/mail/邮箱 → 邮箱+密码签到。各自先登出再
            # 签到,不再双账号聚合。旧名 'nexavlinks' 默认走 LinuxDO 单账号。
            if is_nexa_email_name(adapter.name):
                return await nexa_email_checkin(page, adapter, browser=browser)
            return await nexa_linuxdo_checkin(page, adapter, browser=browser)
        if kind == "mulink" or is_mulink_site(site_url):
            return await mulink_checkin(page, adapter, browser=browser)
        if kind == "abnt" or is_abnt_site(site_url):
            return await abnt_checkin(page, adapter, browser=browser)
        if kind == "relayfor_go" or is_relayfor_go_name(adapter.name):
            return await relayfor_go_checkin(page, adapter, browser=browser)
        if kind == "relayfor" or is_relayfor_site(site_url):
            return await relayfor_checkin(page, adapter, browser=browser)
        if kind == "darkforger" or is_darkforger_site(site_url):
            return await darkforger_checkin(page, adapter, browser=browser)
        if kind == "pool" or is_pool_site(site_url):
            return await pool_checkin(page, adapter, browser=browser)
        if kind == "xiebanle" or is_xiebanle_site(site_url):
            return await xiebanle_checkin(page, adapter, browser=browser)
        if kind == "receler":
            return await receler_checkin(page, adapter, browser=browser)
        if kind == "tianji":
            return await tianji_checkin(page, adapter, browser=browser)
        if is_novalyte_site(site_url):
            return await novalyte_checkin(page, adapter, browser=browser)
        if kind == "switched" or is_switched_site(site_url):
            return await switched_checkin(page, adapter, browser=browser)
        if kind == "sub2api" or is_sub2api_site(site_url) or is_sub2api_name(adapter.name):
            return await sub2api_checkin(page, adapter, browser=browser)
        # chatflowsai(ai.chatflowsai.com, Sub2API 产品系)—— 2026-11-24 接入:
        # /custom/daily-checkin 主页 iframe 内嵌同源 /checkin/ 签到页,与
        # sub2api 同构但 iframe 特征(/checkin/)与按钮 id(btn)不同,
        # 复用泛化后的 sub2api_checkin(iframe_url_hint/iframe_btn_id 参数化)。
        if kind == "sub2api" and (adapter.iframe_url_hint or adapter.iframe_btn_id):
            return await sub2api_checkin(page, adapter, browser=browser)
        if is_chatflows_site(site_url) or is_chatflows_name(adapter.name):
            return await sub2api_checkin(page, adapter, browser=browser)
        # nailao 2026-10-29 改回标准 New API 卡片形态,回退 newapi_profile 通用流程;
        # 仅显式 kind == "nailao"(yaml 指定)才走 2026-10-27 版纯 Bearer 后备流程,
        # 域名/名称 dispatch 已移除——否则标准通道永远进不去,refresh cookie 恢复后
        # 专用拦截器(只盯 /api/user/*)抓不到 Bearer → 恒 auth_required。
        if kind == "nailao":
            return await nailao_checkin(page, adapter, browser=browser)
        # howtofix 2026-11-14:网页签到被服务端禁用(CLI only),唯一通道是
        # CLI 网关 POST /v1/cli/checkin(浏览器上下文 fetch 过 CF 1010)。
        if kind == "howtofix" or is_howtofix_site(site_url) or is_howtofix_name(adapter.name):
            return await howtofix_checkin(page, adapter, browser=browser)
        if kind == "xmiaom" or is_xmiaom_site(site_url) or is_xmiaom_name(adapter.name):
            return await xmiaom_checkin(page, adapter, browser=browser)
        if kind == "jianzhile" or is_jianzhile_site(site_url) or is_jianzhile_name(adapter.name):
            return await jianzhile_checkin(page, adapter, browser=browser)
        if kind == "glados" or is_glados_site(site_url) or is_glados_name(adapter.name):
            return await glados_checkin(page, adapter, browser=browser)
        if kind == "yunzhi" or is_yunzhi_site(site_url) or is_yunzhi_name(adapter.name):
            return await yunzhi_checkin(page, adapter, browser=browser)
        if kind == "ilovecat" or is_ilovecat_site(site_url) or is_ilovecat_name(adapter.name):
            return await ilovecat_checkin(page, adapter, browser=browser)
        if kind == "pmcat" or is_pmcat_site(site_url) or adapter.name.lower() == "pmcat":
            return await pmcat_checkin(page, adapter, browser=browser)
        # liuguang 2026-11-25: 两层菜单导航 + 自研拼图滑块, 通用通道不可覆盖,
        # 走还原的三段式 API 流程(challenge → slide → checkin POST)。
        if kind == "liuguang" or is_liuguang_site(site_url) or is_liuguang_name(adapter.name):
            return await liuguang_checkin(page, adapter, browser=browser)
        # 91token 2026-11-27: /profile 立即签到弹自研拼图安全验证,通用
        # newapi_profile 通道停在 no_confirm(拖动滑块完成拼图)。专用通道页内
        # IoU 定位缺口 + CDP 真拖 thumb,释放自动 verify → 签到成功。
        if kind == "91token" or is_91token_site(site_url) or is_91token_name(adapter.name):
            return await _91token_checkin(page, adapter, browser=browser)
        # fengwind 专属窗口守卫(业务根因,2026-09-07):读服务端 /api/checkin/status 的
        # next_reset_at。今日新周期未开时页面残留昨日「已签到」,通用 already 会误判
        # ALREADY 并把 daily_tasks 标 done,使 cron 跳过真实可签时段。本轮守卫只作用于
        # 本站(else 站点路径完全不动):周期未开 → keep_pending 保持 pending,周期已开
        # 或 API 不可用则放行交给通用流程。
        if is_fengwind_site(site_url):
            _fw_status = await _fengwind_fetch_status(page, site_url)
            _fw_guard = fengwind_status_guard(_fw_status)
            if _fw_guard is not None:
                _fw_guard.site = adapter.name
                _fw_guard.adapter = adapter.kind
                return _fw_guard
        # 纯账密站:先去 /login 确保登录态(site_url 对游客常 502/auth 门禁)
        if get_account_credential(adapter.name):
            await _ensure_account_logged_in(page, adapter)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        except Exception:
            pass
        await bypass_chrome_interstitial_if_needed(page)
        await wait_text_ready(page, 40, adapter.ready_rounds)
        await dismiss_obstructing_dialogs(page, stage="post_load")
        if is_fengwind_site(site_url):
            await _ensure_fengwind_logged_in(page, site_url)

        cf = await wait_out_cloudflare(page, CF_WAIT_S)
        if cf:
            return fail_result("cloudflare", adapter=kind)
        initial_text = await _settle_loading_state(
            page, await page_text(page, 900), limit=900,
        )
        initial_block = classify_page_block(initial_text, await page_url(page))
        initial_auth_gate = kind == "newapi_profile" and is_auth_gated_empty(initial_text)
        if initial_block and not initial_auth_gate:
            reason, detail = initial_block
            return _result_from_page_block(reason, detail, adapter=kind)
        # 皮皮智绘 2026-10-25 改版:未登录时是 SPA 落地页,签到按钮只在登录后的
        # 控制台可见;遮罩层里的登录按钮未展开时不可见,通用 SSO 扫描找不到它,
        # 会话过期就只剩 no_button。必须放在 CF/upstream 分类之后,否则 Chrome
        # 错误页会被误判成 auth_required(2026-10-25 08:19 实证)。
        if is_pipiwangcom_site(site_url) and not await _pipiwangcom_console_ready(page):
            pipi_status = await _pipiwangcom_login(page)
            if pipi_status != "OK":
                return fail_result(
                    "auth_required",
                    detail=f"pipiwang login {pipi_status}",
                    adapter=kind,
                )

        cta_preferred = False
        if adapter.prefer_cta_before_auth:
            # pre-scan 同时带 already 选择器:已签态(如 yeelo v2 签到按钮仅变
            # disabled、无「今日已签到」文本)sign selector 全带 :not(:disabled)
            # 会漏命中,pre-scan 必须也能认出 done 态,否则 SPA 水合瞬态里先渲染
            # 的登录视图会带着 LinuxDO CTA 抢先进 SSO(2026-11-19 yeelo 实证:
            # 点了未绑定 handler 的按钮 → saw_linuxdo=False → TIMEOUT)。
            pre_btn, pre_used = await wait_for_any_visible(
                page, list(sign_selectors) + list(already_selectors),
                min(CTA_WAIT_S, 12.0),
                allow_generic_sign_cta=False,
            )
            if pre_btn is not None:
                cta_preferred = True
                print(f"  site CTA before auth: {pre_used}", flush=True)

        sso_status = (
            None
            if cta_preferred
            else await maybe_sso_if_needed(
                page, browser=browser, allow_linuxdo=not sso_disabled
            )
        )
        if is_terminal_sso_failure(sso_status):
            return result_from_sso_failure(sso_status, kind)
        if sso_status == "NO_BUTTON":
            text0 = await page_text(page, 500)
            btn0, _ = await first_visible(page, sign_selectors, timeout_each=800)
            if looks_logged_out(text0) and btn0 is None:
                if await _attempt_account_login_then_reload(page, adapter, site_url):
                    pass  # logged in via account+password; fall through to CTA scan
                elif sso_disabled:
                    return fail_result(
                        "auth_required",
                        detail="账号密码登录失败(LinuxDO SSO 已禁用)",
                        adapter=kind,
                    )
                else:
                    return fail_result("auth_required", detail="login page without supported SSO", adapter=kind)
        if (
            not cta_preferred
            and await is_auth_page(page, await page_text(page, 600))
            and sso_status != "OK"
        ):
            if await _attempt_account_login_then_reload(page, adapter, site_url):
                pass  # account login cleared the auth gate; fall through to CTA scan
            else:
                return fail_result("auth_required", detail="login redirect before check-in", adapter=kind)
        if sso_status == "OK":
            print("  SSO OK, settle session…", flush=True)
            await asyncio.sleep(2.5)
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                await wait_text_ready(page, 40, 12)
                await dismiss_obstructing_dialogs(page, stage="post_sso")
            except Exception:
                pass

        text = await _settle_loading_state(
            page, await page_text(page, 600), limit=600,
        )
        page_block = classify_page_block(text, await page_url(page))
        auth_gate_pending = (
            kind == "newapi_profile"
            and sso_status != "OK"
            and is_auth_gated_empty(text)
        )
        if page_block and not auth_gate_pending:
            reason, detail = page_block
            return _result_from_page_block(reason, detail, adapter=kind)
        if looks_logged_out(text) and not cta_preferred:
            sso_status = await maybe_sso_if_needed(
                page, force=True, browser=browser, allow_linuxdo=not sso_disabled
            )
            if sso_status == "OK":
                await asyncio.sleep(2.5)
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                await wait_text_ready(page, 40, 12)
                await dismiss_obstructing_dialogs(page, stage="post_sso")
            elif is_terminal_sso_failure(sso_status):
                return result_from_sso_failure(sso_status, kind)
            elif sso_status == "NO_BUTTON":
                btn0, _ = await first_visible(page, sign_selectors, timeout_each=800)
                if btn0 is None and looks_logged_out(await page_text(page, 500)):
                    if await _attempt_account_login_then_reload(page, adapter, site_url):
                        sso_status = "OK"  # account login cleared the gate
                    elif sso_disabled:
                        return fail_result(
                            "auth_required",
                            detail="账号密码登录失败(LinuxDO SSO 已禁用)",
                            adapter=kind,
                        )
                    else:
                        return fail_result("auth_required", detail="login page without supported SSO", adapter=kind)
            if looks_logged_out(await page_text(page, 500)):
                btn0, _ = await first_visible(page, sign_selectors, timeout_each=800)
                if btn0 is None:
                    if await _attempt_account_login_then_reload(page, adapter, site_url):
                        sso_status = "OK"  # account login cleared the gate
                    elif sso_disabled:
                        return fail_result(
                            "auth_required",
                            detail="账号密码登录失败(LinuxDO SSO 已禁用)",
                            adapter=kind,
                        )
                    else:
                        return fail_result("auth_required", detail=sso_fail_msg(sso_status or "unknown"), adapter=kind)

        # JSON sign-in API sites (anyrouter): the console shows neither a
        # 「签到」 CTA nor a 「已签到」 text — the site signs in via an on-load
        # POST /api/user/sign_in. After auth is settled, this is the terminal
        # answer for the day, so short-circuit before the CTA/already scans
        # (which can only miss). Running once here also prevents the previous
        # double-fire (SSO-OK block and no-CTA branch each called the API).
        if adapter.signin_api:
            signin_status = await try_signin_api(page, adapter)
            settled_suffix = ""
            if signin_status == "AUTH" and sso_status != "OK":
                # Next.js SSR / remembered_device sites (supxh) can pass wait_text_ready
                # before async /api/auth/me mints a fresh cookie. If the page does not
                # look logged out, settle briefly and retry try_signin_api once.
                try:
                    auth_text = await page_text(page, 400)
                    auth_url = await page_url(page)
                except Exception:
                    auth_text, auth_url = "", ""
                if not looks_logged_out(auth_text) and not is_auth_page_url(auth_url):
                    await asyncio.sleep(3.5)
                    await wait_text_ready(page, 40, 4)
                    await dismiss_obstructing_dialogs(page, stage="post_signin_auth")
                    signin_status = await try_signin_api(page, adapter)
                    settled_suffix = " (after settle)"
            if signin_status == "OK":
                status_text = await page_text(page, 120)
                print(f"  sign-in via API{settled_suffix}: {adapter.signin_api}", flush=True)
                return signin_api_result(adapter, status_text)
            if signin_status == "ALREADY":
                # success:false but the body explicitly confirmed today's check-in
                # was already claimed (hcnsec "今日已签到") — a real done-state.
                already_sig = "signin api already signed today"
                print(
                    f"  sign-in via API already done{settled_suffix}: {adapter.signin_api}",
                    flush=True,
                )
                return ok_result(
                    "ALREADY", adapter=kind, detail=already_sig,
                    action=ActionEvidence(kind="none"),
                    confirmation=dom_confirmation(already_sig, done_state=True),
                    pre_state="DONE", post_state="DONE",
                    transition="DONE", attribution="site",
                )
            if signin_status == "NO_GRANT":
                # success:false — genuinely declined/already-flagged. Report it
                # distinctly instead of falling through to a misleading
                # no_button (a site with signin_api has no CTA to find).
                return fail_result(
                    "no_grant", detail=f"signin api {adapter.signin_api}: success false",
                    adapter=kind, stage="confirm",
                )
            if signin_status == "AUTH" and sso_status != "OK":
                # HTTP 401/403 on a session that hasn't settled into auth — a
                # real login problem, not a declined sign-in. Report
                # auth_required so the runner re-auths instead of a misleading
                # no_grant/no_button. When sso_status==OK the 401 was
                # contradictory; fall through rather than double-report.
                return fail_result(
                    "auth_required",
                    detail=f"signin api {adapter.signin_api}: http auth failure",
                    adapter=kind,
                )
            # FAIL (network): transient — fall through so the normal CTA scan
            # can retry/finish; rare, and never double-fires (we already tried).

        await dismiss_obstructing_dialogs(page, stage="pre_already")
        already_sig = await already_done(
            page,
            already_selectors,
            trusted_already=adapter.trusted_already_selectors,
            sign_selectors=sign_selectors,
        )
        if already_sig:
            # lucky0625:已签到但尚未翻四叶草 → 补播翻卡动作。
            flip = await lucky_flip_if_needed(page, site_url)
            if flip is not None:
                print(f"  confirm(already): {already_sig} + lucky flip", flush=True)
                return flip
            return ok_result(
                "ALREADY", adapter=kind, detail=already_sig,
                action=ActionEvidence(kind="none"),
                confirmation=dom_confirmation(already_sig, done_state=True),
            )

        # hCaptcha / CF widget — WAIT on headed Chrome, don't exit instantly
        cap = await wait_out_captcha(page, CAPTCHA_WAIT_S)
        if cap == "INTERACTIVE":
            return fail_result(
                "interactive",
                detail=f"captcha not cleared in {int(CAPTCHA_WAIT_S)}s",
                adapter=kind,
            )

        if adapter.use_overlay_zapper:
            try:
                await asyncio.wait_for(page.evaluate(OVERLAY_ZAPPER_JS), timeout=5.0)
            except Exception:
                pass

        await dismiss_obstructing_dialogs(page, stage="pre_cta")
        btn, used = await wait_for_any_visible(
            page, sign_selectors, SIGN_WAIT_S, allow_generic_sign_cta=True, trusted_sign=adapter.trusted_sign_selectors
        )
        if used == "CLOUDFLARE":
            cf = await wait_out_cloudflare(page, CF_WAIT_S)
            if cf:
                return fail_result("cloudflare", adapter=kind)
            btn, used = await wait_for_any_visible(
                page, sign_selectors, 8.0, allow_generic_sign_cta=True, trusted_sign=adapter.trusted_sign_selectors
            )
        if isinstance(used, str) and used.startswith("DONE:"):
            detail = used[5:] or "done-cta"
            print(f"  done via sign scan: {detail}", flush=True)
            return confirmed_done_result(detail, adapter=kind)

        if btn is None:
            if looks_logged_out(await page_text(page, 400)):
                sso_status = await maybe_sso_if_needed(
                    page, force=True, browser=browser, allow_linuxdo=not sso_disabled
                )
                if sso_status == "OK":
                    await asyncio.sleep(2.5)
                    await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                    await wait_text_ready(page, 40, 12)
                    btn, used = await wait_for_any_visible(
                        page, sign_selectors, SIGN_WAIT_S, allow_generic_sign_cta=True, trusted_sign=adapter.trusted_sign_selectors
                    )
                    if isinstance(used, str) and used.startswith("DONE:"):
                        detail = used[5:] or "done-cta"
                        print(f"  done via sign scan after sso: {detail}", flush=True)
                        return confirmed_done_result(detail, adapter=kind)
            if btn is None:
                # Late-rendered done UI (林夕: 今日已签到 non-CTA) — recheck before fail
                already_sig = await already_done(
                    page,
                    already_selectors,
                    trusted_already=adapter.trusted_already_selectors,
                    sign_selectors=sign_selectors,
                )
                if already_sig:
                    print(f"  already after no CTA: {already_sig}", flush=True)
                    return confirmed_done_result(already_sig, adapter=kind)
                cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 60.0))
                if cap == "INTERACTIVE" or await captcha_blocking(page):
                    return fail_result(
                        "interactive",
                        detail="captcha blocks check-in",
                        adapter=kind,
                    )
                # one more done scan after captcha wait (DOM may settle)
                already_sig = await already_done(
                    page,
                    already_selectors,
                    trusted_already=adapter.trusted_already_selectors,
                    sign_selectors=sign_selectors,
                )
                if already_sig:
                    print(f"  already after captcha wait: {already_sig}", flush=True)
                    return confirmed_done_result(already_sig, adapter=kind)
                async def _try_scan_and_click(wait_s: float, *, done_label: str) -> Optional[SiteResult]:
                    scan_btn, scan_used = await wait_for_any_visible(
                        page, sign_selectors, wait_s,
                        allow_generic_sign_cta=True,
                        trusted_sign=adapter.trusted_sign_selectors,
                    )
                    if isinstance(scan_used, str) and scan_used.startswith("DONE:"):
                        detail = scan_used[5:] or "done-cta"
                        print(f"  {done_label}: {detail}", flush=True)
                        return confirmed_done_result(detail, adapter=kind)
                    if scan_btn is not None:
                        # Reuse the exact main-path click+captcha+confirm
                        # semantics — never a thinner inline copy.
                        action = ActionEvidence(
                            kind="native_click" if adapter.use_native_click else "dom_click",
                            target=str(scan_used or "dom-cta")[:160],
                            attempted_at=datetime.now().isoformat(timespec="seconds"),
                        )
                        return await _click_cta_and_confirm(page, scan_btn, scan_used, adapter, action)
                    return None

                if await dismiss_obstructing_dialogs(page, stage="pre_auth_gate") > 0:
                    dismissed_res = await _try_scan_and_click(
                        min(4.0, SIGN_WAIT_S),
                        done_label="done via sign scan after dialog dismiss",
                    )
                    if dismissed_res is not None:
                        return dismissed_res
                preview = await page_text(page, 240)
                # Auth-gated empty page (SPA 404 shell): the route needs an
                # authed session to render, the server returns 404 for guests.
                # Retry once via forced SSO + re-goto before misreporting
                # no_button — addresses the "登录门禁" pattern on several
                # New-API console/personal sites (grok-heavy, etc.).
                if is_auth_gated_empty(preview) and sso_status != "OK":
                    print("  auth-gated empty page → force SSO + re-goto", flush=True)
                    sso_retry = await maybe_sso_if_needed(
                        page, force=True, browser=browser, allow_linuxdo=not sso_disabled
                    )
                    if sso_retry == "OK":
                        await asyncio.sleep(2.5)
                        try:
                            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                            await wait_text_ready(page, 40, adapter.ready_rounds)
                        except Exception:
                            pass
                        sso_res = await _try_scan_and_click(
                            SIGN_WAIT_S,
                            done_label="done via sign scan after auth-gate SSO",
                        )
                        if sso_res is not None:
                            return sso_res
                        # SSO OK but no CTA after re-goto: if still showing a
                        # login surface it's genuinely auth; else the site has
                        # no check-in feature (fall through to no_button).
                        preview = await page_text(page, 240)
                        cur_u = await page_url(page)
                        if looks_logged_out(preview) or is_auth_page_url(cur_u):
                            return fail_result("auth_required",
                                               detail=sso_fail_msg(sso_retry or "unknown"),
                                               adapter=kind)
                        post_auth_text = await page_text(page, 1200)
                        post_auth_block = classify_page_block(
                            post_auth_text, await page_url(page)
                        )
                        if post_auth_block:
                            reason, detail = post_auth_block
                            return _result_from_page_block(reason, detail, adapter=kind)
                        missing_feature = classify_missing_checkin_feature(
                            post_auth_text, await page_url(page), kind,
                            adapter.feature_unavailable_reason,
                        )
                        if missing_feature:
                            reason, detail = missing_feature
                            return fail_result(reason, detail=detail, adapter=kind)
                        if not preview:
                            return await _empty_page_no_button_result(page, await page_url(page), kind)
                        return fail_result(
                            "no_button",
                            detail=preview[:80],
                            adapter=kind,
                        )
                    # sso_retry != "OK": dispatch every real status from
                    # maybe_sso_if_needed/try_linuxdo_sso
                    # ({OK, NO_BUTTON, CLOUDFLARE, TIMEOUT, FAIL:*, None}).
                    if sso_retry == "CLOUDFLARE":
                        return fail_result("cloudflare", adapter=kind)
                    if sso_retry == "TIMEOUT":
                        return fail_result("timeout",
                                           detail="sso authorize callback did not land",
                                           adapter=kind)
                    if sso_retry in ("UPSTREAM_UNAVAILABLE", "BUSINESS_INELIGIBLE"):
                        return result_from_sso_failure(sso_retry, kind)
                    if sso_retry and str(sso_retry).startswith("FAIL"):
                        return fail_result("auth_required",
                                           detail=sso_fail_msg(sso_retry),
                                           adapter=kind)
                    # NO_BUTTON / None: no LinuxDO CTA surfaced.  Escalate to
                    # auth_required only when the page genuinely shows a login
                    # surface; otherwise it's a dead/no-SSO page → keep the
                    # accurate no_button instead of misreporting auth_required.
                    if looks_logged_out(await page_text(page, 240)) or is_auth_page_url(await page_url(page)):
                        return fail_result("auth_required",
                                           detail=sso_fail_msg(sso_retry or "no sso cta"),
                                           adapter=kind)
                    recovered_text = await page_text(page, 1200)
                    recovered_block = classify_page_block(
                        recovered_text, await page_url(page)
                    )
                    if recovered_block:
                        reason, detail = recovered_block
                        return _result_from_page_block(reason, detail, adapter=kind)
                # Only classify after the auth-gate recovery above; otherwise
                # a guest SPA shell could be mistaken for a disabled feature.
                final_text = await page_text(page, 2000)
                final_block = classify_page_block(
                    final_text, await page_url(page)
                )
                if final_block:
                    reason, detail = final_block
                    return _result_from_page_block(reason, detail, adapter=kind)
                missing_feature = classify_missing_checkin_feature(
                    final_text, await page_url(page), kind,
                    adapter.feature_unavailable_reason,
                )
                if missing_feature:
                    reason, detail = missing_feature
                    return fail_result(reason, detail=detail, adapter=kind)
                if is_auth_page_url(final_url := await page_url(page)):
                    return fail_result(
                        "auth_required",
                        detail=f"redirected to auth page @ {final_url}",
                        adapter=kind,
                        stage="auth",
                    )
                if not preview:
                    return await _empty_page_no_button_result(page, final_url, kind)
                return fail_result(
                    "no_button",
                    detail=preview[:80],
                    adapter=kind,
                )

        action = ActionEvidence(
            kind="native_click" if adapter.use_native_click else "dom_click",
            target=str(used or "dom-cta")[:160],
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        return await _click_cta_and_confirm(page, btn, used, adapter, action)
    except Exception as e:
        detail = str(e)[:120]
        failed_url = await page_url(page)
        return fail_result(
            classify_navigation_error(str(e), failed_url), detail=detail, adapter=kind,
            action=action,
            stage="execution" if action is None else "confirm",
        )


async def _empty_page_no_button_result(page, final_url: str, kind: str) -> CheckinResult:
    """Empty shell fallback: probe same-origin /api/status once to catch origin 5xx/52x."""
    try:
        status_code = await asyncio.wait_for(
            page.evaluate(
                """async () => {
                    const ctrl = new AbortController();
                    const t = setTimeout(() => ctrl.abort(), 25000);
                    try {
                        const r = await fetch('/api/status', {
                            credentials: 'same-origin',
                            signal: ctrl.signal,
                        });
                        return r.status;
                    } catch (_) {
                        return 0;
                    } finally {
                        clearTimeout(t);
                    }
                }"""
            ),
            timeout=26.0,
        )
    except Exception:
        status_code = 0
    if isinstance(status_code, (int, float)) and int(status_code) in {
        502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530,
    }:
        code = int(status_code)
        return fail_result(
            "upstream_unavailable",
            detail=f"empty page (api/status HTTP {code}) @ {final_url}",
            adapter=kind,
            stage="upstream",
        )
    return fail_result(
        "no_button",
        detail=f"empty page @ {final_url}",
        adapter=kind,
    )


def _result_stage(result: CheckinResult) -> str:
    if result.ok:
        return "confirm"
    reason = result.reason or "unknown"
    if reason in {"cloudflare", "interactive"}:
        return "protection"
    if reason in {"timeout", "not_logged_in", "no_button", "auth_required"}:
        return "auth" if "login" in result.detail.lower() or reason == "auth_required" else "action"
    if reason in {"no_confirm"}:
        return "confirm"
    if reason in {"error", "crash"}:
        return "execution"
    return "legacy"


def _attach_legacy_evidence(result: CheckinResult) -> CheckinResult:
    """Attach only stage metadata; never synthesize missing action/confirmation."""
    result.stage = result.stage or _result_stage(result)
    return result


def apply_attribution(result: CheckinResult) -> CheckinResult:
    """Normalize legacy outcomes into the explicit causal result contract."""
    action = result.action
    no_action = action is None or action.kind == "none"
    confirmed_done = bool(
        result.post_state == "DONE"
        and result.confirmation
        and result.confirmation.checked_in_today
    )
    has_action = bool(action is not None and not no_action and action.attempted_at)
    if result.status == "ALREADY" and no_action:
        if not evidence_is_confirming(result.confirmation):
            return fail_result(
                "unattributed_success",
                detail="already result lacks precheck confirmation",
                site=result.site,
                adapter=result.adapter,
                provider=result.provider,
                stage="confirm",
                action=action,
                confirmation=result.confirmation,
            )
        result.pre_state = "DONE"
        result.post_state = "DONE"
        result.attribution = "precheck"
        result.transition = "NONE"
        return result
    if result.status == "OK":
        if (
            result.pre_state == "PENDING"
            and result.post_state == "DONE"
            and result.transition == "PENDING_TO_DONE"
            and result.attribution == "runner"
            and has_action
            and confirmed_done
        ):
            return result
        return fail_result(
            "unattributed_success",
            detail="success result lacks causal transition evidence",
            site=result.site,
            adapter=result.adapter,
            provider=result.provider,
            stage="confirm",
            action=action,
            confirmation=result.confirmation,
        )
    return result


async def checkin_on_page(
    page,
    adapter: SiteAdapter,
    browser=None,
) -> CheckinResult:
    """Resolve an ordered provider while preserving legacy behavior in Phase A."""
    # 白鸽通道：首次导航前装好 Turnstile render 挂钩；流程结束解除本标签页的 UA 覆盖
    # （cf_clearance 对齐 UA 用的 CDP 会话，站点间不得残留）。记账 / 挂钩出任何错都
    # 不能把一次签到变成异常——它只是可选的增强。
    try:
        await cf_solver.arm_turnstile_hook(page)
    except Exception as exc:
        print(f"  cf-solver: hook unavailable ({type(exc).__name__})", flush=True)
    try:
        result = await _checkin_on_page_inner(page, adapter, browser=browser)
        # 喂过 token 而站点没给出明确裁决时，按这一站的最终结果定接受 / 拒收
        try:
            await cf_solver.settle_from_result(page, result)
        except Exception as exc:
            print(f"  cf-solver: verdict bookkeeping failed ({type(exc).__name__})", flush=True)
        return result
    finally:
        await cf_solver.release_page_overrides(page)


async def _checkin_on_page_inner(
    page,
    adapter: SiteAdapter,
    browser=None,
) -> CheckinResult:

    async def legacy_performer(ctx: ProviderContext) -> CheckinResult:
        result = await legacy_checkin_on_page(
            ctx.page,
            adapter,
            browser=ctx.browser,
        )
        return apply_attribution(_attach_legacy_evidence(result))

    ctx = ProviderContext(
        site=adapter.name,
        url=adapter.url,
        adapter_kind=adapter.kind,
        page=page,
        browser=browser,
    )
    if PROVIDER_ENGINE == "legacy":
        result = await legacy_performer(ctx)
        return await _enrich_result_balance(page, adapter, result)

    registry = ProviderRegistry(
        [WisartProvider(legacy_performer), LegacyBrowserProvider(legacy_performer)]
    )
    provider = registry.resolve(
        site=adapter.name,
        url=adapter.url,
        adapter_kind=adapter.kind,
    )
    await dismiss_obstructing_dialogs(page, stage="provider_inspect")
    await provider.inspect(ctx)
    result = await provider.perform(ctx)
    result.provider = provider.name
    result = apply_attribution(result)
    if result.ok and not evidence_is_confirming(result.confirmation):
        return fail_result(
            "no_confirm", detail="provider success without confirmation",
            adapter=result.adapter, provider=provider.name, stage="confirm",
            action=result.action,
        )
    return await _enrich_result_balance(page, adapter, result)


CONCURRENCY_SAFE_KINDS = frozenset({
    "browser",
    "newapi_profile",
    "ilovecat",
    "jianzhile",
    "nailao",
    "pmcat",
    "howtofix",
    "liuguang",
    "91token",
    "mengmaai",
})


def clamp_concurrency(value: object) -> int:
    """Clamp requested tab concurrency to the safe bounded range [1, 4]."""
    try:
        parsed = int(value) if value not in (None, "") else 1
    except (TypeError, ValueError):
        parsed = 1
    return max(1, min(4, parsed))


def is_concurrency_safe(adapter: SiteAdapter) -> bool:
    """Return True when an adapter can run safely in an isolated tab pool."""
    if bool(getattr(adapter, "use_native_click", False)):
        return False
    return str(getattr(adapter, "kind", "browser") or "browser") in CONCURRENCY_SAFE_KINDS


class _ExplicitFloatAction(argparse.Action):
    """Record explicitly provided CLI numeric overrides alongside the parsed value."""

    def __call__(self, parser, namespace, values, option_string=None):
        val = float(values)
        setattr(namespace, self.dest, val)
        explicit = getattr(namespace, "_explicit_args", None)
        if explicit is None:
            explicit = set()
            setattr(namespace, "_explicit_args", explicit)
        explicit.add(self.dest)


def parse_cli_args(argv: list[str] | None = None):
    ap = argparse.ArgumentParser(
        description="Daily check-in on existing Chrome CDP (auto-discover; not hard-coded to 9222)"
    )
    ap.add_argument(
        "--cdp",
        default="",
        help="Optional CDP URL or port (e.g. 9222 or http://127.0.0.1:9223). Strict: fail if that port is down. Default: auto-discover newest headed Chrome",
    )
    ap.add_argument(
        "--allow-headless",
        action="store_true",
        help="Allow selecting headless/DrissionPage CDP (default: refuse pure headless)",
    )
    ap.add_argument(
        "--only",
        default="",
        help="Comma-separated site names to run (e.g. 7倍,ciallo)",
    )
    ap.add_argument(
        "--retry-auto-fail",
        action="store_true",
        help="Only open tasks that already have #auto-fail:…",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve pending sites and exit (no CDP)",
    )
    ap.add_argument(
        "--task-file",
        default="",
        help="Override daily task markdown path",
    )
    ap.add_argument(
        "--site-timeout",
        action=_ExplicitFloatAction,
        default=SITE_TIMEOUT_S,
        help=f"Per-site wall-clock timeout in seconds (default {SITE_TIMEOUT_S:g}). "
        "A stuck site fails with reason=timeout and the batch continues.",
    )
    ap.add_argument(
        "--batch-timeout",
        action=_ExplicitFloatAction,
        default=BATCH_TIMEOUT_S,
        help=f"Whole-batch deadline in seconds (default {BATCH_TIMEOUT_S:g}); "
        "must finish before the outer scheduler timeout.",
    )
    ap.add_argument(
        "--source", default="cli", choices=("cli", "cron", "web"),
        help="Run origin stored in system history",
    )
    ap.add_argument(
        "--doctor",
        action="store_true",
        help="Health self-check only (read-only): CDP/API/FE/SQLite/7-day failures/"
        "cron sync/state files. Never starts Chrome or runs check-ins.",
    )
    ap.add_argument(
        "--concurrency",
        type=int,
        default=clamp_concurrency(os.environ.get("DAILY_CHECKIN_CONCURRENCY", "1")),
        help="Max concurrent tabs for concurrency-safe sites (1-4; default 1).",
    )
    return ap.parse_args(argv)


def _doctor_http_status(url: str, timeout: float = 4.0) -> int | None:
    """GET url 返回 HTTP 状态码;连接失败返回 None(不打断后续检查)."""
    import urllib.error

    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:
        return None


def _summarize_recent_failures(rows: list[tuple]) -> list[str]:
    """近 N 天 FAIL 按原因聚合;rows=(reason, site). 纯函数,便于单测."""
    buckets: dict[str, list[str]] = {}
    for reason, site in rows:
        buckets.setdefault(reason or "unknown", []).append(site or "?")
    lines = []
    for reason, sites in sorted(buckets.items(), key=lambda x: (-len(x[1]), x[0])):
        shown = ", ".join(sites[:8]) + (f" 等{len(sites)}站" if len(sites) > 8 else "")
        lines.append(f"FAIL:{reason} ({len(sites)}): {shown}")
    return lines


def _doctor_exit_code(levels: list[str]) -> int:
    """聚合退出码:0 全 OK;1 有 WARN;2 有 FAIL."""
    if any(l == "FAIL" for l in levels):
        return 2
    if any(l == "WARN" for l in levels):
        return 1
    return 0


def _doctor_resolve_log_dir() -> Path:
    """解析生产日志目录:env > staging env.sh 中的 DAILY_CHECKIN_LOG_DIR > 默认.

    launchd cron 通过 ~/daily-checkin-staging/env.sh export DAILY_CHECKIN_LOG_DIR
    指向 staging/log(2026-08-25 前后端分离后 last-run/last-attempt 实际落点)。
    doctor 自身不带该 env,必须按同样优先级解析,否则会把旧 ~/.hermes/checkin
    的遗留快照误报成"626h 未更新"(2026-09-19 review 实证)。只做行级解析,
    不 source env.sh(避免执行任意 shell)。
    """
    env_val = os.environ.get("DAILY_CHECKIN_LOG_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    env_file = Path.home() / "daily-checkin-staging" / "env.sh"
    try:
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("export DAILY_CHECKIN_LOG_DIR="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return Path(val).expanduser()
    except Exception:
        pass
    return CHECKIN_LOG_DIR


def run_doctor() -> int:
    """健康自检(只读):不启停 Chrome、不触发签到、不写任务状态.

    检查项:CDP 9222、API/前端双进程、SQLite 完整性与今日任务、近 7 天失败
    聚合、cron 入口同步、launchd 批次任务、状态文件与 Obsidian 投影目录。
    退出码:0 全绿 / 1 有警告 / 2 有故障。
    """
    import subprocess
    from pathlib import Path

    checks: list[tuple[str, str, str]] = []  # (level, name, detail)

    def add(level: str, name: str, detail: str) -> None:
        checks.append((level, name, detail))
        print(f"  [{level:<4}] {name}: {detail}", flush=True)

    print("=== daily-checkin doctor ===", flush=True)

    # 1) CDP 9222
    try:
        info = discover_cdp_endpoint(prefer_port=9222, strict_prefer=False)
        http = info.get("http") or ""
        if not http:
            add("FAIL", "CDP", "无可达 headed Chrome CDP(9222 未监听且无备选)")
        else:
            ver = _doctor_http_status(f"{http.rstrip('/')}/json/version")
            if ver != 200:
                add("FAIL", "CDP", f"{http} /json/version -> {ver}(发现结果不可用)")
            elif info.get("headless"):
                add("WARN", "CDP", f"{http} 可达但为 headless;签到需要 headed 实例")
            else:
                add("OK", "CDP", f"{http} headed 正常")
    except Exception as exc:
        add("FAIL", "CDP", f"发现流程异常: {exc}")

    # 2) 后端 API 8765(期望 401=存活且鉴权开启;200=存活)
    # Web 面板可能已整体迁移到云端节点(2026-11-06 Mac->pxed): 迁移节点上本机
    # 8765/8766 本就不该运行, 设 DAILY_CHECKIN_WEB_MIGRATED_REMOTE=1 后报 SKIP
    # 而非 FAIL, 避免 doctor 恒定 exit=2 掩盖真实故障。
    web_migrated_remote = os.environ.get("DAILY_CHECKIN_WEB_MIGRATED_REMOTE", "").strip() == "1"
    api = _doctor_http_status("http://127.0.0.1:8765/api/state")
    if web_migrated_remote:
        add("SKIP", "API 8765", f"HTTP {api}(本机 web 已迁移云端看板, 仅 cron CLI 模式)")
    elif api in (200, 401):
        # GET /api/state 是 web.py 设计的公开探活端点(200 空 state);其余 /api/* 需鉴权
        add("OK", "API 8765", f"HTTP {api}(存活)")
    else:
        add("FAIL", "API 8765", f"HTTP {api}(应启动 `-m checkin_core.web --port 8765`)")

    # 3) 前端 8766
    fe = _doctor_http_status("http://127.0.0.1:8766/")
    if web_migrated_remote:
        add("SKIP", "FE 8766", f"HTTP {fe}(本机前端已迁移云端看板)")
    elif fe == 200:
        add("OK", "FE 8766", "HTTP 200")
    else:
        add("FAIL", "FE 8766", f"HTTP {fe}(应启动 scripts/serve-frontend.py --port 8766)")

    # 4) SQLite + 今日任务
    store = store_from_env()
    db_path = Path(store.path)
    if not db_path.exists():
        add("FAIL", "SQLite", f"{db_path} 不存在")
    else:
        try:
            with store.connect() as db:
                integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
                enabled = db.execute("SELECT COUNT(*) FROM sites WHERE enabled=1").fetchone()[0]
                today = datetime.now().strftime("%Y-%m-%d")
                pend = db.execute(
                    "SELECT COUNT(*) FROM daily_tasks WHERE day=? AND status='pending'", (today,)
                ).fetchone()[0]
            if str(integrity) == "ok":
                add("OK", "SQLite", f"{db_path} integrity=ok,启用站点 {enabled},今日待跑 {pend}")
            else:
                add("FAIL", "SQLite", f"integrity_check={integrity}")
        except Exception as exc:
            add("FAIL", "SQLite", f"打开/查询失败: {exc}")

        # 5) 近 7 天失败聚合
        try:
            cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
            with store.connect() as db:
                rows = db.execute(
                    "SELECT r.reason, r.site_name FROM run_items r JOIN runs ru ON r.run_id=ru.id "
                    "WHERE ru.day >= ? AND r.status='FAIL' AND r.site_name != ''",
                    (cutoff,),
                ).fetchall()
            lines = _summarize_recent_failures(rows)
            if lines:
                add("WARN", "近7天失败", f"{len(rows)} 站次; " + " | ".join(lines))
            else:
                add("OK", "近7天失败", "无")
        except Exception as exc:
            add("WARN", "近7天失败", f"查询失败: {exc}")

    # 6) cron 入口同步 + launchd 批次任务
    if sys.platform == "darwin":
        repo_sh = Path(__file__).resolve().parents[1] / "scripts" / "daily-checkin-cdp.sh"
        prod_sh = Path.home() / ".hermes" / "scripts" / "daily-checkin-cdp.sh"
        try:
            if not prod_sh.exists():
                add("WARN", "cron 入口", f"{prod_sh} 不存在")
            elif repo_sh.read_bytes() == prod_sh.read_bytes():
                add("OK", "cron 入口", "仓库脚本与 ~/.hermes 入口一致")
            else:
                add("FAIL", "cron 入口", "仓库脚本与 ~/.hermes 入口不一致,需同步")
        except Exception as exc:
            add("WARN", "cron 入口", f"比对失败: {exc}")
        try:
            out = subprocess.run(
                ["launchctl", "list", "com.mango.daily-checkin"],
                capture_output=True, text=True, timeout=8,
            )
            if out.returncode == 0 and "daily-checkin" in out.stdout:
                add("OK", "launchd 批次", "com.mango.daily-checkin 已注册")
            else:
                add("WARN", "launchd 批次", "com.mango.daily-checkin 未注册(仅 Hermes 调度时为正常)")
        except Exception as exc:
            add("WARN", "launchd 批次", f"查询失败: {exc}")
    else:
        add("OK", "系统调度", "Windows 平台使用任务计划程序 / 批处理运行")

    # 7) 状态文件新鲜度
    log_dir = _doctor_resolve_log_dir()
    for label, path in (
        ("last-run.json", log_dir / "last-run.json"),
        ("last-attempt.json", log_dir / "last-attempt.json"),
    ):
        try:
            if not path.exists():
                add("WARN", label, f"{path} 不存在")
                continue
            age_h = (time.time() - path.stat().st_mtime) / 3600.0
            if age_h > 30:
                add("WARN", label, f"已 {age_h:.0f}h 未更新")
            else:
                add("OK", label, f"{age_h:.1f}h 前更新")
        except Exception as exc:
            add("WARN", label, f"检查失败: {exc}")

    # 8) Obsidian 投影目录
    try:
        from checkin_core.store import obsidian_vault_root
        vault = obsidian_vault_root()
        d = Path(vault) / "Note" / "Task" / "daily"
        if d.is_dir():
            add("OK", "Obsidian 投影", f"{d} 存在")
        else:
            add("WARN", "Obsidian 投影", f"{d} 不存在(投影会降级为 SQLite-only)")
    except Exception as exc:
        add("WARN", "Obsidian 投影", f"解析失败: {exc}")

    levels = [c[0] for c in checks]
    code = _doctor_exit_code(levels)
    n_fail = levels.count("FAIL")
    n_warn = levels.count("WARN")
    print(f"=== doctor done: exit={code} (FAIL={n_fail} WARN={n_warn}) ===", flush=True)
    return code


def print_run_summary(results: list[CheckinResult]) -> None:
    ok = [r for r in results if r.status == "OK"]
    already = [r for r in results if r.status == "ALREADY"]
    fail = [r for r in results if r.status == "FAIL"]
    print("\n=== SUMMARY ===", flush=True)
    print(f"OK={len(ok)} ALREADY={len(already)} FAIL={len(fail)} TOTAL={len(results)}", flush=True)
    if fail:
        reasons: dict[str, list[str]] = {}
        for r in fail:
            reasons.setdefault(r.reason or "unknown", []).append(r.site or "?")
        for reason, sites in sorted(reasons.items(), key=lambda x: (-len(x[1]), x[0])):
            print(f"  FAIL:{reason} ({len(sites)}): {', '.join(sites)}", flush=True)
    if ok:
        print("  OK: " + ", ".join(r.site for r in ok if r.site), flush=True)
    if already:
        print("  ALREADY: " + ", ".join(r.site for r in already if r.site), flush=True)
    stats = cf_solver.run_stats()
    if stats["calls"] or stats.get("self_calls") or stats.get("plan_remote") or stats.get("plan_local"):
        # 白鸽成功即计费：每轮收尾把「调了多少 / 喂进去多少 / 被站点拒了多少」打出来；
        # 自铸免费，另记「试了多少 / 铸出多少」；plan= 看自铸计划有多少来自线上打码站。
        # plan 取了计划但一次自铸都没跑（全站 plan disabled / 失败缓存）也要显示——否则
        # 站端一键关自铸时这行整段消失，面板上看不出「计划层活着、只是被关了」。
        self_part = (
            f" self-mint={stats.get('self_ok', 0)}/{stats.get('self_calls', 0)}"
            f" plan=remote:{stats.get('plan_remote', 0)}/local:{stats.get('plan_local', 0)}"
        )
        self_breaker = (
            f"  !! SELF-MINT BREAKER OPEN: {stats['self_breaker_reason']}"
            if stats.get("self_breaker_reason") else ""
        )
        print(
            f"  cf-solver: calls={stats['calls']} fed={stats['solved']} rejected={stats['rejects']}{self_part}"
            + (f"  !! BREAKER OPEN: {stats['breaker_reason']}" if stats["breaker_reason"] else "")
            + self_breaker,
            flush=True,
        )


# _result_from_page_block is imported from checkin_runner.models (shared with adapters).


def warn_if_task_file_resurrected(
    task_file_path: str,
    today_str: str,
    prior_task_count: int,
    created: bool,
    *,
    prior_executed_count: int | None = None,
) -> None:
    """Loud warning when a vanished daily task file was re-seeded mid-day.

    A fresh seed is normal on first materialize (no DB rows yet, or only
    untouched ``pending`` rows pre-seeded by midnight panel sync). But if the
    DB already had executed task rows for today (or caller didn't pass
    ``prior_executed_count``), the file existed earlier and was deleted
    out-of-band — iCloud sync rollback did exactly that to 2026-11-13.
    """
    if not created or prior_task_count <= 0:
        return
    if prior_executed_count is not None and prior_executed_count <= 0:
        print(
            f"  note: task file materialized from seed: {task_file_path}"
            f" ({prior_task_count} pending DB rows for {today_str} already existed).",
            flush=True,
        )
        return
    print(
        f"  !! daily task file vanished and was re-seeded: {task_file_path}"
        f" ({prior_task_count} DB task rows for {today_str} already existed)."
        " If this day already ran, reconcile the file against the"
        " panel/DB (checkboxes, URLs, rewards) — the fresh seed"
        " may have resurrected stale rows.",
        flush=True,
    )


_RUNTIME_CONFIG_SPECS: dict[str, tuple[str, int, int, type]] = {
    "sso_timeout_s": ("SSO_TIMEOUT_S", 5, 300, float),
    "cf_wait_s": ("CF_WAIT_S", 5, 300, float),
    "captcha_wait_s": ("CAPTCHA_WAIT_S", 5, 300, float),
    "connect_retries": ("CONNECT_RETRIES", 0, 10, int),
}


def should_run_ai_auto_retry_subprocess(source: str, *, retry_auto_fail: bool = False) -> bool:
    """Suppress detached AI auto-retry subprocess when outer cron or --retry-auto-fail owns retries."""
    return str(source or "").strip().lower() != "cron" and not bool(retry_auto_fail)


def apply_runtime_config_overrides(
    store: Any, args: Any
) -> tuple[float, float, Callable[[], None]]:
    """Apply bounded explicit system_config timeout overrides (CLI explicit > DB > env/default).

    Returns `(site_timeout, batch_timeout, restore_fn)` where `restore_fn()` restores
    any mutated submodule globals cleanly at batch exit.
    """
    explicit_cli = set(getattr(args, "_explicit_args", ()) or ())
    site_timeout = float(getattr(args, "site_timeout", SITE_TIMEOUT_S) or 0) or SITE_TIMEOUT_S
    batch_timeout = float(getattr(args, "batch_timeout", BATCH_TIMEOUT_S) or 0) or BATCH_TIMEOUT_S

    explicit_db: dict[str, str] = {}
    if store is not None and hasattr(store, "get_explicit_configs"):
        try:
            raw = store.get_explicit_configs()
            if isinstance(raw, dict):
                explicit_db = {str(k): str(v) for k, v in raw.items()}
        except Exception:
            explicit_db = {}

    if not explicit_db:
        return site_timeout, batch_timeout, lambda: None

    saved: list[tuple[str, Any]] = []

    def _parse_bounded(key: str, lo: int, hi: int, caster: type) -> float | int | None:
        if key not in explicit_db:
            return None
        try:
            val = caster(int(explicit_db[key]))
        except (TypeError, ValueError):
            return None
        if not (lo <= val <= hi):
            return None
        return val

    def _sync_with_backup(sym: str, val: Any) -> None:
        if sym in _cfg.__dict__ and all(k != sym for k, _ in saved):
            saved.append((sym, _cfg.__dict__[sym]))
        _rt.sync_symbol(sym, val)

    applied_labels: list[str] = []
    if "site_timeout" not in explicit_cli:
        db_site = _parse_bounded("site_timeout_s", 10, 600, float)
        if db_site is not None:
            site_timeout = float(db_site)
            _sync_with_backup("SITE_TIMEOUT_S", site_timeout)
            applied_labels.append(f"site_timeout_s={int(site_timeout)}")

    if "batch_timeout" not in explicit_cli:
        db_batch = _parse_bounded("batch_timeout_s", 60, 7200, float)
        if db_batch is not None:
            batch_timeout = float(db_batch)
            _sync_with_backup("BATCH_TIMEOUT_S", batch_timeout)
            applied_labels.append(f"batch_timeout_s={int(batch_timeout)}")

    for cfg_key, (sym, lo, hi, caster) in _RUNTIME_CONFIG_SPECS.items():
        val = _parse_bounded(cfg_key, lo, hi, caster)
        if val is not None:
            _sync_with_backup(sym, val)
            applied_labels.append(f"{cfg_key}={val}")

    if applied_labels:
        print(f"DB runtime overrides applied: {', '.join(applied_labels)}", flush=True)

    def _restore() -> None:
        for sym, old_val in reversed(saved):
            _rt.sync_symbol(sym, old_val)

    return site_timeout, batch_timeout, _restore


async def run(argv: list[str] | None = None) -> int:
    """Run check-in batch. Returns process exit code (0/1/2)."""
    args = parse_cli_args(argv)
    if getattr(args, "doctor", False):
        return run_doctor()
    run_started = time.monotonic()
    # 白鸽通道的计数 / 熔断 / 页面备注按「一轮」计：常驻进程（面板手动重跑）里不重置的话，
    # 累计调用数和某一天的熔断会一直带进之后的每一轮。
    cf_solver.reset_run_state()
    source = getattr(args, "source", "cli")
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    run_scope, target_sites = classify_run_scope(args, only)
    today_str = datetime.now().strftime("%Y-%m-%d")
    task_file_path = args.task_file or default_task_file_path(today_str)
    store = store_from_env()
    site_timeout_cfg, batch_timeout_cfg, _restore_runtime_cfg = apply_runtime_config_overrides(store, args)
    try:
        return await _run_batch_with_store(
            args,
            store,
            run_started=run_started,
            source=source,
            only=only,
            run_scope=run_scope,
            target_sites=target_sites,
            today_str=today_str,
            task_file_path=task_file_path,
            site_timeout_cfg=site_timeout_cfg,
            batch_timeout_cfg=batch_timeout_cfg,
        )
    finally:
        _restore_runtime_cfg()


async def _run_batch_with_store(
    args: Any,
    store: Any,
    *,
    run_started: float,
    source: str,
    only: set[str],
    run_scope: str,
    target_sites: list[str],
    today_str: str,
    task_file_path: str,
    site_timeout_cfg: float,
    batch_timeout_cfg: float,
) -> int:
    tasks_content = ""
    projection_available = False
    try:
        tasks_content, created = ensure_daily_task_file(
            task_file_path, today_str, excluded_sites=store.get_deleted_site_names()
        )
        projection_available = True
        if created:
            print(f"Task file ready: {task_file_path}", flush=True)
        try:
            prior_tasks = store.tasks(today_str)
            prior_task_count = len(prior_tasks)
            prior_executed_count = sum(
                1 for t in prior_tasks
                if ((t.get("status") if isinstance(t, dict) else getattr(t, "status", "pending")) or "pending") != "pending"
            )
        except Exception:
            prior_task_count = 0
            prior_executed_count = 0
        warn_if_task_file_resurrected(
            task_file_path, today_str, prior_task_count, created,
            prior_executed_count=prior_executed_count,
        )
        # The task file is the durable projection sink for every entry point.
        # Web jobs must import it too: import_obsidian_tasks never overwrites
        # authoritative system status (ON CONFLICT keeps current status), so
        # this is safe for web/retries and makes preflight meaningful.
        # Task files are seeded from the previous day's rows, so a note-row
        # URL can trail the yaml catalog after a re-adaptation; hand the
        # catalog map over so prefer_catalog_url sites are not rolled back
        # (apikey.casa 2026-11-13: stale /profile row reverted a /redeem
        # upsert in the same morning batch that applied it).
        store.import_obsidian_tasks(
            today_str, parse_all_daily_tasks(tasks_content), task_file_path,
            catalog_urls={
                a.name: a.url for a in SITE_ADAPTERS if a.prefer_catalog_url
            },
        )
        store.materialize_day(today_str)
    except (FileNotFoundError, OSError) as e:
        # SQLite is authoritative; an unavailable Obsidian projection must not
        # prevent independent pending sites from running.
        print(f"Obsidian projection unavailable; continuing with SQLite: {e}", flush=True)
        store.materialize_day(today_str)
    except Exception as exc:
        # DB locked/corrupt at batch start: import_obsidian_tasks or
        # materialize_day failed.  Write a terminal status and abort — no
        # tasks can run without a working store.
        print(f"Initialization failed: {exc}", flush=True)
        write_last_run_status(
            exit_code=2, cdp=None, results=None,
            reason=f"init:{str(exc)[:120]}",
            source=source, scope=run_scope,
            target_sites=target_sites,
            update_business_run=False,
        )
        return 2

    # When Obsidian is present, only rows in the current open task file may run;
    # when it is absent, SQLite's pending task set is authoritative.
    # materialize_day() supplies pending rows from the enabled site catalog.
    file_task_names = {name for name, _url in parse_open_tasks(tasks_content)} if projection_available else set()

    if args.retry_auto_fail and projection_available:
        system_rows = select_retry_auto_fail_rows(
            store.tasks(today_str, pending_only=False), tasks_content
        )
        print(f"Mode: --retry-auto-fail ({len(system_rows)} tagged)", flush=True)
    elif args.retry_auto_fail:
        # Obsidian projection is unavailable, but SQLite is authoritative and
        # carries today's failed rows with last_reason. Fall back to retrying
        # today's failed tasks from DB instead of silently no-oping (the old
        # behavior left every failed site stranded whenever the markdown file
        # was missing on retry day).
        system_rows = select_db_failed_rows(
            store.tasks(today_str, pending_only=False)
        )
        print(
            f"Mode: --retry-auto-fail ({len(system_rows)} failed today via DB; "
            f"Obsidian projection unavailable)",
            flush=True,
        )
    elif only:
        # 当显式指定 --only 某个站点（如 Web 触发或手动指定）时，
        # 允许执行该站点即使其状态为 failed 或已完成，方便重试或测试。
        system_rows = [r for r in store.tasks(today_str, pending_only=False) if r.get("name") in only]
    else:
        system_rows = store.tasks(today_str, pending_only=True)
        if projection_available:
            # 2026-12-14 护栏:DB 启用站点若不在笔记行里,列出来再过滤——防止
            # 笔记行被误删(如 hiyo 12-09 vault backup 删行后 cron 静默跳过 5 天)。
            _note_dropped = [r["name"] for r in system_rows if r.get("name") not in file_task_names]
            if _note_dropped:
                print(
                    f"Warning: {len(_note_dropped)} DB site(s) missing from daily note rows "
                    f"(skipped by note filter): " + ", ".join(_note_dropped),
                    flush=True,
                )
            system_rows = [r for r in system_rows if r.get("name") in file_task_names]
        # 每日定时/全量自动化批次排除人工签到站点 (checkin_mode='manual' 或在未设定模式时包含 manual 标签)
        manual_rows = [r for r in system_rows if is_manual_row(r)]
        if manual_rows:
            print(
                f"Excluded manual-checkin sites ({len(manual_rows)}): "
                + ", ".join(r["name"] for r in manual_rows),
                flush=True,
            )
            system_rows = [r for r in system_rows if not is_manual_row(r)]
    system_rows, suppressed_rows = filter_unhealthy_rows(
        system_rows, force=bool(only or args.retry_auto_fail)
    )
    if suppressed_rows:
        print(
            "Suppressed unhealthy sites: "
            + ", ".join(
                f"{row['name']}({row.get('site_health_reason') or 'health'})"
                for row in suppressed_rows
            ),
            flush=True,
        )

    pending: list[SiteAdapter] = []
    for row in system_rows:
        name, note_url = row["name"], row["url"]
        if not name or name.startswith("雅思"):
            continue
        if only and name not in only:
            continue
        resolved = resolve_site(name, note_url)
        if not resolved:
            print(f"[skip] no site def and no url: {name}")
            continue
        pending.append(resolved)

    if run_scope == "targeted":
        target_sites = resolved_target_site_names(run_scope, pending)

    projection_error = (
        validate_task_projection_sink(
            task_file_path, tasks_content, [adapter.name for adapter in pending]
        )
        if projection_available else None
    )
    if projection_error:
        print(
            f"Task projection preflight failed; refusing business run: {projection_error}",
            flush=True,
        )
        write_last_run_status(
            exit_code=2, cdp=None, results=None, reason=projection_error,
            source=source, scope=run_scope, target_sites=target_sites,
            update_business_run=False,
        )
        return 2

    if args.dry_run:
        print(f"Pending sites: {len(pending)}", flush=True)
        for adapter in pending:
            print(f"  - {adapter.name} [{adapter.kind}] {adapter.url}", flush=True)
        print("Dry-run: not connecting CDP")
        write_last_run_status(
            exit_code=0, cdp=None, results=[], reason="dry_run",
            source=source, mode="dry_run", scope=run_scope,
            target_sites=target_sites, update_business_run=False,
        )
        return 0

    if only and not pending:
        print(f"No matching pending sites for --only {sorted(only)}")
        write_last_run_status(
            exit_code=0, cdp=None, results=[], reason="no_matching_sites",
            source=source, mode="filtered", scope=run_scope,
            target_sites=target_sites, update_business_run=False,
        )
        return 0

    if not pending:
        print("No tasks to run")
        write_last_run_status(
            exit_code=0, cdp=None, results=[], reason="no_tasks",
            source=source, mode="noop", scope=run_scope,
            target_sites=target_sites, update_business_run=False,
        )
        return 0

    print(f"Pending sites: {len(pending)}", flush=True)
    for a in pending:
        print(f"  - {a.name} [{a.kind}] {a.url}", flush=True)


    # Discover existing Chrome CDP (prefer newest headed). Running instance is
    # attach-only; the shared 9222 may only be launched when fully vacant.
    try:
        if args.cdp:
            raw = args.cdp.strip()
            # cron preflight already selected and verified this exact endpoint;
            # probe it once directly instead of re-running full discovery, which
            # could rank a different Chrome if instances changed in between.
            http = raw if raw.startswith("http") else (
                f"http://127.0.0.1:{raw}" if raw.isdigit() else f"http://{raw}"
            )
            info = _probe_cdp_http(http)
            if not info:
                # 显式指向共享 9222 时，允许在端口真空态代启恢复；三项体检不过即拒绝。
                if urlparse(http).port == cdp_launch.SHARED_CDP_PORT:
                    info = ensure_shared_cdp_endpoint(
                        port=cdp_launch.SHARED_CDP_PORT,
                        profile=cdp_launch.DEFAULT_SHARED_PROFILE,
                        allow_headless=bool(getattr(args, "allow_headless", False)),
                    )
                else:
                    raise RuntimeError(f"explicit --cdp {http} not reachable")
            if info.get("headless") and not getattr(args, "allow_headless", False):
                raise RuntimeError(
                    f"explicit --cdp {http} is headless; pass --allow-headless"
                )
            info.setdefault("reason", "explicit_cdp")
            endpoint = info
        else:
            endpoint = discover_cdp_endpoint(
                allow_headless=bool(getattr(args, "allow_headless", False)),
                allow_launch=True,
            )
        cdp_url = set_cdp_http(endpoint["http"])
        print(
            f"CDP selected: {cdp_url} headless={endpoint.get('headless')} "
            f"pages={endpoint.get('pages')} pid={endpoint.get('pid')} "
            f"score={endpoint.get('score')} reason={endpoint.get('reason')}",
            flush=True,
        )
        if endpoint.get("all"):
            print(f"  candidates: {endpoint['all']}", flush=True)
    except Exception as e:
        print(f"CDP discovery failed: {e}")
        write_last_run_status(
            exit_code=2, cdp=None, results=None,
            reason=f"cdp_discovery:{e}"[:120], source=source,
            scope=run_scope, target_sites=target_sites,
            update_business_run=False,
        )
        return 2

    results: list[CheckinResult] = []
    run_started = time.monotonic() if "run_started" not in locals() else run_started
    run_started_iso = store.now()
    run_id = store.create_run(today_str, source, endpoint)
    hard_error: tuple[int, str] | None = None
    concurrency = clamp_concurrency(
        getattr(args, "concurrency", os.environ.get("DAILY_CHECKIN_CONCURRENCY", "1"))
    )
    outbox_enqueued = 0
    parallel_sites_count = 0
    serial_sites_count = 0
    emit_outbox = outbox_enabled() or sync_mode() in ("events", "dual")
    site_timeout = float(site_timeout_cfg or 0) or float(getattr(args, "site_timeout", SITE_TIMEOUT_S) or 0) or SITE_TIMEOUT_S
    batch_timeout = float(batch_timeout_cfg or 0) or float(getattr(args, "batch_timeout", BATCH_TIMEOUT_S) or 0) or BATCH_TIMEOUT_S
    batch_deadline = run_started + batch_timeout

    # Startup watchdog: the Playwright driver spawn and the first CDP connect
    # sit OUTSIDE the batch loop's deadline check, so a hung startup (driver
    # subprocess stuck, suspended process) never reaches the loop and stalls
    # past batch_timeout (2026-11-20: 8.5h stall until user activity woke it).
    # Bound the whole startup window; a stall here fails fast like cdp_connect.
    startup_timeout = min(120.0, batch_timeout)
    holder = PlaywrightHolder()
    try:
        await asyncio.wait_for(holder.__aenter__(), timeout=startup_timeout)
    except Exception as e:
        try:
            await holder.stop()
        except Exception:
            pass
        print(f"CDP startup failed ({CDP_HTTP}): {e}")
        reason = f"cdp_startup:{e}"[:120]
        store.finish_run(run_id, 2, reason)
        if emit_outbox:
            enqueue_best_effort(
                store,
                "run_recorded",
                {
                    "day": today_str,
                    "source": source,
                    "started_at": run_started_iso,
                    "finished_at": store.now(),
                    "exit_code": 2,
                    "reason": reason,
                    "cdp": endpoint,
                    "items": [],
                },
            )
            if sync_mode() in ("events", "dual"):
                cb = resolve_sync_callback_url()
                tok = os.environ.get("DAILY_CHECKIN_DISPATCH_TOKEN", "").strip()
                if cb and tok:
                    try:
                        await asyncio.to_thread(
                            push_outbox_events, cb, tok, current_node_name(), EventOutbox(store)
                        )
                    except Exception:
                        pass
        write_last_run_status(
            exit_code=2, cdp=endpoint, results=None,
            reason=reason,
            source=source,
            scope=run_scope, target_sites=target_sites,
            update_business_run=False,
        )
        return 2

    async with holder:
        p = holder
        browser = None
        try:
            browser = await asyncio.wait_for(
                safe_connect(p), timeout=startup_timeout
            )
        except Exception as e:
            print(f"CDP connect failed ({CDP_HTTP}): {e}")
            reason = f"cdp_connect:{e}"[:120]
            store.finish_run(run_id, 2, reason)
            if emit_outbox:
                enqueue_best_effort(
                    store,
                    "run_recorded",
                    {
                        "day": today_str,
                        "source": source,
                        "started_at": run_started_iso,
                        "finished_at": store.now(),
                        "exit_code": 2,
                        "reason": reason,
                        "cdp": endpoint,
                        "items": [],
                    },
                )
                if sync_mode() in ("events", "dual"):
                    cb = resolve_sync_callback_url()
                    tok = os.environ.get("DAILY_CHECKIN_DISPATCH_TOKEN", "").strip()
                    if cb and tok:
                        try:
                            await asyncio.to_thread(
                                push_outbox_events, cb, tok, current_node_name(), EventOutbox(store)
                            )
                        except Exception:
                            pass
            write_last_run_status(
                exit_code=2, cdp=endpoint, results=None,
                reason=reason,
                source=source,
                scope=run_scope,
                target_sites=target_sites,
                update_business_run=False,
            )
            return 2

        try:
            completed_sites: set[str] = set()
            abort_stop = False
            tab_lock = asyncio.Lock()
            persist_lock = asyncio.Lock()
            active_workers = 0

            def _emit_site_outbox(name: str, db_status: str, db_reason: str, result: CheckinResult, *, only_if_not_done: bool = False, emit_health: bool = True) -> None:
                nonlocal outbox_enqueued
                if not emit_outbox:
                    return
                if enqueue_best_effort(
                    store,
                    "task_result",
                    {
                        "day": today_str,
                        "site": name,
                        "status": db_status,
                        "reason": db_reason,
                        "only_if_not_done": only_if_not_done,
                    },
                ):
                    outbox_enqueued += 1
                if emit_health and enqueue_best_effort(
                    store,
                    "site_health_updated",
                    {"site": name, "status": result.status, "reason": result.reason or ""},
                ):
                    outbox_enqueued += 1
                bal = getattr(result, "balance", None)
                if result.ok and bal is not None:
                    bal_payload = (
                        dict(bal)
                        if isinstance(bal, dict)
                        else {
                            "amount": getattr(bal, "amount", None),
                            "raw_text": getattr(bal, "raw_text", ""),
                            "currency": getattr(bal, "currency", "USD"),
                            "source": getattr(bal, "source", "api"),
                            "reward_amount": getattr(bal, "reward_amount", None),
                            "reward_text": getattr(bal, "reward_text", ""),
                        }
                    )
                    if enqueue_best_effort(
                        store,
                        "balance_recorded",
                        {"site": name, "day": today_str, "balance": bal_payload},
                    ):
                        outbox_enqueued += 1

            def _abort_adapters(adapters_to_abort: list[SiteAdapter], detail: str) -> None:
                for aborted in adapters_to_abort:
                    if aborted.name in completed_sites:
                        continue
                    completed_sites.add(aborted.name)
                    aborted_result = fail_result(
                        "batch_aborted", detail=detail, site=aborted.name,
                        adapter=aborted.kind, provider="legacy_browser", stage="infra",
                    )
                    # This runs outside the per-site try/except. A store failure on
                    # one aborted site must not escape and skip finish_run for the
                    # whole batch (leaving a dangling run row). Isolate each site.
                    try:
                        store.set_task_result(
                            today_str, aborted.name, "failed", "batch_aborted"
                        )
                        store.add_run_item(run_id, aborted_result)
                        if emit_outbox:
                            enqueue_best_effort(
                                store,
                                "task_result",
                                {
                                    "day": today_str,
                                    "site": aborted.name,
                                    "status": "failed",
                                    "reason": "batch_aborted",
                                },
                            )
                    except Exception as abort_store_err:
                        print(
                            f"  ! abort store write failed [{aborted.name}]: {abort_store_err}",
                            flush=True,
                        )
                    append_checkin_log(aborted_result, today_str)
                    results.append(aborted_result)

            def abort_remaining(start_index: int, detail: str) -> None:
                _abort_adapters(pending[start_index:], detail)

            async def _execute_one_site(adapter: SiteAdapter, *, is_parallel: bool = False) -> None:
                nonlocal browser, hard_error, abort_stop, parallel_sites_count, serial_sites_count, active_workers
                if abort_stop:
                    return
                remaining = batch_deadline - time.monotonic()
                if remaining <= BATCH_CLEANUP_RESERVE_S:
                    hard_error = (2, f"batch_timeout:{batch_timeout:.0f}s")
                    abort_stop = True
                    return
                # 站点可在 yaml 里申请更长的 wall clock (0 = 用批次默认值):
                # xmiaom 每次签到都要 logout+SSO, 失败重试一次需要两轮 SSO 预算。
                site_budget = float(getattr(adapter, "site_timeout_s", 0) or 0) or site_timeout
                effective_site_timeout = min(
                    site_budget, max(1.0, remaining - BATCH_CLEANUP_RESERVE_S)
                )
                name = adapter.name
                print(f"Running {name} [{adapter.kind}]...", flush=True)
                tab_id = None
                async with tab_lock:
                    active_workers += 1
                    # Never restart shared Playwright driver while a sibling worker is active.
                    if active_workers == 1:
                        try:
                            browser, reconn = await ensure_connected(p, browser, endpoint)
                            if reconn:
                                print("  reconnected CDP mid-batch", flush=True)
                        except Exception as e:
                            active_workers = max(0, active_workers - 1)
                            print(f"  ! CDP reconnect failed: {e} — aborting remaining sites", flush=True)
                            hard_error = (2, f"cdp_lost:{e}"[:120])
                            abort_stop = True
                            return
                    pre_page_ids = page_ids(browser)
                result = fail_result("not_started", site=name, adapter=adapter.kind)
                t0 = time.monotonic()
                try:
                    async with tab_lock:
                        tab_id = await silent_open_tab()
                        await asyncio.sleep(0.4)
                        page = await find_temp_page(browser, tab_id, pre_page_ids)
                    if page is None:
                        result = fail_result(
                            "no_temp_page",
                            detail=f"tab_id={tab_id[:8]}… not bound",
                            site=name,
                            adapter=adapter.kind,
                        )
                    else:
                        try:
                            result = await _run_site_with_timeout(
                                checkin_on_page(page, adapter, browser=browser),
                                effective_site_timeout, page,
                            )
                        except asyncio.TimeoutError:
                            print(
                                f"  ! site timeout after {effective_site_timeout:.0f}s [{name}]",
                                flush=True,
                            )
                            result = fail_result(
                                "timeout",
                                detail=f"site wall-clock {effective_site_timeout:.0f}s",
                                site=name,
                                adapter=adapter.kind,
                            )
                            if effective_site_timeout < site_budget:
                                result.reason = "batch_timeout"
                                result.detail = f"batch deadline {batch_timeout:.0f}s"
                                hard_error = (2, result.detail)
                            # best-effort close the stalled tab / extra pages below
                        result.site = name
                        result.adapter = adapter.kind
                    result.latency_ms = int((time.monotonic() - t0) * 1000)
                    # Redline: never mark success without non-empty confirm detail
                    if result.ok and not (result.detail or "").strip():
                        print(
                            f"  ! empty confirm detail → demote to no_confirm [{name}]",
                            flush=True,
                        )
                        result = fail_result(
                            "no_confirm",
                            detail="empty confirm detail",
                            site=name,
                            adapter=result.adapter or adapter.kind,
                            latency_ms=result.latency_ms,
                        )
                    async with persist_lock:
                        completed_sites.add(name)
                        if is_parallel:
                            parallel_sites_count += 1
                        else:
                            serial_sites_count += 1
                        # 窗口未开/未到期(如 fengwind 北京 <08:00): 不是业务失败,保持
                        # daily_tasks=pending 供后续批次(如 cron 08:00 后)正常重跑,
                        # 不标 done 也不标 failed,同时跳过 health 记录(非真实故障)。
                        if result.keep_pending:
                            result.projection_status = "not_attempted"
                            result.projection_reason = ""
                            print(
                                f"  ! keep pending [{name}]: {result.reason or 'window_not_open'}",
                                flush=True,
                            )
                            try:
                                store.set_task_result(today_str, name, "pending", result.reason or "", only_if_not_done=True)
                                _emit_site_outbox(name, "pending", result.reason or "", result, only_if_not_done=True, emit_health=False)
                            except Exception as db_err:
                                print(f"  ! set_task_result pending failed [{name}]: {db_err}", flush=True)
                            append_checkin_log(result, today_str)
                            try:
                                store.add_run_item(run_id, result)
                            except Exception as audit_err:
                                print(
                                    f"  ! add_run_item failed [{name}]: {audit_err}",
                                    flush=True,
                                )
                            results.append(result)
                            return
                        # Health must observe the final business result, including
                        # the empty-confirmation safety demotion above.
                        record_site_health_best_effort(store, name, result)
                        print(
                            f"[{name}] {result.msg()} ({result.latency_ms/1000:.1f}s) "
                            f"adapter={result.adapter} detail={result.detail!r}",
                            flush=True,
                        )
                        if result.ok:
                            if projection_available:
                                # Always re-read disk so Obsidian/hand edits are not clobbered.
                                try:
                                    tasks_content, changed = apply_task_success(task_file_path, name)
                                except (FileNotFoundError, OSError):
                                    changed = False
                                    tasks_content = ""
                                if changed:
                                    result.marked = True
                                    print(f"  ✓ marked task file: [{name}]", flush=True)
                                elif re.search(
                                    rf"(?m)^\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\]",
                                    tasks_content,
                                ):
                                    result.marked = True
                                    print(f"  · already marked: [{name}]", flush=True)
                                else:
                                    result.projection_status = "failed"
                                    result.projection_reason = f"task_projection_missing:{name}"
                                    result.business_status = result.status
                                    result.business_reason = result.reason
                                    print(
                                        f"  ! task projection failed; business result retained [{name}]",
                                        flush=True,
                                    )
                            else:
                                result.projection_status = "failed"
                                result.projection_reason = f"task_projection_unavailable:{task_file_path}"
                                result.business_status = result.status
                                result.business_reason = result.reason
                                print(
                                    f"  ! Obsidian projection unavailable; business result retained [{name}]",
                                    flush=True,
                                )
                            if result.marked:
                                result.projection_status = "succeeded"
                                result.projection_reason = ""
                            try:
                                store.set_task_result(today_str, name, "done")
                                if getattr(result, "balance", None):
                                    store.record_site_balance(name, today_str, result.balance)
                                _emit_site_outbox(name, "done", "", result)
                            except Exception as db_err:
                                # SQLite write failed (timeout/disk-full) AFTER the
                                # sign-in actually succeeded. Rethrowing here would
                                # flip this real OK into FAIL:crash in the DB; the
                                # Obsidian note is already marked [x]. Keep result OK.
                                print(f"  ! set_task_result done failed [{name}]: {db_err}", flush=True)
                        else:
                            fail_tag = result.reason or result.detail or "fail"
                            if projection_available:
                                try:
                                    tasks_content, fch = apply_task_failure(
                                        task_file_path, name, fail_tag
                                    )
                                except (FileNotFoundError, OSError):
                                    fch = False
                                if fch:
                                    result.projection_status = "succeeded"
                                    result.projection_reason = ""
                                    print(f"  ✗ doc #auto-fail:{fail_tag} [{name}]", flush=True)
                                else:
                                    result.projection_status = "failed"
                                    result.projection_reason = f"task_projection_missing:{name}"
                                    print(f"  ! task projection failed; continuing [{name}]", flush=True)
                            else:
                                # Failure + projection unavailable is still a failed
                                # projection: keep projection_failure_counts symmetric
                                # with the success path (both count unavailable sinks).
                                result.projection_status = "failed"
                                result.projection_reason = f"task_projection_unavailable:{task_file_path}"
                                print(f"  ! Obsidian projection unavailable; continuing [{name}]", flush=True)
                            try:
                                store.set_task_result(today_str, name, "failed", result.reason or "fail")
                                _emit_site_outbox(name, "failed", result.reason or "fail", result)
                            except Exception as db_err:
                                print(f"  ! set_task_result failed write failed [{name}]: {db_err}", flush=True)
                        append_checkin_log(result, today_str)
                        # Audit row must not escape and overwrite a committed business
                        # result. add_run_item failure is logged, never fatal here.
                        try:
                            store.add_run_item(run_id, result)
                        except Exception as audit_err:
                            print(f"  ! add_run_item failed [{name}]: {audit_err}", flush=True)
                        results.append(result)
                except Exception as e:
                    result = fail_result(
                        "crash",
                        detail=str(e)[:120],
                        site=name,
                        adapter=adapter.kind,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                    )
                    async with persist_lock:
                        completed_sites.add(name)
                        if is_parallel:
                            parallel_sites_count += 1
                        else:
                            serial_sites_count += 1
                        print(f"[{name}] {result.msg()}", flush=True)
                        if projection_available:
                            try:
                                tasks_content, fch = apply_task_failure(
                                    task_file_path, name, result.reason or "crash"
                                )
                            except (FileNotFoundError, OSError):
                                fch = False
                            if fch:
                                result.projection_status = "succeeded"
                                result.projection_reason = ""
                                print(f"  ✗ doc #auto-fail:crash [{name}]", flush=True)
                            else:
                                result.projection_status = "failed"
                                result.projection_reason = f"task_projection_missing:{name}"
                                print(f"  ! task projection failed; continuing [{name}]", flush=True)
                        else:
                            # Keep projection_status symmetric with success path when
                            # the durable sink is unavailable on a crash failure.
                            result.projection_status = "failed"
                            result.projection_reason = f"task_projection_unavailable:{task_file_path}"
                        append_checkin_log(result, today_str)
                        # Crash path guard: never overwrite a committed "done".
                        # If the business result already persisted success before
                        # the exception, keep it; only mark failed if not yet done.
                        try:
                            store.set_task_result(
                                today_str, name, "failed", result.reason,
                                only_if_not_done=True,
                            )
                            _emit_site_outbox(
                                name, "failed", result.reason or "crash", result, only_if_not_done=True, emit_health=False
                            )
                        except Exception as db_err:
                            print(f"  ! set_task_result crash failed [{name}]: {db_err}", flush=True)
                        try:
                            store.add_run_item(run_id, result)
                        except Exception as audit_err:
                            print(f"  ! add_run_item failed (crash) [{name}]: {audit_err}", flush=True)
                        results.append(result)
                finally:
                    async with tab_lock:
                        active_workers = max(0, active_workers - 1)
                    if tab_id:
                        try:
                            await close_extra_pages(
                                browser,
                                pre_page_ids,
                                owned_root_target_id=tab_id,
                            )
                        except Exception as e:
                            print(f"  ! extra page cleanup: {e}", flush=True)
                    await silent_close_tab(tab_id, reason=result.msg())
                    await asyncio.sleep(0.8)

            if concurrency > 1:
                safe_adapters = [a for a in pending if is_concurrency_safe(a)]
                serial_adapters = [a for a in pending if not is_concurrency_safe(a)]
                if safe_adapters:
                    sem = asyncio.Semaphore(concurrency)

                    async def _bounded_worker(ad: SiteAdapter) -> None:
                        async with sem:
                            await _execute_one_site(ad, is_parallel=True)

                    await asyncio.gather(*(_bounded_worker(ad) for ad in safe_adapters))
                if not abort_stop:
                    for ad in serial_adapters:
                        if abort_stop:
                            break
                        await _execute_one_site(ad, is_parallel=False)
                if abort_stop and hard_error is not None:
                    _abort_adapters(pending, hard_error[1])
            else:
                for adapter_index, adapter in enumerate(pending):
                    await _execute_one_site(adapter, is_parallel=False)
                    if abort_stop and hard_error is not None:
                        abort_remaining(adapter_index, hard_error[1])
                        break
        finally:
            await safe_disconnect(browser)
            # 自铸专用的 patchright 驱动随批次收尾停掉（只断本进程的 CDP 客户端）
            try:
                await cf_solver.self_mint_shutdown()
            except Exception as exc:
                print(f"  ! self-mint shutdown note: {exc}", flush=True)

    print("Done writing task file", flush=True)
    print_run_summary(results)
    ec, final_reason = finalize_batch_status(results, hard_error)
    store.finish_run(run_id, ec, final_reason)
    run_finished_iso = store.now()
    if emit_outbox and enqueue_best_effort(
        store,
        "run_recorded",
        {
            "day": today_str,
            "source": source,
            "started_at": run_started_iso,
            "finished_at": run_finished_iso,
            "exit_code": ec,
            "reason": final_reason,
            "cdp": endpoint,
            "items": [build_run_item_payload(r) for r in results],
        },
    ):
        outbox_enqueued += 1
    latencies = [int(getattr(r, "latency_ms", 0) or 0) for r in results]
    telemetry = {
        "total_ms": int((time.monotonic() - run_started) * 1000),
        "concurrency": concurrency,
        "parallel_sites": parallel_sites_count,
        "serial_sites": serial_sites_count,
        "avg_site_ms": int(sum(latencies) / len(latencies)) if latencies else 0,
        "max_site_ms": max(latencies) if latencies else 0,
        "outbox_enqueued": outbox_enqueued,
        "sync_mode": sync_mode(),
    }
    write_last_run_status(
        exit_code=ec, cdp=endpoint, results=results,
        reason=final_reason, source=source, scope=run_scope,
        target_sites=target_sites,
        update_business_run=should_update_business_run(run_scope, source),
        telemetry=telemetry,
    )
    if sync_mode() in ("events", "dual"):
        cb = resolve_sync_callback_url()
        tok = os.environ.get("DAILY_CHECKIN_DISPATCH_TOKEN", "").strip()
        if cb and tok:
            try:
                await asyncio.to_thread(
                    push_outbox_events, cb, tok, current_node_name(), EventOutbox(store)
                )
            except Exception:
                pass
    # AI Inspection & Auto-Remediation hook (best-effort, fail-safe)
    ai_report = None
    if source in ("cron", "cli") and run_scope == "full" and hard_error is None:
        try:
            ai_enabled = (
                os.environ.get("CHECKIN_AI_INSPECTOR_ENABLED")
                or store.get_config("ai_inspector_enabled", "false")
            ).lower() in ("true", "1", "yes", "on")
            failed_results = [r for r in (results or []) if getattr(r, "status", None) == "FAIL"]
            policy = (
                os.environ.get("CHECKIN_AI_INSPECTOR_POLICY")
                or store.get_config("ai_inspector_policy", "on_failure")
            ).lower()

            should_inspect = ai_enabled and (failed_results or policy == "always")
            if should_inspect:
                from checkin_core.ai_inspector import AIInspector
                from checkin_core.remediation_engine import RemediationEngine

                channels = store.get_ai_channels() if hasattr(store, "get_ai_channels") else []

                if channels and failed_results:
                    inspector = AIInspector(
                        store=store,
                        channels=channels,
                    )
                    ai_report = await inspector.inspect_failures(
                        today_str, failed_results, source=source
                    )
                    if ai_report:
                        remediation_records: list[dict[str, Any]] = []
                        suppressed = RemediationEngine.apply_auto_suppression(ai_report, store)
                        for s_site in suppressed:
                            remediation_records.append({
                                "site_name": s_site,
                                "action": "suppress",
                                "status": "success",
                            })
                        auto_retry_enabled = (
                            os.environ.get("CHECKIN_AI_AUTO_RETRY_ENABLED")
                            or store.get_config("ai_auto_retry_enabled", "true")
                        ).lower() in ("true", "1", "yes", "on")
                        if auto_retry_enabled and ai_report.auto_retry_targets:
                            if not should_run_ai_auto_retry_subprocess(
                                source,
                                retry_auto_fail=bool(getattr(args, "retry_auto_fail", False)),
                            ):
                                print(
                                    f"  AI auto-retry subprocess skipped (source={source}; "
                                    "managed by batch --retry-auto-fail)",
                                    flush=True,
                                )
                            else:
                                max_retry_raw = (
                                    os.environ.get("CHECKIN_AI_AUTO_RETRY_MAX")
                                    or store.get_config("ai_auto_retry_max", "3")
                                )
                                try:
                                    max_targets = max(0, int(max_retry_raw))
                                except (TypeError, ValueError):
                                    max_targets = 3
                                scheduled = RemediationEngine.schedule_retries(
                                    ai_report.auto_retry_targets,
                                    today_str,
                                    store,
                                    max_targets=max_targets,
                                )
                                for r_site in scheduled:
                                    remediation_records.append({
                                        "site_name": r_site,
                                        "action": "retry",
                                        "status": "scheduled",
                                    })
                        if remediation_records and hasattr(store, "update_latest_ai_remediation_log"):
                            try:
                                store.update_latest_ai_remediation_log(today_str, remediation_records)
                            except Exception as upd_err:
                                print(f"  AI remediation log update skipped: {upd_err}", flush=True)
                        if emit_outbox and hasattr(store, "get_latest_ai_inspection"):
                            try:
                                latest_ai = store.get_latest_ai_inspection(today_str)
                                if latest_ai:
                                    enqueue_best_effort(
                                        store,
                                        "ai_inspection_recorded",
                                        {
                                            "day": latest_ai.get("day", today_str),
                                            "source": latest_ai.get("source", source),
                                            "model": latest_ai.get("model", ""),
                                            "prompt_tokens": latest_ai.get("prompt_tokens", 0),
                                            "completion_tokens": latest_ai.get("completion_tokens", 0),
                                            "latency_ms": latest_ai.get("latency_ms", 0),
                                            "status": latest_ai.get("status", "ok"),
                                            "summary": latest_ai.get("summary", ""),
                                            "structured_json": latest_ai.get("structured_json", "{}"),
                                            "remediation_log": latest_ai.get("remediation_log", "[]"),
                                        },
                                    )
                            except Exception:
                                pass
        except Exception as ai_exc:
            print(f"  AI inspector hook skipped: {ai_exc}", flush=True)

    # Notification is best-effort; never fails the batch. Only cron full runs
    # with no hard error fire the daily summary (avoids spurious TG noise on
    # web "run all" and partial/retry batches).
    if source == "cron" and run_scope == "full" and hard_error is None:
        try:
            await asyncio.to_thread(
                notify_daily_summary, results, today_str,
                run_source=source, run_scope=run_scope,
                store=store, ai_report=ai_report,
            )
        except Exception:
            pass
    return ec


def acquire_run_lock():
    """Acquire a non-blocking whole-batch singleton lock."""
    RUN_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = RUN_LOCK_PATH.open("a+")
    if sys.platform == "win32":
        import msvcrt
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return None
    else:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"pid={os.getpid()} started={datetime.now().isoformat(timespec='seconds')}\n")
    handle.flush()
    return handle


def release_run_lock(lock_handle) -> None:
    if lock_handle is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                lock_handle.seek(0)
                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        elif fcntl is not None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        try:
            lock_handle.close()
        except Exception:
            pass



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
