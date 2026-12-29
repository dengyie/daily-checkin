"""Auto-extracted Phase 1 module: checkin_runner.models."""
from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import field

from checkin_runner.config import (
    AdapterKind,
    CheckinResult,
    DEFAULT_SIGN_SELECTORS,
    NEWAPI_ALREADY_SELECTORS,
    NEWAPI_SIGN_SELECTORS,
    Status,
)

def ok_result(status: Status = "OK", **kw) -> CheckinResult:
    return CheckinResult(status=status, **kw)


def fail_result(reason: str, detail: str = "", **kw) -> CheckinResult:
    return CheckinResult(status="FAIL", reason=reason, detail=detail, **kw)


def pending_result(reason: str, detail: str = "", **kw) -> CheckinResult:
    """业务未到期/窗口未开:FAIL + keep_pending。写回时保持 daily_tasks=pending,
    不标 done(避免误判已签)也不标 failed(避免 cron 不再重试)。"""
    return CheckinResult(status="FAIL", reason=reason, detail=detail, keep_pending=True, **kw)


def result_from_page_block(
    reason: str,
    detail: str,
    *,
    adapter: str,
    action=None,
) -> CheckinResult:
    """window_not_open keeps daily_tasks pending for the post-open cron; other blocks fail."""
    if reason == "window_not_open":
        return pending_result(reason, detail=detail, adapter=adapter, action=action)
    return fail_result(reason, detail=detail, adapter=adapter, action=action)


def result_from_legacy(s: str, **kw) -> CheckinResult:
    """Bridge old string returns → CheckinResult (SSO path still uses strings)."""
    if s in ("OK", "ALREADY"):
        return ok_result(s, **kw)  # type: ignore[arg-type]
    text = (s or "").strip()
    if text.startswith("FAIL:not logged in"):
        m = re.search(r"\(([^)]+)\)", text)
        reason = (m.group(1) if m else "not_logged_in").lower().replace(" ", "_")
        return fail_result(reason, detail=text, **kw)
    if text.startswith("FAIL:"):
        body = text[5:]
        if body.startswith("button not visible"):
            return fail_result("no_button", detail=body, **kw)
        if "开始转动" in body:
            return fail_result("no_spin", detail=body, **kw)
        if body.startswith("no "):
            return fail_result("no_button", detail=body, **kw)
        return fail_result("error", detail=body, **kw)
    if text.startswith("CRASH:"):
        return fail_result("crash", detail=text, **kw)
    return fail_result("unknown", detail=text, **kw)


@dataclass
class SiteAdapter:
    """Light site adapter. kind is classification + selector pack; only bohe/arkengine/agentrouter have extra flow."""

    name: str
    url: str
    kind: AdapterKind = "browser"
    sign_selectors: list[str] = field(default_factory=list)
    already_selectors: list[str] = field(default_factory=list)
    ready_rounds: int = 15
    prefer_cta_before_auth: bool = False
    use_native_click: bool = False
    use_overlay_zapper: bool = True
    trusted_sign_selectors: bool = False
    trusted_already_selectors: bool = False
    prefer_catalog_url: bool = False
    feature_unavailable_reason: str = ""
    # Absolute or site-relative JSON sign-in API (anyrouter: /api/user/sign_in).
    # Such sites don't show a 「签到」 CTA nor a 「已签到」 text — their console
    # silently POSTs this on load and credits balance. We call it directly;
    # the endpoint is idempotent (an already-signed session still returns
    # success:true), so a live logged-in session can land the sign-in anytime.
    signin_api: str = ""
    # signin_api sites whose API layer also demands the X-New-Api-User / custom
    # "New-Api-User: <localStorage.uid>" identity header (hcnsec edge/proxy style).
    # try_signin_api then injects localStorage uid into the request header.
    signin_api_uid_header: bool = False
    # agentrouter: the sign button may be a bare <button>「签到」/「领取」 with
    # NO click handler visible to the nav/CTA heuristics (its reward is granted
    # on the login trigger, not the button). The dedicated agentrouter flow
    # always treats an explicit button match as clickable instead of
    # trusting the generic CTA classifier to prove an onclick attribute.
    trust_cta_has_text: bool = False
    # Pure-account sites whose real login page is NOT scheme://netloc/login.
    # gemai(api.gemai.cc) 的 /login 直接 404,真登录卡在 /sign-in;columbina 靠
    # /login→/sign-in 重定向所以不需要。_ensure_account_logged_in 用该值
    # override 派生 URL(缺省回退到 /login 派生)。
    login_url: str = ""
    # 账密兜底前置动作:密码框藏在非默认 tab 时(minekuai 登录页默认停在
    # 「验证码登录」,密码框不可见 → 探测 NO_BUTTON 静默放弃,12-01/02/04/13
    # auth_required 全是这个根因),探测 input[type=password] 前先逐个点击这些
    # 选择器切出密码 tab。空列表 = 无前置动作(全部既有站零行为变化)。
    login_prep_selectors: list[str] = field(default_factory=list)
    # Per-site wall clock override; 0 means "use the batch default (SITE_TIMEOUT_S)".
    # 需要每次都强制重登录的站(xmiaom)必须留出两轮 SSO 的预算, 否则第一次
    # 超时后的重试会被站点级计时器直接砍断。
    site_timeout_s: float = 0.0
    # sub2api 系 iframe 签到参数化(2026-11-24 chatflowsai 接入):Sub2API 产品系
    # 站点(ai.chatflowsai.com 等)与 sub2api.0api.me 同构——主页面 iframe 内嵌
    # 签到页,但 iframe URL 特征与按钮 id 不同。缺省回落 sub2api 原值,保证
    # 既有站零行为变化。
    # iframe URL 的子串匹配特征(sub2api: "operations-ui"; chatflowsai: "/checkin/")。
    iframe_url_hint: str = ""
    # iframe 内签到按钮的 CSS id(sub2api: "checkin"; chatflowsai: "btn")。
    iframe_btn_id: str = ""


def _A(
    name: str,
    url: str,
    signs: list[str],
    already: list[str],
    kind: AdapterKind = "browser",
    ready_rounds: int = 15,
) -> SiteAdapter:
    return SiteAdapter(
        name=name,
        url=url,
        kind=kind,
        sign_selectors=signs,
        already_selectors=already,
        ready_rounds=ready_rounds,
        trusted_sign_selectors=True,
        trusted_already_selectors=True,
    )


# name → adapter. 薄荷 = bohe; New-API personal = newapi_profile
def _N(
    name: str,
    url: str,
    signs: list[str] | None = None,
    already: list[str] | None = None,
    ready_rounds: int = 15,
    prefer_catalog_url: bool = False,
    login_url: str = "",
) -> SiteAdapter:
    """New-API style personal/check-in page (7x pattern)."""
    return SiteAdapter(
        name=name,
        url=url,
        kind="newapi_profile",
        sign_selectors=list(signs or NEWAPI_SIGN_SELECTORS),
        already_selectors=list(already or NEWAPI_ALREADY_SELECTORS),
        ready_rounds=ready_rounds,
        trusted_sign_selectors=signs is not None,
        trusted_already_selectors=already is not None,
        prefer_catalog_url=prefer_catalog_url,
        login_url=login_url,
    )


def _B(
    name: str,
    url: str,
    signs: list[str] | None = None,
    already: list[str] | None = None,
    ready_rounds: int = 15,
    prefer_cta_before_auth: bool = False,
    use_native_click: bool = False,
    use_overlay_zapper: bool = True,
    prefer_catalog_url: bool = False,
    feature_unavailable_reason: str = "",
    signin_api: str = "",
    signin_api_uid_header: bool = False,
    trust_cta_has_text: bool = False,
    kind: AdapterKind = "browser",
    login_url: str = "",
    site_timeout_s: float = 0.0,
    iframe_url_hint: str = "",
    iframe_btn_id: str = "",
    login_prep_selectors: list[str] | None = None,
    ) -> SiteAdapter:
    return SiteAdapter(
        name=name,
        url=url,
        kind=kind,
        sign_selectors=list(signs or DEFAULT_SIGN_SELECTORS),
        already_selectors=list(
            already
            or [
                'text=今日已签到',
                'text=签到成功',
                'text=今日已签',
                'button:has-text("已签到")',
                'button:has-text("今日已签到")',
            ]
        ),
        ready_rounds=ready_rounds,
        prefer_cta_before_auth=prefer_cta_before_auth,
        use_native_click=use_native_click,
        use_overlay_zapper=use_overlay_zapper,
        trusted_sign_selectors=signs is not None,
        trusted_already_selectors=already is not None,
        prefer_catalog_url=prefer_catalog_url,
        feature_unavailable_reason=feature_unavailable_reason,
        signin_api=signin_api,
        signin_api_uid_header=signin_api_uid_header,
        trust_cta_has_text=trust_cta_has_text,
        login_url=login_url,
        site_timeout_s=site_timeout_s,
        iframe_url_hint=iframe_url_hint,
        iframe_btn_id=iframe_btn_id,
        login_prep_selectors=list(login_prep_selectors or []),
    )



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
