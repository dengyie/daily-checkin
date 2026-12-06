#!/usr/bin/env python3
"""
Bulletproof daily check-in on an EXISTING Chrome with remote debugging.

Rules (user-facing):
- connect_over_cdp only — never kill/restart Chrome, never launch a duplicate instance
- EXCEPTION (2026-10-30 用户定调): 9222 端口**真空态**允许代启共享浏览器
  （三项体检：无监听 + 无 Chrome 进程 + profile 无 Singleton 锁），见 cdp_launch.py
  与 [[Note/Infra/本机 Windows 常驻进程与内存清理]]
- NEVER open a new browser window/process beyond that single vacant-state recovery
- Discover live CDP endpoints (do not hardcode only :9222); prefer newest headed Chrome
- silent temp tab: HTTP CDP /json/new → work → /json/close ONLY after full flow returns
- bind page by CDP target id — never fall back to last/arbitrary page
- unauthenticated → LinuxDO SSO (never bare short-circuit)
- ALWAYS real-click agreement BEFORE LinuxDO
- long OAuth / CF wait — never close mid-login
- success only with business confirm text — never mark on guess
- poll body text; force-click; no networkidle
"""

from __future__ import annotations

import sys
import asyncio
import base64
import calendar
import socket

# Windows consoles may default to a legacy code page such as cp1252. The runner
# prints Chinese status messages, so make its own text streams UTF-8 before any
# fallback path can turn a recoverable Obsidian error into UnicodeEncodeError.
for _console_stream in (sys.stdout, sys.stderr):
    try:
        _console_stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

if sys.platform != "win32":
    import fcntl
else:
    fcntl = None
import contextlib
import hashlib
import hmac
import os
import json
import math
import random
import re
import secrets
import ssl
import time
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urljoin, urlparse

from playwright.async_api import async_playwright

# cdp_launch 与本文件同目录；测试用 spec_from_file_location 加载本模块时仓库根
# 未必在 sys.path，故显式把本文件所在目录加进去再导入。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cdp_launch

from checkin_core.models import (
    ActionEvidence,
    ConfirmationEvidence,
    IdentityEvidence,
    BalanceEvidence,
    evidence_dict,
    evidence_is_confirming,
)
from checkin_core.providers import LegacyBrowserProvider, ProviderContext, WisartProvider
from checkin_core.notify import notify_daily_summary
from checkin_core.registry import ProviderRegistry
from checkin_core.store import store_from_env

# Mutable: set at run start via discover_cdp_endpoint(). Env CDP_HTTP / CDP_PORT still work.
CDP_HTTP = os.environ.get("CDP_HTTP", "").strip() or "http://127.0.0.1:9222"
SSO_POLL_S = 1.0
# L2 defaults: shorter waits (override via env). CAPTCHA still 1s.
SSO_TIMEOUT_S = float(os.environ.get("SSO_TIMEOUT_S", "45"))
CF_WAIT_S = float(os.environ.get("CF_WAIT_S", "80"))
CAPTCHA_WAIT_S = float(os.environ.get("CAPTCHA_WAIT_S", "40"))  # Turnstile may self-clear; wait before failing
CTA_WAIT_S = float(os.environ.get("CTA_WAIT_S", "8"))  # LinuxDO / login UI before NO_BUTTON
SIGN_WAIT_S = float(os.environ.get("SIGN_WAIT_S", "8"))
MIN_DWELL_AFTER_SSO_CLICK_S = float(os.environ.get("MIN_DWELL_AFTER_SSO_CLICK_S", "4"))
CONNECT_TIMEOUT_S = float(os.environ.get("CONNECT_TIMEOUT_S", "25.0"))
CLOSE_TIMEOUT_S = 5.0
# Bounded CDP call -- a half-dead websocket (Chrome stuck on a stalled tab)
# must not hang page_cdp_target_id / SSO cleanup / close_extra_pages, which
# otherwise freezes the whole batch on an await that never resolves.
CDP_CALL_TIMEOUT_S = float(os.environ.get("CDP_CALL_TIMEOUT_S", "5.0"))
GOTO_TIMEOUT_MS = 30000
# verydio-style pages gate /api/checkin on a Turnstile token that the widget
# fills ~5s after load; CTA_WAIT_S(8) is not enough after an SSO login.
POLL_TURNSTILE_S = float(os.environ.get("POLL_TURNSTILE_S", "0.6"))
TURNSTILE_TOKEN_WAIT_S = float(os.environ.get("TURNSTILE_TOKEN_WAIT_S", "12"))
# Connect retry — a single CDP handshake hiccup must not kill the whole batch.
CONNECT_RETRIES = int(os.environ.get("CONNECT_RETRIES", "3"))
CONNECT_RETRY_BACKOFF_S = float(os.environ.get("CONNECT_RETRY_BACKOFF_S", "1.5"))
# Per-site wall clock — one stuck site (CF + SSO + waits) cannot stall the batch.
SITE_TIMEOUT_S = float(os.environ.get("SITE_TIMEOUT_S", "120"))
BATCH_TIMEOUT_S = float(os.environ.get("BATCH_TIMEOUT_S", "6600"))
BATCH_CLEANUP_RESERVE_S = float(os.environ.get("BATCH_CLEANUP_RESERVE_S", "30"))
# One configured directory owns wrapper logs, JSONL, last-run, DB defaults and lock.
CHECKIN_LOG_DIR = Path(
    os.environ.get("DAILY_CHECKIN_LOG_DIR", str(Path.home() / ".hermes" / "checkin"))
).expanduser()
LAST_RUN_STATUS = CHECKIN_LOG_DIR / "last-run.json"
LAST_ATTEMPT_STATUS = CHECKIN_LOG_DIR / "last-attempt.json"
RUN_LOCK_PATH = CHECKIN_LOG_DIR / "daily-checkin.lock"
PROVIDER_ENGINE = os.environ.get("CHECKIN_PROVIDER_ENGINE", "provider").strip().lower()

# Account+password credential document (Obsidian vault, iCloud-synced, NOT in git).
# Sites that need username/password login (no OAuth) read their creds from here.
# Override path via env; default is the vault doc Note/Accounts/网络账号/签到公益站账密.md.
# On non-macOS hosts the iCloud vault path is meaningless, so the default points
# at a local 0600 file instead; operators should set DAILY_CHECKIN_ACCOUNTS_FILE
# explicitly on non-macOS hosts to point at the provisioned credential doc.
if sys.platform == "darwin":
    DEFAULT_ACCOUNTS_FILE = (
        Path.home()
        / "Library"
        / "Mobile Documents"
        / "iCloud~md~obsidian"
        / "Documents"
        / "obsidian-note"
        / "Note"
        / "Accounts"
        / "网络账号"
        / "签到公益站账密.md"
    )
else:
    DEFAULT_ACCOUNTS_FILE = Path.home() / ".config" / "daily-checkin" / "accounts.md"
ACCOUNTS_FILE = Path(
    os.environ.get("DAILY_CHECKIN_ACCOUNTS_FILE", str(DEFAULT_ACCOUNTS_FILE))
).expanduser()

# STRICT business confirm only — bare "已签到" in calendars/history is NOT enough
STRONG_SUCCESS_PATTERNS = (
    r"(?<!尚未)(?<!没有)(?<!还未)(?<!请先)(?<!未)今日已签到",
    r"(?<!尚未)(?<!没有)(?<!还未)(?<!请先)(?<!未)今日已签(?!到?\s*按钮)",
    # 「签到成功」仅当归为真实完成态确认:若后接「后才能/后可/随后才」等
    # 说明性/未来条件词(如 lucky0625 的「签到成功后才能翻牌」)是页面常驻
    # 指引文案,并非当日已签状态,必须排除,否则未签到也会被误判为 ALREADY。
    # 真实的完成态是「恭喜完成/独立句号结尾」或「今日+额度」结算句。
    r"(?<!未)今日签到成功(?!后|失败)",
    r"(?<!未能)(?<!尚未)(?<!没有)(?<!还未)(?<!未)(?<!不)签到成功(?![^{}]{0,6}?(?:后|之后|再|才|可|就|随即|方|便|失败))",
    r"(?<!未能)(?<!未)领取成功(?!.{0,4}?(?:后|再|才|即可|失败))",
    r"(?<!尚未)(?<!没有)(?<!未)今日已领取",
    r"(?<!尚未)(?<!没有)(?<!未)已经签到",
    r"今天的叶子已经摘过啦",
    r"already\s*checked\s*in",
    r"check[- ]?in\s*successful",
    r"checked\s*in\s*today",
    r"(?<!尚未)(?<!未)今日签到完成",
    r"(?<!未能)(?<!未)签到完成",
)
# Weak tokens only valid WITH day context (handled in is_valid_checkin_confirm)
WEAK_NEED_TODAY = ("已签到", "已领取", "Checked in", "already checked")
# NOTE: never use bare 额度/获得/已完成/恭喜/历史日历「已签到」

# CTA priority: 立即签到 / 打卡 / Check in. Never prefer section header「每日签到…描述」
DEFAULT_SIGN_SELECTORS = [
    'button:has-text("立即签到")',
    'button:has-text("签到领取奖励")',
    'button:has-text("今日签到")',
    'button:has-text("立即打卡")',
    'button:has-text("今日打卡")',
    'button:has-text("打卡")',
    'button:has-text("Check in")',
    'button:has-text("Check-in")',
    'button:has-text("Checkin")',
    'button:has-text("签到"):not(:has-text("每日签到"))',
    'button:has-text("签到")',  # last; filtered by is_sign_cta_text
    'a:has-text("立即签到")',
    'a:has-text("签到")',
    'a:has-text("打卡")',
    '[role="button"]:has-text("立即签到")',
    '[role="button"]:has-text("签到")',
    '[role="button"]:has-text("打卡")',
    'div[class*="btn"]:has-text("立即签到")',
    'div[class*="btn"]:has-text("签到")',
    'div[class*="button"]:has-text("立即签到")',
    'div[class*="button"]:has-text("签到")',
]

# New-API / 七倍算力 personal pages: 立即签到 + toast/disabled 已签到
NEWAPI_SIGN_SELECTORS = [
    'button:has-text("立即签到")',
    'button:has-text("签到领取奖励")',
    'button:has-text("今日签到")',
    'button:has-text("签到"):not(:has-text("每日签到"))',
    'button:has-text("签到")',
    'a:has-text("立即签到")',
    'a:has-text("签到")',
    '[role="button"]:has-text("立即签到")',
    '[role="button"]:has-text("签到")',
]
NEWAPI_ALREADY_SELECTORS = [
    'button:has-text("已签到")',
    'button:has-text("今日已签到")',
    'text=签到成功',
    'text=今日已签到',
    'text=今天已签',
]

# PM-Plan(plan.pmcat.top)自研 SPA:今日签到按钮是 button[data-action="checkin"],
# 已签态同一按钮 disabled 且文案变「今日已签到」。常量前置是因为
# _BUILTIN_SITE_ADAPTERS 在 import 期求值。
PMCAT_CTA_SELECTORS = [
    'button[data-action="checkin"]:not([disabled])',
    'button[data-action="checkin"]',
]
PMCAT_DONE_SELECTORS = [
    'button[data-action="checkin"][disabled]',
    'text=今日已签到',
]
# 纯 LINUX DO OAuth,站内没有账密入口:会话过期只能重走这个入口。
# 未登录 GET 会 303 到 connect.linux.do/oauth2/authorize(实测 2026-11-01)。
PMCAT_LOGIN_URL = "https://plan.pmcat.top/v1/oauth/login"
PMCAT_HOST = "plan.pmcat.top"
PMCAT_CAPTCHA_MAX_TRIES = 3
# SSO 段与签到共用站点 wall clock(staging 60s):入口导航单独压到 8s,
# 避免 login 页挂起时 30s goto 就把签到预算吃光(见 _pmcat_ensure_sso)。
PMCAT_SSO_GOTO_TIMEOUT_MS = 8000


OVERLAY_ZAPPER_JS = """
() => {
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', keyCode: 27 }));
  let n = 0;
  for (const el of document.querySelectorAll('*')) {
    const s = getComputedStyle(el);
    if (s.position !== 'fixed' && s.position !== 'absolute') continue;
    const z = parseInt(s.zIndex);
    if (isNaN(z) || z <= 99) continue;
    const c = (el.className && typeof el.className === 'string') ? el.className.toLowerCase() : '';
    if (c.includes('modal') || c.includes('dialog') || c.includes('overlay') || c.includes('popup')) {
      el.style.display = 'none';
      n++;
    }
  }
  return n;
}
"""

LINUXDO_SELECTORS = [
    'button:has-text("使用 LinuxDO 继续")',
    'button:has-text("使用 Linux DO 继续")',
    'button:has-text("使用 Linux Do 登录")',
    'button:has-text("使用 Linux.do 登录")',
    'button:has-text("使用 Linux.do")',
    'button:has-text("使用 LinuxDO")',
    'button:has-text("使用 Linux DO")',
    'button:has-text("使用 Linux Do")',
    'button:has-text("Continue with LinuxDO")',
    'button:has-text("Continue with Linux DO")',
    'button:has-text("Continue with Linux")',
    'button:has-text("LinuxDO")',
    'button:has-text("Linux DO")',
    'button:has-text("Linux Do")',
    'button:has-text("Linux.do")',
    'a:has-text("使用 LinuxDO 继续")',
    'a:has-text("使用 Linux DO")',
    'a:has-text("使用 Linux Do")',
    'a:has-text("使用 Linux.do 登录")',
    'a:has-text("使用 LinuxDo 登录")',
    'a:has-text("使用 LinuxDO 登录")',
    'a:has-text("使用 Linux Do 登录")',
    'a:has-text("使用 Linux.do")',
    'a:has-text("Continue with Linux")',
    'a:has-text("LinuxDO")',
    'a:has-text("Linux DO")',
    'a:has-text("Linux.do")',
    # Formerly bare `text=/regex/` which matched ANY element — including the
    # ark717 #coinLine decorative dead div (no click handler → SSO timeout).
    # Role-scoped has-text for sites that render the CTA as role="button"
    # instead of <button>/<a>. Dead divs can no longer match.
    '[role="button"]:has-text("使用 LinuxDO 继续")',
    '[role="button"]:has-text("使用 Linux DO 继续")',
    '[role="button"]:has-text("使用 LinuxDo 登录")',
    '[role="button"]:has-text("使用 Linux.do 登录")',
    '[role="button"]:has-text("使用 LinuxDO")',
    '[role="button"]:has-text("使用 Linux DO")',
    '[role="button"]:has-text("使用 Linux Do")',
    '[role="button"]:has-text("使用 Linux.do")',
    '[role="button"]:has-text("Continue with LinuxDO")',
    '[role="button"]:has-text("Continue with Linux DO")',
    '[role="button"]:has-text("Continue with Linux")',
    '[role="button"]:has-text("LinuxDO")',
    '[role="button"]:has-text("Linux DO")',
    '[role="button"]:has-text("Linux Do")',
    '[role="button"]:has-text("Linux.do")',
]

# agentrouter.org 站点登录页的 GitHub 入口 CTA(仿 LINUXDO_SELECTORS 写法,
# button/a/role=button has-text 风格,已登录站点通常不再展示登录入口)。
GITHUB_SELECTORS = [
    'button:has-text("使用 GitHub 继续")',
    'button:has-text("使用 GitHub 登录")',
    'button:has-text("使用 GitHub")',
    'button:has-text("通过 GitHub 登录")',
    'button:has-text("GitHub 登录")',
    'button:has-text("Continue with GitHub")',
    'button:has-text("Sign in with GitHub")',
    'button:has-text("Login with GitHub")',
    'button:has-text("GitHub")',
    'a:has-text("使用 GitHub 继续")',
    'a:has-text("使用 GitHub 登录")',
    'a:has-text("使用 GitHub")',
    'a:has-text("通过 GitHub 登录")',
    'a:has-text("GitHub 登录")',
    'a:has-text("Continue with GitHub")',
    'a:has-text("Sign in with GitHub")',
    'a:has-text("Login with GitHub")',
    'a:has-text("GitHub")',
    # 避免匹配 GitHub 徽标/图标或「GitHub 已登录」过窄的裸 has-text 节点;
    # 不用 text=/regex/ 裸文本(死 div 无click handler 会导致 SSO timeout)。
    '[role="button"]:has-text("使用 GitHub 继续")',
    '[role="button"]:has-text("使用 GitHub 登录")',
    '[role="button"]:has-text("使用 GitHub")',
    '[role="button"]:has-text("Continue with GitHub")',
    '[role="button"]:has-text("GitHub")',
]

# GitHub OAuth 授权页「Authorize/Allow/授权/同意」(仿 AUTHORIZE_SELECTORS)。
# Only match explicit authorization verbs on the GitHub authorize page —
# do not click generic 「确认」/「继续」 from other OAuth dialogs.
GITHUB_AUTHORIZE_SELECTORS = [
    'button:has-text("Authorize")',
    'button:has-text("Allow")',
    'button:has-text("授权")',
    'button:has-text("允许")',
    'button:has-text("同意")',
    'button:has-text("Approve")',
    'button:has-text("授权并继续")',
    'a:has-text("Authorize")',
    'a:has-text("Allow")',
    'a:has-text("授权")',
    'a:has-text("同意")',
    '[role="button"]:has-text("Authorize")',
    '[role="button"]:has-text("Allow")',
    '[role="button"]:has-text("授权")',
]

# agentrouter.org 右上角登出(退出登录/登出/Logout/Sign out,button+a)。
# 多账号场景必须先登出落到未登录态,再走下一个账号的 OAuth 才会触发签到。
AGENTROUTER_LOGOUT_SELECTORS = [
    'button:has-text("退出登录")',
    'button:has-text("登出")',
    'button:has-text("Logout")',
    'button:has-text("Sign out")',
    'button:has-text("退出")',
    'a:has-text("退出登录")',
    'a:has-text("登出")',
    'a:has-text("Logout")',
    'a:has-text("Sign out")',
    'a:has-text("退出")',
    '[role="button"]:has-text("退出登录")',
    '[role="button"]:has-text("登出")',
    '[role="button"]:has-text("Logout")',
    '[role="button"]:has-text("Sign out")',
]

# agentrouter 已登录态登出藏在右上角头像下拉里(2026-08-26 inspect 实证):
# 点 [class*=avatar] 后 dropdown 出现,登出项是 [role=menuitem]/li 文本「退出」。
# 用裸「退出」需限定 menuitem/li 容器,避免误点别处。
AGENTROUTER_LOGOUT_MENU_SELECTORS = [
    '[role="menuitem"]:has-text("退出")',
    '[role="menuitem"]:has-text("登出")',
    '[role="menuitem"]:has-text("退出登录")',
    '[role="menuitem"]:has-text("Logout")',
    '[role="menuitem"]:has-text("Sign out")',
    'li:has-text("退出")',
    'li:has-text("登出")',
    'li:has-text("退出登录")',
    'li:has-text("Logout")',
]

# agentrouter.org 签到成功/已签到 文本标记。
AGENTROUTER_SUCCESS_SELECTORS = [
    'text=今日已签到',
    'text=签到成功',
    'text=今日已签',
    'text=已经签到',
    'text=已签到',
    'text=Check in successful',
    'text=checked in today',
]

# tabitoken.com(TaBiAI / New API 系)签到机制同 agentrouter:GitHub OAuth 登录即触发额度,
# 无签到按钮。单账号(仅 GitHub)。登录态靠 new_api_refresh cookie(httpOnly, path=/api/user/auth)
# 持久化;UI 登出菜单「登出」未绑 handler(2026-08-26 inspect 实证:点击不发任何网络请求、
# cookie 不变),故登出靠清该 cookie 或 POST /api/user/auth/logout。已登录态访问 /login 会
# 自动跳 /dashboard/overview(复用 session),所以必须先清 session 再进 /sign-in 真走 OAuth。
# GitHub CTA 文案与 agentrouter 一致(「使用 GitHub 继续」),直接复用 GITHUB_SELECTORS 常量。

AUTHORIZE_SELECTORS = [
    # LinuxDO Connect confirmation page uses「以 @name 的身份授权」on the
    # positive action. Keep this list authorization-specific: do not click
    # generic「确认」or「继续」buttons from other OAuth dialogs.
    'button:has-text("身份授权")',
    'button:has-text("允许")',
    'button:has-text("授权")',
    'button:has-text("同意")',
    'button:has-text("Authorize")',
    'button:has-text("Allow")',
    'button:has-text("Approve")',
    'a:has-text("身份授权")',
    'a:has-text("允许")',
    'a:has-text("授权")',
    'a:has-text("Authorize")',
    'a:has-text("Allow")',
    '[role="button"]:has-text("身份授权")',
    '[role="button"]:has-text("授权")',
]

LOGIN_SELECTORS = [
    # :not(:has-text("退出")) guards substring match — bare has-text("登录")
    # also matches "退出登录" header buttons and would force-click logout,
    # dropping the session mid-SSO. Same for Login/Sign out in EN.
    'button:has-text("登录"):not(:has-text("退出"))',
    'a:has-text("登录"):not(:has-text("退出"))',
    'button:has-text("Login"):not(:has-text("out")):not(:has-text("Out"))',
    'a:has-text("Login"):not(:has-text("out")):not(:has-text("Out"))',
    'button:has-text("Sign in"):not(:has-text("out")):not(:has-text("Out"))',
    'a:has-text("Sign in"):not(:has-text("out")):not(:has-text("Out"))',
    'a:has-text("进入签到")',
    'button:has-text("进入签到")',
]

# Account+password login form selectors (纯账密站 — no OAuth). Unified across
# newapi/Sub2API clones: password box is always input[type=password]; account box
# varies (#email / #username / type=email); submit is 登录/继续. Order = most specific first.
ACCOUNT_FIELD_SELECTORS = [
    "#email",
    "#username",
    "input[type='email']",
    "input[name='email']",
    "input[name='username']",
    "input[placeholder*='邮箱']",
    "input[placeholder*='用户名']",
    "input[placeholder*='手机号']",
]
PASSWORD_FIELD_SELECTORS = [
    "input[type='password']",
    "#password",
    "input[name='password']",
]
LOGIN_SUBMIT_SELECTORS = [
    "button[type='submit']",
    "input[type='submit']",
    'button:has-text("登录"):not(:has-text("退出"))',
    'button:has-text("继续")',
    'a:has-text("登录"):not(:has-text("退出"))',
]

# Terms/privacy only — no blanket ant/el/role checkboxes (those are handled in
# check_terms() with nearby-label filter so we never force-click "remember me").
TERMS_CLICK_SELECTORS = [
    'label:has-text("协议")',
    'label:has-text("同意")',
    'label:has-text("服务条款")',
    'label:has-text("隐私")',
    'label:has-text("我已阅读")',
    'label:has-text("已阅读")',
    'label:has-text("Terms")',
    'label:has-text("Privacy")',
    'text=/我已阅读.*协议/',
    'text=/同意.*协议/',
    'text=/同意.*条款/',
    'text=/I agree/i',
    'text=/I have read/i',
    # Semi Design (e.g. maoyulin login): input is in .semi-checkbox-inner, the
    # text span sits beside it, and closest("[class*='checkbox']") hits the empty
    # inner span first — so hit the wrapper directly by text.
    '.semi-checkbox:has-text("协议")',
    '.semi-checkbox:has-text("同意")',
]

Status = Literal["OK", "ALREADY", "FAIL"]
AdapterKind = Literal["browser", "bohe", "newapi_profile", "arkengine", "agentrouter", "tabitoken", "justwoker", "gorouter", "mzlone", "ultrarouter", "nexa", "abnt", "relayfor", "darkforger", "pool", "sub2api", "xmiaom", "glados", "yunzhi", "ilovecat", "jianzhile", "nailao", "pmcat", "howtofix", "liuguang", "91token", "xiebanle", "switched", "mengmaai"]


@dataclass
class CheckinResult:
    """Metapi-inspired structured check-in result (KISS)."""

    status: Status
    reason: str = ""
    detail: str = ""
    latency_ms: int = 0
    site: str = ""
    adapter: str = "browser"
    marked: bool = False
    # Phase A shadow observability. These fields do not change legacy outcomes.
    provider: str = "legacy_browser"
    stage: str = ""
    action: ActionEvidence | None = None
    confirmation: ConfirmationEvidence | None = None
    identity: IdentityEvidence | None = None
    pre_state: str = ""
    post_state: str = ""
    transition: str = ""
    attribution: str = "legacy_unknown"
    business_status: str = ""
    business_reason: str = ""
    projection_status: str = "not_attempted"
    projection_reason: str = ""
    balance: BalanceEvidence | None = None
    # True → 该站当日未到窗口/暂不处理,写回时保持 daily_tasks=pending,
    # 让后续批次(如 cron 08:10)在窗口内正常重跑,而非误判 done/failed。
    keep_pending: bool = False

    @property
    def ok(self) -> bool:
        return self.status in ("OK", "ALREADY")

    def msg(self) -> str:
        if self.ok:
            return self.status
        if self.reason and self.detail:
            return f"FAIL:{self.reason} ({self.detail})"[:160]
        if self.reason:
            return f"FAIL:{self.reason}"[:160]
        return f"FAIL:{self.detail or 'unknown'}"[:160]


def ok_result(status: Status = "OK", **kw) -> CheckinResult:
    return CheckinResult(status=status, **kw)


def fail_result(reason: str, detail: str = "", **kw) -> CheckinResult:
    return CheckinResult(status="FAIL", reason=reason, detail=detail, **kw)


def pending_result(reason: str, detail: str = "", **kw) -> CheckinResult:
    """业务未到期/窗口未开:FAIL + keep_pending。写回时保持 daily_tasks=pending,
    不标 done(避免误判已签)也不标 failed(避免 cron 不再重试)。"""
    return CheckinResult(status="FAIL", reason=reason, detail=detail, keep_pending=True, **kw)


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
    )


_BUILTIN_SITE_ADAPTERS: list[SiteAdapter] = [
    _A(
        "薄荷公益站",
        "https://up.x666.me/",
        ['button:has-text("开始转动")', 'button:has-text("转动")', "text=开始转动"],
        ['text=今日已签到', 'text=签到成功', 'text=今日已签'],
        kind="bohe",
    ),
    _A(
        "小鸡毛",
        "https://game.ark717.com/",
        ['button:has-text("签到")', '#checkinBtn'],
        ['text=今日已签到', 'text=已签到', 'text=签到成功'],
        kind="arkengine",
    ),
    # --- New-API personal / profile (立即签到 + 已签到/今天 +¥) ---
    _N("HotaruAPI", "https://free.lyclaude.site/console/personal"),
    _N(
        "ai.52ccl.cn",
        "https://52ccl.net/profile",
        prefer_catalog_url=True,
    ),
    _N("muyuan", "https://muyuan.do/console/personal"),
    _N(
        "42",
        "https://api.42x.shop/profile",
        prefer_catalog_url=True,
    ),
    _N("jiuitj", "https://jiuuij.de5.net/console/personal"),
    _N("afsmc", "https://api.afsmc.cn/profile"),
    _N("zmingu", "https://api.zmingu.app/profile"),
    _N(
        "techmob",
        "https://newapi.do.techmob.net/profile",
        prefer_catalog_url=True,
    ),
    _B(
        "0api",
        "https://sub2api.0api.me/custom/activity",
        kind="sub2api",
        prefer_catalog_url=True,
        login_url="https://sub2api.0api.me/login",
    ),
    _N(
        "happycoding",
        "https://happycoding.xyz/profile",
        prefer_catalog_url=True,
    ),
    # nailao(nailao.biz 奶酪公益站)—— 2026-10-29 实证站点改回标准 New API 形态:
    # /sign-in 会话有效时直接跳 /dashboard/overview(refresh cookie 恢复有效),
    # /profile 恢复「每日签到」卡片(立即签到 → POST /api/user/checkin → 已签到
    # disabled + 「今天 +🧀 N」)。回退标准 newapi_profile 通道;2026-10-27 版纯
    # Bearer 专用 nailao_checkin(kind=nailao)保留为后备流程,域名/名称 dispatch
    # 已移除。账密在 签到公益站账密.md。
    _N(
        "nailao",
        "https://nailao.biz/profile",
        prefer_catalog_url=True,
    ),
    # sub2api(sub2api.0api.me Sub2API 站)—— 2026-09-25 接入。
    # 纯账密站(在 签到公益站账密.md 注册),签到位于 /custom/activity 的 iframe 中。
    _B(
        "sub2api",
        "https://sub2api.0api.me/custom/activity",
        kind="sub2api",
        prefer_catalog_url=True,
        login_url="https://sub2api.0api.me/login",
    ),
    # dygyz(dygyz.pmcat.top, PM订阅公益站)—— 2026-09-25 接入。
    # LinuxDo OAuth 登录(复用 9222 共享 profile 的 mango 会话)。
    # 签到入口位于 /dashboard 的「每日签到」卡片,表单 POST /checkin。
    # 走 browser 流程:未签点击「立即签到领流量」按钮,已签显示 .checkin-done / .flash-ok。
    _B(
        "dygyz",
        "https://dygyz.pmcat.top/dashboard",
        signs=[
            'button:has-text("立即签到领流量")',
            'button:has-text("立即签到")',
            'form[action="/checkin"] button',
        ],
        already=[
            '.checkin-done',
            '.flash-ok',
            'text=今日已签',
            'text=今日已签到',
            'text=今天已经签到过了',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        login_url="https://dygyz.pmcat.top/login",
    ),
    # hiyo(free.hiyo.top, Hiyo Free / Codex订阅站)—— 2026-09-12 接入。
    # 签到在 /dashboard 的「每日签到」卡片。支持简繁体中文(ZH-HK)。
    _B(
        "hiyo",
        "https://free.hiyo.top/dashboard",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("立即簽到")',
            'button:text-is("立即签到")',
            'button:text-is("立即簽到")',
        ],
        already=[
            'button:has-text("今日已签到")',
            'button:has-text("今日已簽到")',
            'text=今日已签到',
            'text=今日已簽到',
            'text=已签到',
            'text=已簽到',
            'button:has-text("已签到")',
            'button:has-text("已簽到")',
        ],
        prefer_catalog_url=True,
    ),
    # fengwind(Fengwind API 福利站):首页即签到页(非 New API profile)。
    # 有「签到」按钮(在今日福利卡内,button[data-slot/button] 或带签到文案),
    # 已签判据:「今日已签到」/「签到成功」/「已签到」;带 is_fengwind_site 专属
    # 逻辑(maybe_select_fengwind_validity 选 2 天配额)。已在 DB enabled,补内置定义。
    _B(
        "fengwind",
        "https://api-welfalre.fengwind.com/",
        signs=[
            'button[data-slot="button"]:text-is("签到")',
            'button[data-slot="button"]:has-text("签到"):not(:has-text("登录"))',
            'button:not([role="tab"]):not([data-slot="tabs-trigger"]):text-is("签到")',
            'button:text-is("签到")',
        ],
        already=[
            'text=今日已签到',
            'button[data-slot="button"]:text-is("已签到")',
            'text=已签到',
            'text=签到成功',
        ],
    ),
    _B(
        "林夕",
        "https://k40.shengqainbang.cn/check-in",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")', 'button:has-text("今日签到")'],
    ),
    _B(
        "百倍",
        "https://sub.100xlabs.space/check-in",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")', 'button:has-text("今日签到")'],
        already=['text=今日已签到', 'text=今日已签', 'text=签到成功'],
        use_native_click=True,
    ),
    _N("huaibao", "https://ai.huaibao.top/console/personal"),
    _N("猫", "https://maoyulin.xyz/console/personal"),
    _N("魔方", "https://www.mofas.one/console/personal"),
    _N("glm5.2 公益站", "https://grajsh3017-newapi.hf.space/profile"),
    _N("魔芋", "https://www.moyu.cn/console/personal"),
    _B(
        "windhub",
        "https://windhub.cc/console/personal",
        signs=[
            'button:has-text("签到"):not([disabled])',
            'button.semi-button-primary:has-text("签到")',
            'button:has-text("立即签到")',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
            'text="今日已签到"',
        ],
    ),
    _N("mistral公益站", "https://translate.gzcrtw.com/console/personal"),
    _N("neb公益站", "https://ai.9q.hk/profile"),
    _N("huan", "https://ai.huan666.de/console/personal"),
    _N("ciallo", "https://ioll.pp.ua/profile"),
    _B(
        "咕嘎咕嘎生图站",
        "https://ai.xmiaom.com/dashboard/overview",
        signs=['button:has-text("立即签到")'],
        already=[
            'button:has-text("已签到")',
            'text=今日已签到',
            'text="今日已签到"',
            'text=已签到',
            'text="已签到"',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        login_url="https://ai.xmiaom.com/sign-in",
        kind="xmiaom",
        site_timeout_s=150.0,
    ),
    _B(
        "靴貓公益站",
        "https://api.ilovecat520.me/dashboard/overview",
        signs=[
            "button.cat-pet__cat",
            "button.cat-fortune__drum",
        ],
        already=[
            "text=明天再来摸摸吧",
            "text=今天已经抽过了，明天再来抽一支吧。",
        ],
        prefer_catalog_url=False,
        login_url="https://api.ilovecat520.me/login",
        kind="ilovecat",
    ),
    _N("午夜", "https://api.lyjxka.top/profile"),
    _B(
        "abrdns",
        "https://checkin.new-api.abrdns.com/checkin",
        signs=[
            'button:has-text("签到领取奖励")',
            'button:has-text("签到")',
            'a:has-text("进入签到")',
            'button:has-text("进入签到")',
        ],
        already=['text=今日已签到', 'text="今日已签到"', 'text=签到成功'],
        prefer_catalog_url=True,
    ),
    _B(
        "cross",
        "https://newapi-checkin.keungliang.dpdns.org/",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")', 'button:has-text("使用 Linux Do 登录")'],
    ),
    _B(
        "darkforger",
        "https://welfare.darkforger.com/#/checkin",
        signs=[
            'button:has-text("验证并签到")',
            'button:has-text("确认签到")',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
            'text=今天的探索额度，已到账',
            'text=签到成功',
        ],
        kind="darkforger",
    ),
    _B(
        "pool",
        "https://pool.983698.xyz/",
        signs=[
            'button.primary:has-text("立即签到")',
            'button:has-text("立即签到")',
        ],
        already=[
            'button.primary:has-text("今日已签到")',
            'button:has-text("今日已签到")',
            'text=今日已签到',
            'text=签到成功',
        ],
        kind="pool",
        prefer_catalog_url=True,
    ),
    # xiebanle (Image Studio, xiebanle.xyz): 2026-12-02 接入。自研图像生成 SPA,
    # LinuxDO 登录。签到藏在顶栏「积分 N」(button.nav-pill) 点击后的 .modal 弹层:
    # button.modal-primary「签到领取积分」→ POST /api/checkin (随机 1~20 积分)。
    # 首签实证 +13 (50→63);已签态按钮翻「今日已签到」disabled;重复 POST 幂等
    # (checkedIn:false 不重复发)。专用两步点击流程见 xiebanle_checkin。
    _B(
        "xiebanle",
        "https://xiebanle.xyz/",
        signs=['button.modal-primary:has-text("签到领取积分")'],
        already=[
            'button.modal-primary:has-text("今日已签到")',
            'text=今日已签到',
        ],
        kind="xiebanle",
        prefer_catalog_url=True,
    ),
    # switched (panel.switched.cloud) — 2026-12-02 接入。Filament/Laravel 面板
    # (英文 UI),session 登录复用 9222 profile。签到 = /tokens「Claim today's
    # Cloud Tokens」整页 form POST;已签态按钮消失 + streak「Day N · claimed」
    # + .ph-streak-dot-done。专用流程见 switched_checkin。
    _B(
        "switched",
        "https://panel.switched.cloud/tokens",
        signs=['button:has-text("Claim today")'],
        already=[
            'span.ph-streak-dot-done',
            'text=claimed',
        ],
        kind="switched",
        prefer_catalog_url=True,
    ),
    # velamost (velamost.com) — 2026-12-03 接入。生图中转站(中文 UI,session
    # 登录复用 9222 profile,账号 mango)。签到在 /wallet 页:data-testid=
    # "checkin-do"「签到 +1」→ 每日 +1 积分,满 10 积分自动换 $1 余额。
    # 已签态按钮翻「今日已签到」(签到卡文案「再签 N 天自动换 $1 余额」)。
    # QQ 群签到积分同池。通用 browser 通道即可(中文文案锚点标准)。
    _B(
        "velamost",
        "https://velamost.com/wallet",
        signs=['[data-testid="checkin-do"]', 'button:has-text("签到 +1")'],
        already=[
            'text=今日已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
    ),
    # xingchi (xingchiapi.com 星驰API公益站) — 2026-12-04 接入。自定义 SPA
    # (非 New API:/api/status 空对象,端点族 /api/v1/*),LinuxDO OAuth 登录
    # (localStorage auth_token Bearer JWT,复用 9222 profile 会话)。签到在
    # /dashboard「每日签到」卡片:「签到领 300」→ 每日 +300 额度;已签态按钮
    # 翻「今日已签到」disabled。首签实证 2026-12-04: $3,957.67→$4,257.67
    # (+300 真到账)。通用 browser 通道(中文文案锚点标准)。
    _B(
        "xingchi",
        "https://xingchiapi.com/dashboard",
        signs=['button:has-text("签到领 300")', 'button:has-text("签到领")'],
        already=[
            'text=今日已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
    ),
    _B(
        "guxiaomo",
        "https://api.guxiaomo.site/wallet",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")'],
        # 「每日仅可签到一次」是 DO 站常驻说明文案,未签到页也有,绝不能当已签(同
        # llmroutes/mzlone 的 New-API 注意点)。guxiaomo /profile 实测(2026-09-02):
        # 未签页显示可点的「立即签到」按钮+静态「每日签到可获得随机额度奖励/每日仅可签到
        # 一次」说明,判已只能用「今日已签到/签到成功/立即签到按钮消失」,否则会假 ALREADY
        # 跳过真实签到(2026-08-30 起方变假 ALREADY,当月累计金额一直为 $0)。
        already=['text=今日已签到', 'text=签到成功'],
        prefer_catalog_url=True,
    ),
    # yeelo(YeeMagine):2026-11-19 迁移新站 demo.yeelo.fun(旧 img.yeelo.fun 用户
    # 指定弃用)。改版后签到卡「今日签到/试试手气」双按钮,**已签态文案不变但
    # 按钮 disabled**,无「今天已签到」文本;already 用 :disabled 伪类精确命中
    # disabled 态(文本类 selector 在 enabled 未签态会假 ALREADY,2026-11-19 实证)。
    # prefer_cta_before_auth + pre-scan 带已签态:登录后签到卡恒在,CTA 先命中即
    # 跳过 SSO——不设时 SPA 水合瞬态先渲染的登录视图带 LinuxDO CTA 抢进 SSO
    # (2026-11-19 04:16 实证:点了未绑定 handler 的按钮 → TIMEOUT)。
    _B(
        "yeelo",
        "https://demo.yeelo.fun/admin/user-info",
        signs=[
            'button:has-text("今日签到"):not(:disabled)',
            'button:has-text("签到"):not(:disabled)',
        ],
        already=[
            'button:has-text("今日签到"):disabled',
            'button.ck-go:has-text("今日已签到")',
        ],
        prefer_catalog_url=True,
        prefer_cta_before_auth=True,
    ),
    # minekuai(麦块云 / minekuai.cn)—— 2026-11-19 接入。自研 SPA,签到在
    # /membership「每日签到」卡,按钮 class ck-go:未签「签到 +N 鱼币」enabled,
    # 已签「今日已签到 +N」aria-disabled=true(is_disabled 覆盖 aria-disabled,
    # 实测 True);已签卡 hint「今天已签到，获得 N 鱼币，明天再来」。手机号登录,
    # 共享 9222 已登录。奖励 10 鱼币/天,连续 7 天 +20;同网络名额有限。
    _B(
        "minekuai",
        "https://minekuai.cn/membership",
        signs=[
            'button.ck-go:has-text("签到")',
            'button:has-text("今日签到"):not(:disabled)',
        ],
        already=[
            'button.ck-go:has-text("今日已签到")',
            'text=今天已签到',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
        kind="browser",
    ),
    # gemai(api.gemai.cc, 哈基米API站):New API 系账密登录站,登录卡在 /sign-in
    # (/login 直接 404,2026-08-26 CDP 实测),账号 input[name=username] +
    # password input[name=password]type=password,含 legal 条款 checkbox。绑定
    # 真账密走 _ensure_account_logged_in(login_url override 到 /sign-in),登录后
    # /profile 判定签到态。
    _B(
        "gemai",
        "https://api.gemai.cc/profile",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")', 'button:has-text("今日签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=已签到', 'text=今天已签到'],
        prefer_catalog_url=True,
        login_url="https://api.gemai.cc/sign-in",
    ),
    # helpcoder(helpcoder.cc, 帮帮程序员):New API 系纯账密站,登录卡在 /login
    # (「用户名或邮箱/密码/继续」,无 OAuth)。绑定真账密走 _ensure_account_logged_in
    # (默认派生 /login 即可),登录后 /console/personal 判定签到态。
    _B(
        "helpcoder",
        "https://helpcoder.cc/console/personal",
        signs=['button:has-text("立即签到")', 'button:has-text("签到")', 'button:has-text("今日签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=已签到', 'text=今天已签到'],
        prefer_catalog_url=True,
    ),
    # hcnsec(api.hcnsec.cn, 新疆幻城网安科技公益大模型安全网关)—— 2026-09-24 重构为标准 newapi_profile。
    # 站点已升级为标准 New API(v1.0.0-rc.40-hc2)，/profile 具有「立即签到」按钮。
    # 纯账密站(在 签到公益站账密.md 注册)，登录卡在 /sign-in。废弃易 401 的 signin_api 与旧 /dashboard/overview 路径。
    _N(
        "hcnsec",
        "https://api.hcnsec.cn/profile",
        prefer_catalog_url=True,
        login_url="https://api.hcnsec.cn/sign-in",
    ),
    _N("DGB公益站", "https://freeapi.dgbmc.top/console/personal"),
    _N("chengmo", "https://api.chengmo.cc.cd/profile"),
    _N("rugao", "https://new-api.rugao.me/profile"),
    _N("feixingwawa", "https://newapi.feixingwawa.cn/profile"),
    _N("wududu", "https://wududu.edu.kg/profile"),
    _N("si", "https://si.99442200.xyz/profile", prefer_catalog_url=True),
    _N("yuheng", "https://yuheng.site/profile", prefer_catalog_url=True),
    _N("ssite", "https://aapi.ssite.site/profile"),
    _N("peiee", "https://api.pei.ee/profile"),
    _N("yiming", "https://newapi.yimingtalk.online/profile"),
    _N("maimaidx", "https://newapi.maimaidx.icu/profile"),
    _N("chuanapi", "https://chuanapi.com/profile"),
    _N("orbitix", "https://new.orbitix.site/profile"),
    # tokenrouter(tokenrouter.tech / JUAPI):标准 New API 个人中心;未登录跳 /login,
    # 登录页要求先勾选同意《用户协议》《隐私政策》(用户本人确认,自动流程不代勾)。
    _N(
        "tokenrouter",
        "https://www.tokenrouter.tech/console/personal",
        login_url="https://www.tokenrouter.tech/login",
    ),
    # AI 发财网(ai.facai.cloudns.org):New API fork,签到在 /dashboard「每日签到」
    # 卡片(button「签到」,奖励 $2.00~$10.00)。LinuxDO OAuth 登录,无账密,
    # 复用 9222 LinuxDO 会话,失效时由 LinuxDO SSO 兜底。
    _N("AI 发财网", "https://ai.facai.cloudns.org/dashboard"),
    # HyxAPI(hyxware.com/topup):New API 二改自研 React SPA,签到卡片在钱包
    # 充值页 /topup(section[data-wallet-checkin],GET/POST /api/user/checkin)。
    # button「签到」/已签「今日已签到」,LinuxDO OAuth 登录,无账密,走通用
    # newapi_profile 通道,复用 9222 LinuxDO 会话,失效时由 SSO 兜底。
    _N("HyxAPI", "https://hyxware.com/topup"),
    # AbuAI(www.abuai.chat/console/welfare):New API 二改自研 React SPA,签到在
    # 福利中心「每日签到」卡片(POST /api/user/welfare/checkin)。未签 button
    # 「领取今日签到奖励」,已签「今日已签到」(disabled);sign 钉死精确文案,
    # 同页有抽奖/补签/每周领取按钮,裸「签到」有歧义。LinuxDO OAuth,无账密。
    _N(
        "AbuAI",
        "https://www.abuai.chat/console/welfare",
        signs=['button:text-is("领取今日签到奖励")', 'button:has-text("领取今日签到奖励")'],
        already=['button:text-is("今日已签到")', 'text=签到成功，获得', 'text=今日已签到'],
    ),
    # superqiyu(www.superqiyu.org, 奇遇API):标准 New API 默认前端,/profile
    # 「每日签到」卡片(立即签到/今日已签到),通用选择器即可。LinuxDO OAuth
    # 登录,无账密,复用 9222 LinuxDO 会话,失效时由 SSO 兜底。
    _N("superqiyu", "https://www.superqiyu.org/profile"),
    # ssftt(api.ssftt.vip, 蓝鹰 N站):标准 New API 默认前端,纯账密站
    # (账密在 签到公益站账密.md + staging data/accounts.md),/profile 走通用
    # 「立即签到/今日已签到」判定。login_url 钉死标准登录入口。
    _N(
        "ssftt",
        "https://api.ssftt.vip/profile",
        login_url="https://api.ssftt.vip/login",
    ),
    # mailhub(mailhub.pigeonw.com/wallet):邮箱额度站,POST /wallet/checkin。
    # 同页「兑换」不是签到,选择器钉死 button.primary「立即签到」。
    # 默认 LinuxDO 登录(login_url=/login);已登录页有「退出登录」,不走 SSO。
    _B(
        "mailhub",
        "https://mailhub.pigeonw.com/wallet",
        signs=[
            'button.primary:has-text("立即签到")',
            'button:has-text("立即签到")',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功',
            'text=今天已签',
            'button:has-text("今日已签到")',
        ],
        prefer_catalog_url=True,
        login_url="https://mailhub.pigeonw.com/login",
    ),
    _B(
        "图片公益站",
        "https://wisart.kuaileshifu.com/#/me",
        signs=['button:has-text("签到")', 'text=签到', 'button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text="今日已签"'],
    ),
    _N("ANG", "https://oai.angforever.top/profile"),
    _N("福星", "https://www.fuxingapi.com/console/personal"),
    _N("v-api", "https://v-api.de5.net/profile"),
    _N("hlool", "https://api.hlool.top/profile"),
    _N("7r", "https://penis.7r.fit/console/personal"),
    _B(
        "简直了",
        "https://jianzhile.vip/console/personal",
        signs=['button:has-text("立即签到")'],
        already=[
            'button:has-text("已签到")',
            'text=今日已签到',
            'text="今日已签到"',
            'text=已签到',
            'text="已签到"',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        login_url="https://jianzhile.vip/login",
        kind="jianzhile",
    ),
    _N("无名", "https://welfare.0xpsyche.me/profile"),
    _N("7倍", "https://7x.hk/profile"),
    _N(
        "yoct",
        "https://yoct.cn/profile",
        signs=['button:has-text("立即签到")', '[role="button"]:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
    ),
    # 2026-11-30 改版: /console 自动签到(signin_api)下线,站点换典型 New API
    # fork(v1.0.0-rc.52, checkin_enabled=true),签到入口 /profile「立即签到」。
    # 通用 newapi_profile(会话走 new_api_has_session cookie)。注意:弹「签到
    # 奖励说明」类 AlertDialog 由 handle_post_click_dialogs_if_needed 兜底。
    _N(
        "anyrouter",
        "https://anyrouter.top/profile",
        prefer_catalog_url=True,
    ),
    # agentrouter.org 签到触发机制特殊:必须登出后重新登录一次才触发。
    # 双账号(GitHub + Linux.do OAuth)由专属 agentrouter_checkin 流程处理,
    # 不挂账密凭据(OAuth 登录态在 staging Chrome profile 持久化)。
    _B(
        "agentrouter",
        "https://agentrouter.org/",
        signs=['button:has-text("签到")', 'button:has-text("今日签到")', 'button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签', 'text=已经签到'],
        kind="agentrouter",
    ),
    # tabitoken.com:同 agentrouter,登录即触发额度(无签到按钮/文字),单账号(仅 GitHub)。
    # 专属 tabitoken_checkin 流程(清 session cookie 再 GitHub 登录),不挂账密凭据。
    _B(
        "tabitoken",
        "https://tabitoken.com/",
        signs=['button:has-text("签到")', 'button:has-text("今日签到")', 'button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签', 'text=已经签到'],
        kind="tabitoken",
    ),
    # justwoker(api.justwoker.icu, JustDoWork):同 tabitoken 的 New API 系,
    # 签到机制=GitHub OAuth 登录即触发额度,无签到按钮/确认文字。单账号(仅
    # GitHub OAuth),登录态依赖 cookie;未登录态 / → /sign-in?redirect=%2F,
    # 登录卡有「使用 GitHub 继续」。专属 justwoker_checkin 流程(清 session →
    # /sign-in → GitHub OAuth → 回跳即签到 OK),不挂账密凭据。
    _B(
        "justwoker",
        "https://api.justwoker.icu/",
        signs=['button:has-text("使用 GitHub 继续")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
        kind="justwoker",
    ),
    # gorouter.app(GoRouter, New API 系):同 justwoker/tabitoken 的 GitHub
    # OAuth 登录即触发额度签到,无签到按钮/确认文字。单账号(仅 GitHub OAuth),
    # 登录态依赖 cookie;未登录态 /sign-in?redirect=%2Fdashboard%2Foverview,
    # 登录卡有「使用 GitHub 继续」。专属 gorouter_checkin 流程(清 session →
    # /sign-in → GitHub OAuth → 回跳即签到 OK),不挂账密凭据。
    _B(
        "gorouter",
        "https://gorouter.app/",
        signs=['button:has-text("使用 GitHub 继续")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
        kind="gorouter",
    ),
    # mzlone.top(AIMZ / New API 系):**GitHub 登录 + 正常 newapi 签到 两步**。
    # 与 gorouter/justwoker 不同——登录不算签,登录后 /profile 还有真「立即签到」
    # 按钮(「每日签到/每日签到可获得随机额度奖励」)。专属 mzlone_checkin 流程:
    # /sign-in → GitHub OAuth 登录 → 落 /profile → 点「立即签到」→ 签到成功。
    _B(
        "mzlone",
        "https://mzlone.top/profile",
        signs=['button:has-text("立即签到")', 'button:has-text("每日签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签', 'text=已签到'],
        prefer_catalog_url=True,
        kind="mzlone",
    ),
    _N("cngov", "https://cngov.cc.cd/profile"),
    _N("快跑", "https://kuaipao.ai/console/personal"),
    _N("amnew", "https://api.amnew.dpdns.org/console/personal"),
    _N("CHY", "https://chybenzun.top/profile"),
    _B(
        "chybenzun VPN",
        "https://dy.chybenzun.top/",
        signs=['button:has-text("签到")', 'button:has-text("Check-in")'],
    ),
    _B(
        "nodeseek",
        "https://www.nodeseek.com/board",
        signs=['button:has-text("试试手气")', '[role="button"]:has-text("试试手气")'],
        already=['text=今日签到获得', 'text=今日已签到', 'text=今日已签'],
    ),
    _B(
        "lucky0625 fuli",
        "https://fuli.lucky0625.qzz.io/",
        # 福利小站:真 CTA 是「摘一片四叶草 · 签到」(<button> 带签到 reward),
        # 已签后变成 disabled 「今天的叶子已经摘过啦」。
        # 注意:「已摘完」与「签到成功」不能作为 already 选择器，因为页面下方限量活动显示「已摘完」，
        # 且翻牌说明文字含「签到成功后才能翻牌」，会导致未签到时被误判为 ALREADY。
        signs=['button:has-text("摘一片四叶草")', 'button:has-text("摘一片四叶草 · 签到")'],
        already=['text=今天的叶子已经摘过啦', 'button:has-text("今天的叶子已经摘过啦")',
                 'text=每日签到 · 今日已签到', 'text=今日已签到', 'text=今日已签'],
    ),
    _B(
        "mulink",
        "https://demo.dev2.mulink.top/next?app=wallet",
        signs=[
            'button:has-text("立即打卡")',
            'button:has-text("打卡")',
            'button:has-text("立即签到")',
            'button:has-text("签到")',
        ],
        already=[
            'text=今日已打卡',
            'text=今天已打卡',
            'text=今日已签到',
            'text=签到成功',
            'text=今日已签',
            'button:has-text("今日已打卡")',
            'button:has-text("已打卡")',
            'button:has-text("已签到")',
        ],
        prefer_cta_before_auth=True,
    ),
    _B(
        "wxiai",
        "https://api.wxiai.com/workspace",
        signs=['button:has-text("立即签到")', '[role="button"]:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
        ready_rounds=30,
        prefer_cta_before_auth=True,
        use_native_click=True,
        use_overlay_zapper=False,
    ),
    # llmpm(api.llm.pm): 2026-11-01 站方下线旧 /checkin 路由(整页 404 → dead_url),
    # 签到卡片回到标准 /profile(9222 会话实测有「每日签到」+「立即签到」)。
    _B(
        "llmpm",
        "https://api.llm.pm/profile",
        signs=['button:has-text("立即签到")', '[role="button"]:has-text("立即签到")'],
        already=[
            'text=今日已签到',
            'text=签到成功',
            'text=今日已签',
            'button:has-text("已签到")',
            'button:has-text("今日已签到")',
        ],
        ready_rounds=30,
        prefer_cta_before_auth=True,
    ),
    # pmcat(plan.pmcat.top,PM-Plan): 自研 SPA,签到带滑块拼接验证码;
    # pmcat_checkin 走 /api/me + /api/captcha/challenge + /api/checkin。
    _B(
        "pmcat",
        "https://plan.pmcat.top/#/",
        signs=list(PMCAT_CTA_SELECTORS),
        already=list(PMCAT_DONE_SELECTORS),
        ready_rounds=30,
        kind="pmcat",
    ),
    # liuguang (liuguang.ai → llmlux.com, 流光集 / LLMlux): Next.js SPA, 签到藏在
    # banner「更多功能」→「每日签到」浮层, claim 需过自研拼图滑块。2026-11-27
    # 品牌迁移: 旧域会话失效, catalog URL 切新域(运行时仍有旧域 401 fallback)。
    # liuguang_checkin 走 GET /api/account/checkin → POST /api/security/captcha
    # (+ /slide) → POST checkin。
    _B(
        "liuguang",
        "https://llmlux.com/chat?view=assets",
        signs=['button:has-text("签到领取")'],
        already=['text=今日已签到', 'text=签到成功'],
        ready_rounds=15,
        prefer_catalog_url=True,
        login_url="https://llmlux.com/login",
        kind="liuguang",
    ),
    # 47 wraps the real check-in in an iframe at /47/checkin/; the wrapper page
    # (/custom/daily-checkin) only renders the sidebar nav, so _B must target the
    # iframe URL directly to see the real 立即签到 button + 今日已签到 confirm.
    _B(
        "47",
        "https://47.47-gpt.com/47/checkin/",
        signs=['button:has-text("立即签到")', '[role="button"]:has-text("立即签到")'],
        already=[
            'text=今日已签到',
            'text=今日签到已完成',
            'text=签到成功',
        ],
        ready_rounds=25,
        prefer_catalog_url=True,
    ),
    _B(
        "mlgb7",
        "https://image.mlgb7.com/account",
        signs=['button:has-text("今日签到")', 'button:has-text("签到")', 'button:has-text("立即签到")'],
        already=['text=已签到', 'text=今日已签到', 'text=签到成功', 'text=今日已签'],
        prefer_catalog_url=True,
    ),
    _B(
        "604020",
        "https://search.604020.xyz/",
        feature_unavailable_reason="loaded Searchix dashboard has no check-in feature",
    ),
    # ddcat 改版后主按钮在侧栏加油站「立即领取」(button.app-workspace-sidebar-checkin-claim)
    # 接口通过 POST /api/wallet/checkin 签到，支持 signin_api 与 UI 双通道。
    _B(
        "ddcat",
        "https://ddcat.pronhubcn.com/wallet",
        signin_api="/api/wallet/checkin",
        signs=[
            'button.app-workspace-sidebar-checkin-claim',
            'button:has-text("立即领取")',
            'button:has-text("签到 +0.5")',
            'button:has-text("签到")',
        ],
        already=[
            'text=今天已经签到过了',
            'text=今日已签到',
            'text=已签到',
            'text=签到成功',
            'button:has-text("已签到")',
        ],
        use_native_click=True,
    ),
    _B(
        "pipiwangcom",
        "https://img.pipiwangcom.com/",
        signs=[
            'button:has-text("签到")',
            'button:has-text("立即签到")',
            'button:has-text("今日签到")',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功',
            'text=今日已签',
            'button:has-text("已签到")',
        ],
        # LinuxDO-OAuth 站：顶栏恒常的「签到 +10 / 签到」按钮在登录态逸出时也会出现在
        # 未登录页。prefer_cta_before_auth 会在 SSO 前提前命中该按钮而跳过登录，
        # 会话过期即报 auth_required。必须走默认流程：未登录 → LinuxDO SSO 先行。
    ),
    _B(
        "pigeonw",
        "https://sub2.pigeonw.com/dashboard",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("今日签到")',
            'button:has-text("签到")',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功',
            'text=今日已签',
            'button:has-text("已签到")',
            'button:has-text("今日已签到")',
        ],
        prefer_cta_before_auth=True,
        use_overlay_zapper=True,
    ),
    _A(
        "老魔",
        "https://api.2020111.xyz/profile",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("签到领取奖励")',
            'button:has-text("今日签到")',
            'button:has-text("签到"):not(:has-text("每日签到"))',
            'button:has-text("签到")',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功',
            'button:has-text("已签到")',
            'button:has-text("今日已签到")',
        ],
    ),
    _B(
        "arkengine",
        "https://game.arkengine.me/activities/checkin",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("今日签到")',
            'button:has-text("签到")',
        ],
        already=[
            'text=今日已签到',
            'text=已签到',
            'text=签到成功',
            'button:has-text("已签到")',
        ],
    ),
    _B(
        "arkengine 大转盘",
        "https://game.arkengine.me/activities/wheel",
        signs=[
            'button:has-text("转一次")',
            'button:has-text("次机会")',
        ],
        already=[
            'text=今日次数已用完',
            'text=0次机会',
            'button:has-text("0次机会")',
            'text=明日再来',
            'text=保底进度',
        ],
    ),
    # glados(glados.rocks/console/checkin, GLaDOS 控制台每日签到)—— 2026-09-30 接入。
    # 复用 9222 共享 profile 的 gld:sess 会话，走专属 glados_checkin 流程。
    # 2026-11-06 前端改版: 签到按钮从 button.checkin-cute-btn 变为 button.ckb
    # (完成态 ckb.is-done, 文案 "Checkin"/"Checkin! Got N Points"), 新旧选择器双兼容。
    _B(
        "glados",
        "https://glados.rocks/console/checkin",
        signs=[
            'button.ckb:not(.is-done)',
            'button.checkin-cute-btn:not(.is-done)',
            'button.ckb:has-text("Checkin")',
            'button.checkin-cute-btn:has-text("签到")',
            'button.checkin-cute-btn:has-text("Checkin")',
        ],
        already=[
            'button.ckb.is-done',
            'button.checkin-cute-btn.is-done',
            'text=Checkin! Got',
            'text=Return tomorrow',
            'text=Please Try Tomorrow',
        ],
        prefer_catalog_url=True,
        login_url="https://glados.rocks/login",
        kind="glados",
    ),
    # yunzhi(yunzhi.play.cn 云智手机「今日登录福利」赠 2 天云机空间权益)—— 2026-10-01 接入。
    # 纯 RPC 流程(2026-10-01 抓包逆向):页面内 fetch 调 yunzhi.new-gm.cn API,
    # HMAC-SHA256 头签名 + MD5 体签名;复用 9222 profile 的 cloud_phone_token 登录态。
    _B(
        "yunzhi",
        "https://yunzhi.play.cn/ai/?channel_code=00000042",
        signs=[
            'text=开心收下',
            'text=立即领取',
        ],
        already=[
            'text=今日已领取',
            'text=明天再来',
        ],
        prefer_catalog_url=True,
        login_url="https://yunzhi.play.cn/ai/#/login",
        kind="yunzhi",
    ),
    # yunzhi_win(云智手机账号2: 台式机账号)—— 2026-10-03 接入,2026-12-05 改造
    # 为 win 9222 会话模式(dispatch site_nodes 指派 win)。与主条目同构,
    # 登录态在 home-win 9222 会话 localStorage;win 侧无独立凭据文件,
    # yunzhi_checkin 自动回落 localStorage 轮询。Mac 不跑本条避免双跑。
    _B(
        "yunzhi_win",
        "https://yunzhi.play.cn/ai/?channel_code=00000042",
        signs=[
            'text=开心收下',
            'text=立即领取',
        ],
        already=[
            'text=今日已领取',
            'text=明天再来',
        ],
        prefer_catalog_url=True,
        login_url="https://yunzhi.play.cn/ai/#/login",
        kind="yunzhi",
    ),
    # huaweicloud(developer.huaweicloud.com/grow, 华为云开发者成长中心每日签到)—— 2026-10-09 接入。
    _B(
        "huaweicloud",
        "https://developer.huaweicloud.com/grow",
        signs=[
            'button:has-text("立即签到")',
            '.user-message-view-userValue-item button:has-text("立即签到")',
            '.user-message-view-userValue-item button',
        ],
        already=[
            '.user-message-view-userValue-item-button:has-text("已签到")',
            '.user-message-view-userValue-item-button',
            'text=今日已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        login_url="https://developer.huaweicloud.com/grow",
        feature_unavailable_reason=(
            "platform migration: old platform offline 2026-11-20..11-23, new portal opens 11-23"
        ),
        kind="browser",
    ),
    _B(
        "emrank",
        "https://emrank.tech/account",
        signs=[
            'button:has-text("签到领取")',
            '#check-ins button:has-text("签到领取")',
            'button:has-text("立即签到")',
        ],
        already=[
            'button:has-text("今日已签到")',
            '#check-ins button:has-text("今日已签到")',
            'text=今日已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        kind="browser",
    ),
    # 404api 改版(2026-10-28 实证):URL 带 #checkin hash 直接激活「签到与账本」
    # tab;概览页新增的裸「签到」按钮只是导航快捷键(点击仅跳 hash,不触发
    # checkin POST),故 sign/already 选择器全部限定在 .card:has-text("每日签到")
    # 卡片内,禁止裸 button:text-is("签到") 兜底命中导航键。
    _B(
        "404api",
        "https://wb.404-found.uk/hb/me#checkin",
        signs=[
            '.card:has-text("每日签到") button:text-is("签到")',
        ],
        already=[
            '.card:has-text("每日签到") button:has-text("今天已签到")',
            'text=今天已签到',
            'text=今天已经签过',
            'text=签到成功',
            'text=今天已经签过了',
        ],
        prefer_catalog_url=True,
        kind="browser",
    ),
    _B(
        "leileihog",
        "https://fapi.leileihog.top/lottery",
        signs=[
            'button.lottery-board-center:not([disabled])',
            'button.lottery-board-center',
            'button:has-text("点击抽奖")',
            'button:has-text("抽奖")',
        ],
        already=[
            'button.lottery-board-center[disabled]',
            'button:has-text("今日已抽")',
            'text=今日已抽',
            'text=今日抽奖次数已用完',
            'text=剩余抽奖次数: 0',
            'text=抽奖成功',
        ],
        prefer_catalog_url=True,
        login_url="https://fapi.leileihog.top/sign-in",
        kind="browser",
    ),
    _B(
        "yunxii",
        "https://yunxii.org/account",
        signs=[
            'button:has-text("正常签到"):not([disabled])',
            'button:has-text("正常签到")',
        ],
        already=[
            'button[disabled]:has-text("正常签到")',
            'text=今日已签',
            'text=签到成功',
        ],
        kind="browser",
    ),
    # azurekiln(newapi.azurekiln.cn, AzureKilnAPI):标准 New API 默认前端,
    # LinuxDO OAuth 站(checkin_enabled=true/linuxdo_oauth=true),通用接法。
    # 2026-12-03 迁移: 签到卡 /profile → /wallet(/profile 只剩设置,CDP 取证)。
    _N("azurekiln", "https://newapi.azurekiln.cn/wallet", prefer_catalog_url=True),
    # 灵境公益站(6661886.xyz)—— 2026-10-28 接入。标准 New API v1.0.0-rc.47,
    # LinuxDO OAuth 登录(共享 9222 profile),签到 /profile「立即签到」+ 确认门,
    # 奖励 $1/天,无 Turnstile。通用 newapi_profile 通道。
    _N("lingjing", "https://6661886.xyz/profile", prefer_catalog_url=True),
    # 墨华Mo(api.mohuaai.cn)—— 2026-10-29 接入。标准 New API v1.0.0-rc.47,
    # LinuxDO OAuth 登录(共享 9222 profile),签到 /profile「立即签到」+ 确认门,
    # 无 Turnstile。通用 newapi_profile 通道。
    _N("mohua", "https://api.mohuaai.cn/profile", prefer_catalog_url=True),
    # New API(ai.akmusi.online)—— 2026-10-29 接入。标准 New API v1.0.0-rc.47,
    # LinuxDO OAuth 登录(共享 9222 profile),签到 /profile「立即签到」+ 确认门,
    # 无 Turnstile。通用 newapi_profile 通道。
    _N("akmusi", "https://ai.akmusi.online/profile", prefer_catalog_url=True),
    # pigeonw-cf(cloudflare.pigeonw.com / 白鸽打码平台)—— 2026-10-30 接入。
    # 自研 Vue 3 SPA + 纯 LinuxDO OAuth;签到 /#/dashboard「签到领取」,浏览器内
    # 先跑 PoW 再落账。保留在 builtin,避免 sites.yaml 读不到时静默丢站。
    _B(
        "pigeonw-cf",
        "https://cloudflare.pigeonw.com/#/dashboard",
        signs=['button.btn-primary:has-text("签到领取")', 'button:has-text("签到领取")'],
        already=['text=今日已签到', 'text=今日已领取'],
        ready_rounds=20,
        prefer_catalog_url=True,
        kind="browser",
    ),
    # loxo(loxo.cc / lOXO AI API 网关)—— 2026-10-30 接入。Vite 构建的 Vue 3 SPA +
    # 纯 LinuxDO OAuth;两态锁 data-testid,中英文 UI 都能识别。
    _B(
        "loxo",
        "https://loxo.cc/check-in",
        signs=['button[data-testid="check-in-button"]'],
        already=['[data-testid="check-in-today-done"]'],
        ready_rounds=20,
        prefer_catalog_url=True,
        kind="browser",
    ),
    # xkrelay(深空 API / xkrelay.com)—— 2026-11-04 接入。原 QQ 群内签到被站方关闭,
    # 迁到站内 /qq-checkin(New API 定制分支,checkin_enabled=false,QQ 奖励模块)。
    # 保留在 builtin,避免 sites.yaml 读不到时静默丢站。
    _B(
        "xkrelay",
        "https://xkrelay.com/qq-checkin",
        signs=[
            'button[data-slot="button"]:text-is("今日签到")',
            'button:has-text("今日签到")',
        ],
        already=['button:has-text("今日已签到")', 'text=今日已签到'],
        ready_rounds=20,
        prefer_catalog_url=True,
        kind="browser",
    ),
    # 3sbqs(api.3sbqs.xyz)—— 2026-11-04 接入。标准 New API,
    # LinuxDO OAuth 登录,签到 /profile「立即签到」+ 确认门。通用 newapi_profile 通道。
    _N("3sbqs", "https://api.3sbqs.xyz/profile", prefer_catalog_url=True),
    # 伏枥(dash.free-ai.de5.net)—— 2026-11-05 接入。标准 New API,
    # LinuxDO OAuth 登录,签到 /profile「立即签到」+ 确认门。通用 newapi_profile 通道。
    _N("伏枥", "https://dash.free-ai.de5.net/profile", prefer_catalog_url=True),
    # newcodex(cdn.newcodex.cn)—— 2026-11-06 接入。标准 New API,
    # LinuxDO OAuth 登录,签到 /profile「立即签到」+ 确认门。通用 newapi_profile 通道。
    _N("newcodex", "https://cdn.newcodex.cn/profile", prefer_catalog_url=True),
    # laisiai(laisiai.tw.cpolar.io)—— 2026-11-07 接入。标准 New API 账密站
    # (linuxdo_oauth=false),不登记账密、不登录,签到 /profile「立即签到」+ 确认门。
    # 通用 newapi_profile 通道。
    _N("laisiai", "https://laisiai.tw.cpolar.io/profile", prefer_catalog_url=True),
    # hyper(ai.hyper.nyc.mn)—— 2026-11-07 接入。标准 New API 纯 GitHub OAuth 站
    # (linuxdo_oauth=false),不登记账密、不登录,签到 /profile「立即签到」+ 确认门。
    # 通用通道无 GitHub SSO 兜底,会话失效 FAIL:auth_required 需人工补登。
    _N("hyper", "https://ai.hyper.nyc.mn/profile", prefer_catalog_url=True),
    # qulink(qulink.cyou / 链享趣)—— 2026-11-07 接入。自研 Vite+React SPA,
    # /api/status checkin_enabled=false,签到在 /points/check-in,两态锁按钮
    # button.qpc-claim(已签 disabled + 文案「今日已签到」/「已领取，明天再来」)。
    # 加载中同是 disabled,already 不带裸 disabled 选择器(同 zerocat 假 ALREADY 坑)。
    _B(
        "qulink",
        "https://qulink.cyou/points/check-in",
        signs=[
            'button.qpc-claim:not([disabled])',
            'button:has-text("签到领 10 积分")',
        ],
        already=[
            'button:text-is("今日已签到")',
            'text=已领取，明天再来',
            'text=签到成功，10 积分已到账',
        ],
        prefer_catalog_url=True,
    ),
    # qingniaocoding(青鸟 qingniaocoding.space)—— 2026-11-09 接入。标准
    # New API(version=v1.2.1,checkin_enabled=true,linuxdo_oauth=true,
    # github_oauth=false,turnstile_check=false),签到入口 /wallet,
    # 通用 newapi_profile 通道,不登记账密、不登录。
    _N("qingniaocoding", "https://qingniaocoding.space/wallet", prefer_catalog_url=True),
    # apikey.casa(apikey.casa)—— 2026-11-10 接入,2026-11-13 站点改版重适配。
    # 旧版标准 New API(/profile)已下线,新版自研 SPA(axios baseURL /api/v1),
    # 签到页 /redeem:GET/POST /api/v1/redeem/checkin,button 未签「立即签到」/
    # 已签「今日已签到」/reward<=0「签到暂未开启」。加载中按钮也是「立即签到」
    # 且 disabled,signs 带 :not([disabled])(同 qulink 假点击坑)。
    # LinuxDO OAuth 站,不登记账密、不登录,会话失效需人工在 9222 补登。
    _B(
        "apikey.casa",
        "https://apikey.casa/redeem",
        signs=[
            'button:has-text("立即签到"):not([disabled])',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
        ],
        prefer_catalog_url=True,
    ),
    # apikey.casa-2(apikey.casa 第二账号)—— 2026-11-13 接入,仅 Windows 节点
    # (dispatch site_nodes 指派 win)。与主条目同构,登录态在 home-win 9222
    # 会话;Mac 不登记任务行避免双跑,不投影 Obsidian(用户决策)。
    _B(
        "apikey.casa-2",
        "https://apikey.casa/redeem",
        signs=[
            'button:has-text("立即签到"):not([disabled])',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
        ],
        prefer_catalog_url=True,
    ),
    # teleai(TeleAgent 星辰超级智能体 agent.teleai.com.cn/teleagent)——
    # 2026-11-12 接入。中国电信自研 SPA(opencowork),非 New API、无
    # LinuxDO OAuth,登录态走共享 9222 会话。左侧栏底部「积分福利社」
    # 「每日可领100积分」button「立即领取」→ GET /superCowork/sapi/
    # user/portal/companyStore/checkTask?type=daily_login,已领后显示
    # 「已领 N 天累计X积分」。无 turnstile。
    _B(
        "teleai",
        "https://agent.teleai.com.cn/teleagent",
        signs=['button:has-text("立即领取")'],
        already=[
            'text=今日已领',
            'text=已领取，明天再来',
            'text=今日已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
    ),
    # ajimage(image.a-j.app, Aj生图)—— 2026-11-12 接入。自研 TanStack
    # Start SPA,非 New API(/api/status 返回 HTML)。LinuxDO OAuth,登录态
    # 走共享 9222 会话。签到页 /checkin:button「立即签到 +10 积分」→
    # POST /api/user/check-in {turnstile_token},成功弹窗「签到成功 +10」。
    # 当前未启用 Turnstile(无 widget/iframe)。已签判据只认「今日已签到」:
    # 日历图例含「● 已签到」,泛化 已签到 会首屏假 ALREADY。
    _B(
        "ajimage",
        "https://image.a-j.app/checkin",
        signs=[
            'button:has-text("立即签到")',
            'button:text-is("立即签到")',
            'text=立即签到',
        ],
        already=[
            'text=今日已签到',
            'button:has-text("今日已签到")',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
    ),
    # 91token(91token.com)—— 2026-11-13 接入,2026-11-27 起专用通道。标准
    # New API(v1.0.0-rc.40)二开 fork,LinuxDO/GitHub OAuth 登录,但签到
    # /profile「立即签到」先弹自研拼图安全验证(React Aria .slider__thumb),
    # 通用 newapi_profile 通道只能停在滑块弹窗(11-27 晨批 FAIL:no_confirm)。
    # 走 _91token_checkin:页内 IoU 求解 + CDP 真拖 thumb 释放自动 verify。
    _B(
        "91token",
        "https://91token.com/profile",
        signs=['button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=已签到'],
        prefer_catalog_url=True,
        kind="91token",
    ),
    # iodevo(api.iodevo.com)—— 2026-11-16 接入。标准 New API(v1.0.0-rc.49),
    # LinuxDO OAuth 登录,签到入口 /profile。通用 newapi_profile 通道。
    _N("iodevo", "https://api.iodevo.com/profile", prefer_catalog_url=True),
    # arcane(api.arcane-cloud.cn / ArcaneAI 签到站)—— 2026-12-05 重接入(原
    # ai.arcane-cloud.cn New API /profile 条目 11-30 已删,名字沿用)。
    # /custom/a0035d1c1431ce74 主页 iframe 内嵌 ckeckin.api.arcane-cloud.cn
    # 签到页,按钮 id checkinButton「立即签到」,已签翻「今日已签到」disabled。
    # 复用泛化 sub2api 通道(iframe_url_hint + iframe_btn_id 参数化)。
    _B(
        "arcane",
        "https://api.arcane-cloud.cn/custom/a0035d1c1431ce74",
        signs=['#checkinButton', 'button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功'],
        prefer_catalog_url=True,
        iframe_url_hint="ckeckin",
        iframe_btn_id="checkinButton",
        kind="sub2api",
    ),
    # xuehua(api.209422.xyz / 雪花公益)—— 2026-11-23 接入。标准 New API(v1.0.0-rc.51,
    # checkin_enabled=true, turnstile_check=true 仅登录侧),9222 已登录 mangoqwq,
    # 签到入口 /profile。通用 newapi_profile 通道。
    _N("xuehua", "https://api.209422.xyz/profile", prefer_catalog_url=True),
    # xuehua-2 —— 2026-11-27 删除(站方换库 @mangoqqq 无账号需邀请码注册,用户弃用)。
    # birdman(birdman.ipv64.de / 社会你鸟人)—— 2026-11-27 接入。标准 New API
    # v1.0.0-rc.51, linuxdo_oauth=true,签到入口 /profile。通用 newapi_profile。
    _N("birdman", "https://birdman.ipv64.de/profile", prefer_catalog_url=True),
    # igrok(igrok.lvyrix.com / iGrok)—— 2026-11-30 接入。标准 New API fork
    # (fork-17b5bafb1e7e, checkin_enabled=true, linuxdo_oauth=true),
    # 签到入口 /profile。通用 newapi_profile(会话走 new_api_has_session cookie)。
    _N("igrok", "https://igrok.lvyrix.com/profile", prefer_catalog_url=True),
    # 209422(雪花公益, api.209422.xyz)—— 2026-12-01 接入,win 节点专属
    # (第二 LinuxDO 账号登录在 win 9222 Chrome,站点只注册进 win DB)。
    # 标准 New API(checkin_enabled=true),签到入口 /profile「立即签到」。
    # 通用 newapi_profile(会话走 cookie)。
    _N("209422", "https://api.209422.xyz/profile", prefer_catalog_url=True),
    # gy(工艺站, gy.linuxdo.si)—— 2026-12-01 接入,mac 节点(9222 已登录
    # @mangoqwq)。标准 New API(checkin_enabled=true),签到入口 /profile。
    # 通用 newapi_profile(会话走 cookie)。
    _N("gy", "https://gy.linuxdo.si/profile", prefer_catalog_url=True),
    # api456(可萌中转站, api456.me)—— 2026-12-01 接入,mac 节点(9222 已登录
    # @mangoqwq)。New API 变体(refresh-token 流:Bearer 由页面自取,UI 点击
    # 无需感知),签到入口 /profile。通用 newapi_profile。
    _N("api456", "https://api456.me/profile", prefer_catalog_url=True),
    # supxh(Sean AI / 肖恩AI, free.supxh.xin)—— 2026-12-01 接入,mac 节点
    # (9222 已登录 @mangoqwq)。自定义 Next.js 站(非 New API):签到端点
    # POST /api/user/signin(cookie 会话),signin_api 通道主路径 + CTA 兜底。
    _B("supxh", "https://free.supxh.xin/dashboard",
       signs=['button:has-text("每日签到领额度")', 'button:has-text("签到")'],
       already=['text=今日已签到', 'text=已签到', 'button:has-text("已签到")'],
       signin_api="/api/user/signin"),
    # runtoken(www.runtoken.ai / RunToken 焕新版)—— 2026-11-29 接入。New API 二开
    # fork(checkin_enabled=true, linuxdo_oauth=true, turnstile_check=true 仅登录侧),
    # 签到入口 /wallet#daily-checkin「立即签到」→ POST /api/user/checkin(Bearer)。
    # 9222 已登录 mango(uid=4816),已签文案「已签到今天 +$X」;已签按钮翻 disabled。
    _B(
        "runtoken",
        "https://www.runtoken.ai/wallet#daily-checkin",
        # :not([disabled]) 与 apikey.casa/qulink 先例对齐（2026-11-30 review F7）：
        # 已签态按钮 disabled 仍带「立即签到」文案时不误点。
        signs=['button:has-text("立即签到"):not([disabled])'],
        already=['button:has-text("已签到")', 'text=已签到'],
        prefer_catalog_url=True,
    ),
    # 717333(717333.xyz / Cortex AI 创作工作台)—— 2026-11-27 接入。自研 SPA
    # 非 New API,LinuxDO Connect 登录,签到入口 /#/account,button「签到」
    # → POST /api/auth/me/check-in(+50 次/天);已签翻「已签到」disabled。
    _B(
        "717333",
        "https://717333.xyz/#/account",
        signs=['button:has-text("签到")'],
        already=['button:has-text("已签到")', 'text=已签到'],
        prefer_catalog_url=True,
    ),
    # chatflowsai(ai.chatflowsai.com / ChatflowsAI, Sub2API 产品系)—— 2026-11-24 接入。
    # /custom/daily-checkin 主页 iframe 内嵌同源 /checkin/ 签到页(带 user_id+JWT token),
    # 与 sub2api.0api.me 同构但 iframe 特征与按钮 id 不同:泛化 sub2api_checkin,
    # iframe_url_hint=/checkin/ + iframe_btn_id=btn。9222 已登录 mango(uid=3648),
    # LinuxDO OAuth 登录,不登记账密。已签文案「已领取，等待下次 12:00」,
    # 奖励 50 额度/轮(北京 12:00 重置,非零点)。
    _B(
        "chatflowsai",
        "https://ai.chatflowsai.com/custom/daily-checkin",
        signs=['#btn', 'button:has-text("签到领取")'],
        already=['text=已领取', 'text=本轮已签到', 'text=今天已经签到过了', 'text=签到成功'],
        prefer_catalog_url=True,
        iframe_url_hint="/checkin/",
        iframe_btn_id="btn",
        kind="sub2api",
    ),
    # teleapi-pool(ai01.teleapi.top/ipcheck/pool)—— 2026-11-16 接入。单独三方
    # 页面(蹬蹬堂订阅共享池·虾蹬验真,非 New API),LinuxDO 登录,不登记账密。
    # 签到按键「签到 +5 虾仁」,按用户要求仅匹配该按钮点击,不测真机签到。
    _B(
        "teleapi-pool",
        "https://ai01.teleapi.top/ipcheck/pool",
        signs=['button:has-text("签到 +5 虾仁")'],
        already=["text=今日已签到", "text=已签到"],
        prefer_catalog_url=True,
    ),
    # howtofix(howtofix.id)—— 2026-11-14 接入。New API 外壳但网页签到被服务端
    # 禁用(CLI only),专用 howtofix_checkin:POST api.howtofix.id/v1/cli/checkin
    # (Bearer sk- key + hwid 设备头),浏览器上下文 fetch 过 CF 1010。sk- key 在
    # accounts 文件第二行;英文 UI 无通用中文选择器。
    _B(
        "howtofix",
        "https://howtofix.id/profile",
        signs=[
            'button:has-text("Check in now")',
            'button:has-text("Check-in now")',
        ],
        already=[
            'button:has-text("Checked in")',
            'text=Check-in successful',
        ],
        prefer_catalog_url=True,
        kind="howtofix",
    ),
    # freeapi(露娜 / freeapi.site)—— 2026-11-17 接入。自研 Vue 3 SPA,
    # 非 New API(/api/status 404;业务 API 走 /api/v1/*,签到接口
    # GET/POST /api/v1/user/checkin 需 Authorization)。前端自带 token 调接口,
    # runner 只点 DOM 按钮 → 通用 browser 通道。文案:立即签到/今日已签到,
    # 已签态按钮消失换成 span,故 already 必须命中「今日已签到」。
    _B(
        "freeapi",
        "https://freeapi.site/checkin",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("签到"):not(:has-text("签到中")):not(:has-text("累计签到")):not(:has-text("今日已签到"))',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功，获得',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
        kind="browser",
    ),
    # doleapi(DoleAPI 模拟 Token 市场 / doleapi.cc.cd:20321)—— 2026-11-17 接入。
    # 自研 SPA,非 New API(/api/status 404);LinuxDO OAuth 登录,共享 9222
    # 会话已登录(localStorage doleapi_token,Bearer 实测 account 非空)。
    # 签到为 /market 页按钮 #checkinBtn → POST /api/market/checkin,
    # 响应 {claimed: bool};未登录回「请先使用 LinuxDO 登录」。已签态按钮
    # 仍在但禁用/toast「今天已签到」,故 already 必须命中「今天已签到」。
    _B(
        "doleapi",
        "https://doleapi.cc.cd:20321/market",
        signs=[
            '#checkinBtn',
            'button:has-text("签到领")',
        ],
        already=[
            'text=今天已签到',
            'text=签到成功',
        ],
        prefer_catalog_url=True,
        ready_rounds=15,
        kind="browser",
    ),
    # linggan10s(灵感10s / free.linggan10s.com)—— 2026-11-18 接入。
    # 自研 SPA(title「free_linggan10_web」),非 New API(/api/status 返回
    # index.html);业务 API 在独立源 uuerqapsftez.sealosgzg.site,前端带
    # localStorage auth_token(header `token`)调接口,runner 只点 DOM →
    # 通用 browser 通道。LinuxDO OAuth 登录,共享 9222 会话已登录。
    # /welfare 页「每日签到」:未签 button「立即签到」,已签按钮保留但 disabled
    # 且文案变「今日已签到」(页面状态行同文案),故 already 命中「今日已签到」。
    _B(
        "linggan10s",
        "https://free.linggan10s.com/welfare",
        signs=[
            'button:has-text("立即签到")',
            'button:has-text("签到"):not(:has-text("签到中")):not(:has-text("今日已签到")):not(:has-text("刷新状态"))',
        ],
        already=[
            'text=今日已签到',
            'text=签到成功，获得',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
        kind="browser",
    ),
]


def _adapter_from_yaml_entry(
    entry: dict,
    base_lookup: Callable[[str], SiteAdapter | None] | None = None,
) -> SiteAdapter:
    """Build a SiteAdapter from one sites.yaml entry, using the original
    _A / _N / _B factories to guarantee field-equivalence with the built-in list.

    Supports 'inherit' / 'base' field: child sites (such as second accounts on
    another node) inherit kind, selectors, and options from the base site.
    """
    name = entry["name"]
    inherit_from = entry.get("inherit") or entry.get("base")
    if inherit_from:
        base = None
        if base_lookup:
            base = base_lookup(str(inherit_from))
        if not base:
            base = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == str(inherit_from)), None)
        if base:
            url = entry.get("url") or base.url
            kind = entry.get("kind") or base.kind
            signs = entry.get("signs") if "signs" in entry else base.sign_selectors
            already = entry.get("already") if "already" in entry else base.already_selectors
            if isinstance(signs, str):
                signs = [signs]
            if isinstance(already, str):
                already = [already]
            prefer_catalog_url = entry.get("prefer_catalog_url", base.prefer_catalog_url)
            try:
                rr = int(entry.get("ready_rounds", base.ready_rounds))
            except (TypeError, ValueError):
                rr = base.ready_rounds
            try:
                site_timeout = float(entry.get("site_timeout_s", base.site_timeout_s) or 0)
                if site_timeout < 0:
                    site_timeout = 0.0
            except (TypeError, ValueError):
                site_timeout = base.site_timeout_s
            login_url = entry.get("login_url", base.login_url)
            iframe_url_hint = entry.get("iframe_url_hint", base.iframe_url_hint)
            iframe_btn_id = entry.get("iframe_btn_id", base.iframe_btn_id)
            return replace(
                base,
                name=name,
                url=url,
                kind=kind,
                sign_selectors=list(signs or []),
                already_selectors=list(already or []),
                prefer_catalog_url=prefer_catalog_url,
                ready_rounds=rr,
                site_timeout_s=site_timeout,
                login_url=login_url,
                iframe_url_hint=str(iframe_url_hint or ""),
                iframe_btn_id=str(iframe_btn_id or ""),
            )
        # inherit was declared but the base could not be resolved: never fall
        # through to the url branch below (it would raise a bare KeyError for
        # url-less entries and get swallowed as "skipping entry"). Fail loudly.
        raise ValueError(
            f"inherit target {str(inherit_from)!r} not found "
            f"(not in sites.yaml and not in built-in catalog)"
        )

    if "url" not in entry:
        raise ValueError("missing 'url' (required unless 'inherit'/'base' is set)")

    url = entry["url"]
    kind = entry.get("kind", "browser")
    signs = entry.get("signs")           # None = absent (use factory defaults)
    already = entry.get("already")        # None = absent (use factory defaults)
    # Scalar-string values (e.g. `signs: 'button:has-text("签到")'`) are a
    # common typo; normalize into a single-element list so we don't iterate
    # the string char-by-char (a 23-char selector would become 23 bogus
    # selectors) and list semantics stay uniform.
    if isinstance(signs, str):
        signs = [signs]
    if isinstance(already, str):
        already = [already]
    try:
        rr = int(entry.get("ready_rounds", 15))
    except (TypeError, ValueError):
        # Malformed ready_rounds (e.g. `abc`) degrades to the default instead
        # of crashing the whole import at startup.
        print(f"  sites.yaml: bad ready_rounds for {name!r}; using default 15", flush=True)
        rr = 15
    try:
        site_timeout = float(entry.get("site_timeout_s", 0) or 0)
        if site_timeout < 0:
            site_timeout = 0.0
    except (TypeError, ValueError):
        print(f"  sites.yaml: bad site_timeout_s for {name!r}; using batch default", flush=True)
        site_timeout = 0.0

    if kind == "bohe":
        return _A(name, url, list(signs or []), list(already or []), kind="bohe", ready_rounds=rr)
    if kind == "arkengine":
        return _A(name, url, list(signs or []), list(already or []), kind="arkengine", ready_rounds=rr)
    if kind == "mengmaai":
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="mengmaai",
        )
    if kind == "agentrouter":
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            kind="agentrouter",
        )
    if kind == "tabitoken":
        # tabitoken.com:同 agentrouter 的 New API 系,单账号 GitHub OAuth 登录即签到。
        # 专属 tabitoken_checkin 流程按 kind 分发,kind 必须透传否则走 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            kind="tabitoken",
        )
    if kind == "justwoker":
        # justwoker(api.justwoker.icu):New API 系,单账号 GitHub OAuth 登录即签到
        # (人口 = 登录触发额度,无签到按钮)。专属 justwoker_checkin 流程按 kind
        # 分发,kind 必须透传否则落到 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            kind="justwoker",
        )
    if kind == "gorouter":
        # gorouter.app: 站点,单账号 GitHub OAuth 登录即签到(登录触发额度,
        # 无签到按钮)。专属 gorouter_checkin 流程按 kind 分发,kind 必须透传
        # 否则落到 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            kind="gorouter",
        )
    if kind == "mzlone":
        # mzlone.top:New API 系,GitHub OAuth 登录 + 正常签到两步。专属 mzlone_checkin
        # 流程按 kind 分发,kind 必须透传否则落到 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="mzlone",
        )
    if kind == "llmroutes":
        # llmroutes.cn:New API 系,双账号(GitHub + Linux Do OAuth)登录 + 正常签到两步。
        # 专属 llmroutes_checkin 流程按 kind 分发,kind 必须透传否则落到 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="llmroutes",
        )
    if kind == "ultrarouter":
        # ultrarouter.org:New API 克隆。2026-09 GitHub OAuth 被站方移除(/sign-in 只剩
        # LinuxDo),故单账号 LinuxDo 登录 + 正常签到两步。专属 ultrarouter_checkin 流程
        # 按 kind 分发,kind 必须透传否则落到 browser 默认。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="ultrarouter",
        )
    if kind == "nexa":
        # nexavlinks.com:New API 系聚合站。kind 透传以免落 browser 默认;实际流程
        # 由任务名分发(见图 nexa_linuxdo_checkin / nexa_email_checkin,2026-09-11
        # 拆分单账号)。登出只点站内「退出登录」(清 NEXA 域 localStorage),P0 红线。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="nexa",
        )
    if kind == "newapi_profile":
        return _N(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            login_url=str(entry.get("login_url", "") or ""),
        )
    if kind == "abnt":
        # aeon.abnt.it(「纪元」API,原 api.abnt.it)尊属 abnt_checkin 流程:kind 必须透传,
        # 否则落 browser 默认而走不到尊属适配(且结果里 adapter=abnt 而非 browser)。
        # prefer_catalog_url 透传:历史日记旧 api.abnt.it 链接不得回写迁移后 DB URL。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="abnt",
        )
    if kind == "relayfor":
        # relayfor.xyz(词元贷)尊属 relayfor_checkin 流程:自动借/还全周期(kind=relayfor
        # 透传,否则落 browser 默认走不到借/还双态决策)。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            kind="relayfor",
        )
    if kind == "relayfor_go":
        # relayfor.xyz (RelayFor Go 会员每日签到) 独立任务流程
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            kind="relayfor_go",
        )
    if kind == "darkforger":
        # welfare.darkforger.com 专属 darkforger_checkin 流程:
        # Turnstile + Web Worker PoW (SHA-256) 验证码求解与签到落账。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            kind="darkforger",
        )
    if kind == "pool":
        # pool.983698.xyz 专属 pool_checkin 流程:首页无 CTA,必须先点侧栏「商店」
        # tab 才出现「立即签到」。kind 必须透传,否则落 browser 默认扫首页 no_button。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            kind="pool",
        )
    if kind == "xiebanle":
        # xiebanle.xyz 专用 xiebanle_checkin 流程:签到藏在顶栏「积分 N」按钮
        # 点击后的 .modal 弹层内,首页无直接 CTA。kind 必须透传,否则落 browser
        # 默认扫首页 no_button。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            kind="xiebanle",
        )
    if kind == "switched":
        # panel.switched.cloud 专用 switched_checkin 流程:Filament 面板英文 UI,
        # Claim 按钮 form 整页提交;已签态按钮消失,靠 streak「claimed」文案判定。
        # kind 必须透传,否则落 browser 默认扫首页 no_button。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            kind="switched",
        )
    if kind == "sub2api":
        # sub2api.0api.me 专属 sub2api_checkin 流程:进入 /custom/activity
        # 定位 operations-ui iframe 并点击 #checkin 立即签到。
        # 2026-11-24 泛化:iframe_url_hint/iframe_btn_id 支持 chatflowsai 同构站
        # (缺省回落 sub2api 原值,既有站零行为变化)。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or ""),
            kind="sub2api",
            iframe_url_hint=str(entry.get("iframe_url_hint", "") or ""),
            iframe_btn_id=str(entry.get("iframe_btn_id", "") or ""),
        )
    if kind == "sub2api_iframe":
        # Sub2API 产品系 iframe 签到(chatflowsai 2026-11-24):入口页主框 iframe
        # 内嵌签到页,iframe URL 特征与按钮 id 由 yaml 指定(必填,防误回落到
        # sub2api 原站特征)。与 sub2api 共用 sub2api_checkin 参数化流程。
        hint = str(entry.get("iframe_url_hint", "") or "")
        btn = str(entry.get("iframe_btn_id", "") or "")
        if not hint or not btn:
            raise ValueError(
                f"site {name!r}: kind=sub2api_iframe requires iframe_url_hint and iframe_btn_id"
            )
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            iframe_url_hint=hint,
            iframe_btn_id=btn,
            kind="sub2api",
        )
    if kind == "nailao":
        # nailao.biz 奶酪公益站 2026-10-27 改版:纯 Bearer 会话(SPA 内存)+ 无 CTA,
        # 真签到入口 POST /api/user/checkin。专用 nailao_checkin 流程(kind 必须透传,
        # 否则落 browser 默认走不到 API 登录链路)。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or ""),
            kind="nailao",
        )
    if kind == "howtofix":
        # howtofix.id 2026-11-14:网页签到被服务端禁用(CLI only),专用
        # howtofix_checkin 流程(kind 必须透传,否则落 browser 默认永远 no_confirm。
        # kind 透传是 nailao 同款坑,2026-10-29 实证。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or ""),
            kind="howtofix",
        )
    if kind == "xmiaom":
        return _B(
            name, url,
            signs=list(signs) if signs is not None else ['button:has-text("立即签到")'],
            already=list(already) if already is not None else [
                'button:has-text("已签到")',
                'text=今日已签到',
                'text="今日已签到"',
                'text=已签到',
                'text="已签到"',
                'text=签到成功',
            ],
            ready_rounds=rr,
            prefer_catalog_url=True,
            login_url=str(entry.get("login_url", "") or "https://ai.xmiaom.com/sign-in"),
            kind="xmiaom",
            site_timeout_s=site_timeout,
        )
    if kind == "jianzhile":
        return _B(
            name, url,
            signs=list(signs) if signs is not None else ['button:has-text("立即签到")'],
            already=list(already) if already is not None else [
                'button:has-text("已签到")',
                'text=今日已签到',
                'text="今日已签到"',
                'text=已签到',
                'text="已签到"',
                'text=签到成功',
            ],
            ready_rounds=rr,
            prefer_catalog_url=True,
            login_url=str(entry.get("login_url", "") or "https://jianzhile.vip/login"),
            kind="jianzhile",
            site_timeout_s=site_timeout,
        )
    if kind == "glados":
        # glados.rocks/console/checkin 专属 glados_checkin 流程:
        # 避免 Daily Punch 日历图例常驻 "Checked in" 触发泛文本假阳性，
        # 结合 /api/user/points 今日记录与签到按钮精准判定。
        # 2026-11-06 改版: 按钮改为 button.ckb (完成态 .is-done)，新旧选择器双兼容。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else [
                'button.ckb:not(.is-done)',
                'button.checkin-cute-btn:not(.is-done)',
                'button.ckb:has-text("Checkin")',
                'button.checkin-cute-btn:has-text("签到")',
                'button.checkin-cute-btn:has-text("Checkin")',
            ],
            already=list(already) if already is not None else [
                'button.ckb.is-done',
                'button.checkin-cute-btn.is-done',
                'text=Checkin! Got',
                'text=Return tomorrow',
                'text=Please Try Tomorrow',
            ],
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or "https://glados.rocks/login"),
            kind="glados",
        )
    if kind == "yunzhi":
        # yunzhi.play.cn 云智手机专属 yunzhi_checkin 纯 RPC 流程(2026-10-01):
        # 「今日登录福利」弹窗领卡 + benefit/claim 开通云机空间,页面内 fetch。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else [
                'text=开心收下',
                'text=立即领取',
            ],
            already=list(already) if already is not None else [
                'text=今日已领取',
                'text=明天再来',
            ],
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or "https://yunzhi.play.cn/ai/#/login"),
            kind="yunzhi",
        )
    if kind == "ilovecat":
        # api.ilovecat520.me 靴貓公益站专属 ilovecat_checkin 流程:
        # 1. 每日摸猫 (cat-pet): 点击 button.cat-pet__cat
        # 2. 猫咪占卜 (cat-fortune): 点击 button.cat-fortune__drum
        return _B(
            name, url or "https://api.ilovecat520.me/dashboard/overview",
            signs=list(signs) if signs is not None else [
                "button.cat-pet__cat",
                "button.cat-fortune__drum",
            ],
            already=list(already) if already is not None else [
                "text=明天再来摸摸吧",
                "text=今天已经抽过了，明天再来抽一支吧。",
            ],
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            login_url=str(entry.get("login_url", "") or "https://api.ilovecat520.me/login"),
            kind="ilovecat",
        )
    if kind == "pmcat":
        # plan.pmcat.top(PM-Plan)自研 SPA 滑块验证签到:pmcat_checkin 走
        # /api/me → /api/captcha/challenge → /api/captcha/verify → /api/checkin,
        # 拼图块不含 target_x,缺口按背景最暗窗口求解;写操作需 X-PMPlan-CSRF。
        return _B(
            name, url or "https://plan.pmcat.top/#/",
            signs=list(signs) if signs is not None else list(PMCAT_CTA_SELECTORS),
            already=list(already) if already is not None else list(PMCAT_DONE_SELECTORS),
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or "https://plan.pmcat.top/#/"),
            kind="pmcat",
        )
    if kind == "liuguang":
        # liuguang.ai(流光集)自研拼图滑块签到:liuguang_checkin 走
        # GET /api/account/checkin → POST /api/security/captcha(+ /slide) →
        # POST /api/account/checkin;缺口按 masked-NCC 求解,坐标按 2x 图缩放归一。
        return _B(
            name, url or "https://liuguang.ai/chat?view=assets",
            signs=list(signs) if signs is not None else ['button:has-text("签到领取")'],
            already=list(already) if already is not None else ['text=今日已签到', 'text=签到成功'],
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or "https://liuguang.ai/login"),
            kind="liuguang",
        )
    if kind == "91token":
        # 91token.com 自研拼图滑块 → _91token_checkin(IoU 缺口定位 + CDP 拖动)。
        return _B(
            name, url or "https://91token.com/profile",
            signs=list(signs) if signs is not None else ['button:has-text("立即签到")'],
            already=list(already) if already is not None else ['text=今日已签到', 'text=已签到'],
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            login_url=str(entry.get("login_url", "") or ""),
            kind="91token",
        )
    # browser (default)
    return _B(
        name, url,
        signs=list(signs) if signs is not None else None,
        already=list(already) if already is not None else None,
        ready_rounds=rr,
        prefer_cta_before_auth=bool(entry.get("prefer_cta_before_auth", False)),
        use_native_click=bool(entry.get("use_native_click", False)),
        use_overlay_zapper=bool(entry.get("use_overlay_zapper", True)),
        prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
        feature_unavailable_reason=entry.get("feature_unavailable_reason", ""),
        signin_api=entry.get("signin_api", ""),
        signin_api_uid_header=bool(entry.get("signin_api_uid_header", False)),
        trust_cta_has_text=bool(entry.get("trust_cta_has_text", False)),
        login_url=entry.get("login_url", ""),
        site_timeout_s=site_timeout,
    )


def load_sites_from_yaml(path: Path | None = None) -> list[SiteAdapter]:
    """Load the site catalog from sites.yaml.

    Falls back to the built-in hardcoded list when the file is missing,
    PyYAML is not installed, or parsing fails — keeping production safe.
    """
    yaml_path = Path(
        path
        or os.environ.get(
            "DAILY_CHECKIN_SITES_YAML",
            str(Path(__file__).resolve().parent / "sites.yaml"),
        )
    )
    if not yaml_path.is_file():
        print(f"  sites.yaml not found at {yaml_path}; using built-in catalog", flush=True)
        return list(_BUILTIN_SITE_ADAPTERS)

    try:
        import yaml as _yaml
    except ImportError:
        print("  pyyaml missing; using built-in site catalog", flush=True)
        return list(_BUILTIN_SITE_ADAPTERS)

    try:
        with open(yaml_path, encoding="utf-8") as fh:
            data = _yaml.safe_load(fh) or {}
    except Exception as exc:
        print(f"  sites.yaml read failed ({exc}); using built-in catalog", flush=True)
        return list(_BUILTIN_SITE_ADAPTERS)

    # Guard against scalar root (e.g. `sites: 5` — data is a dict but
    # .get("sites") returns a scalar, not a list).
    if not isinstance(data, dict):
        print(f"  sites.yaml: root is {type(data).__name__}, not dict; using built-in catalog", flush=True)
        return list(_BUILTIN_SITE_ADAPTERS)
    entries = data.get("sites") or []
    if not isinstance(entries, list):
        print(f"  sites.yaml: 'sites' is {type(entries).__name__}, not list; using built-in catalog", flush=True)
        return list(_BUILTIN_SITE_ADAPTERS)
    # Two-phase load: collect every declaration first, then resolve inherit
    # chains. A single ordered pass made inheritance depend on where the parent
    # happened to sit in the file, and an unresolvable parent silently dropped
    # the child site from the roster (no FAIL row, no dashboard signal — the
    # site just stopped checking in). Both are now hard errors.
    by_name: dict[str, dict] = {}
    order: list[str] = []
    errors: list[str] = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("name"):
            print(f"  sites.yaml: skipping malformed entry {e!r}", flush=True)
            continue
        name = str(e["name"]).strip()
        if not name:
            print(f"  sites.yaml: skipping malformed entry {e!r}", flush=True)
            continue
        if name in by_name:
            errors.append(f"duplicate site name {name!r}")
            continue
        by_name[name] = e
        order.append(name)

    builtin_names = {b.name for b in _BUILTIN_SITE_ADAPTERS}
    resolved: dict[str, SiteAdapter] = {}
    resolving: list[str] = []

    def resolve_one(name: str) -> SiteAdapter:
        if name in resolved:
            return resolved[name]
        if name in resolving:
            raise ValueError("circular inherit: " + " -> ".join(resolving + [name]))
        entry = by_name[name]
        inherit_from = entry.get("inherit") or entry.get("base")
        resolving.append(name)
        try:
            if inherit_from:
                base_name = str(inherit_from).strip()
                if base_name in by_name:
                    resolve_one(base_name)
            adapter = _adapter_from_yaml_entry(
                entry, base_lookup=lambda n: resolved.get(n)
            )
            resolved[name] = adapter
            return adapter
        finally:
            resolving.pop()

    for name in order:
        entry = by_name[name]
        inherit_from = entry.get("inherit") or entry.get("base")
        if not entry.get("url") and not inherit_from:
            print(f"  sites.yaml: skipping malformed entry {entry!r}", flush=True)
            continue
        if inherit_from:
            base_name = str(inherit_from).strip()
            if base_name not in by_name and base_name not in builtin_names:
                errors.append(
                    f"site {name!r}: inherit target {base_name!r} not found "
                    f"(not in sites.yaml and not in built-in catalog)"
                )
                continue
        try:
            resolve_one(name)
        except Exception as exc:
            errors.append(f"site {name!r}: {exc}")

    if errors:
        detail = "\n".join(f"  - {msg}" for msg in errors)
        print(
            f"  sites.yaml: {len(errors)} configuration error(s):\n{detail}",
            flush=True,
        )
        raise ValueError(
            f"sites.yaml has {len(errors)} configuration error(s):\n{detail}\n"
            "refusing to load a partial catalog"
        )
    return [resolved[name] for name in order if name in resolved]


SITE_ADAPTERS = load_sites_from_yaml()


# ---------------------------------------------------------------------------
# CDP helpers
# ---------------------------------------------------------------------------

def http_call(method: str, url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw


def cdp_target_list() -> list[dict]:
    data = http_call("GET", f"{CDP_HTTP}/json/list", timeout=5.0)
    return data if isinstance(data, list) else []


def _safe_target_url(raw_url: str) -> str:
    """Keep only origin/path when logging browser target diagnostics."""
    try:
        parsed = urlparse(raw_url or "")
        if not parsed.scheme or not parsed.hostname:
            return parsed.path or parsed.scheme or ""
        host = parsed.hostname
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return f"{parsed.scheme}://{host}{parsed.path or '/'}"[:240]
    except Exception:
        return ""


def sso_target_snapshot(browser=None) -> list[dict[str, str]]:
    """Return non-sensitive CDP target state for SSO boundary diagnosis."""
    snapshot: list[dict[str, str]] = []
    try:
        targets = cdp_target_list()
    except Exception:
        targets = []
    for target in targets:
        if not isinstance(target, dict):
            continue
        target_id = str(target.get("id") or target.get("targetId") or "")
        if not target_id:
            continue
        snapshot.append({
            "id": target_id[:80],
            "opener_id": str(target.get("openerId") or "")[:80],
            "type": str(target.get("type") or "")[:32],
            "url": _safe_target_url(str(target.get("url") or "")),
        })
    if snapshot:
        return snapshot
    # The CDP HTTP endpoint can briefly lag the Playwright connection. Keep a
    # sanitized page fallback so a timeout still records which pages existed.
    try:
        for ctx in browser.contexts if browser is not None else []:
            for page in ctx.pages:
                snapshot.append({
                    "id": "",
                    "opener_id": "",
                    "type": "page",
                    "url": _safe_target_url(str(page.url or "")),
                })
    except Exception:
        pass
    return snapshot


def register_sso_popup_tracker(page, popup_pages: dict[int, Any]) -> dict[str, int | bool]:
    """Attach a synchronous popup observer before the OAuth click."""
    state: dict[str, int | bool] = {"events": 0, "attached": False}

    def track(popup) -> None:
        state["events"] = int(state["events"]) + 1
        popup_pages[id(popup)] = popup

    try:
        page.on("popup", track)
        state["attached"] = True
    except Exception:
        pass
    return state


def page_ids(browser) -> set[int]:
    try:
        return {id(p) for ctx in browser.contexts for p in ctx.pages}
    except Exception:
        return set()


async def page_cdp_target_id(page) -> str | None:
    """Resolve Playwright page → CDP target id. No last-page guess.

    CDP websocket calls are bounded by CDP_CALL_TIMEOUT_S: a half-dead
    websocket (Chrome stuck on a stalled tab) must not hang every caller
    (find_temp_page / SSO cleanup / close_extra_pages) and freeze the batch.
    """
    try:
        cdp = await asyncio.wait_for(
            page.context.new_cdp_session(page),
            timeout=CDP_CALL_TIMEOUT_S,
        )
        try:
            info = await asyncio.wait_for(
                cdp.send("Target.getTargetInfo"),
                timeout=CDP_CALL_TIMEOUT_S,
            )
            tid = (info or {}).get("targetInfo", {}).get("targetId") or (info or {}).get("targetId")
            return tid
        finally:
            try:
                await asyncio.wait_for(cdp.detach(), timeout=CDP_CALL_TIMEOUT_S)
            except Exception:
                pass
    except Exception:
        return None


async def silent_open_tab() -> str:
    data = await asyncio.to_thread(http_call, "PUT", f"{CDP_HTTP}/json/new?about:blank")
    if not isinstance(data, dict) or not data.get("id"):
        raise RuntimeError(f"json/new failed: {data!r}")
    return data["id"]


async def silent_close_tab(tab_id: str | None, reason: str = "") -> bool:
    """Close by CDP target id. Retry once. Log failures — never silent-fail."""
    if not tab_id:
        return True
    if reason:
        print(f"  close tab {tab_id[:8]}… reason={reason}", flush=True)
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            await asyncio.wait_for(
                asyncio.to_thread(http_call, "GET", f"{CDP_HTTP}/json/close/{tab_id}"),
                timeout=CLOSE_TIMEOUT_S,
            )
            return True
        except Exception as e:
            msg = str(e)
            # already closed by close_extra_pages / Playwright — not a leak
            if "404" in msg or "Not Found" in msg:
                print(f"  close tab {tab_id[:8]}… already gone (ok)", flush=True)
                return True
            last_err = e
            print(f"  ! close tab failed attempt={attempt + 1}: {e}", flush=True)
            await asyncio.sleep(0.3)
    print(f"  ! close tab GIVE UP {tab_id[:8]}… err={last_err}", flush=True)
    return False


async def find_temp_page(browser, tab_id: str, pre_page_ids: set[int] | None = None):
    """
    Attach ONLY to the silent tab opened via /json/new.
    Match CDP target id == tab_id. Never fall back to last page / arbitrary blank.
    """
    pre = pre_page_ids or set()
    for _ in range(15):
        try:
            pages = [p for ctx in browser.contexts for p in ctx.pages]
        except Exception:
            pages = []

        # 1) exact CDP target id match (new pages first, pre-existing last)
        ordered = [p for p in pages if id(p) not in pre] + [p for p in pages if id(p) in pre]
        for p in ordered:
            tid = await page_cdp_target_id(p)
            if tid and tid == tab_id:
                try:
                    await p.evaluate(
                        """(id) => { window.__hermes_silent_tab = id; return true; }""",
                        tab_id,
                    )
                except Exception:
                    pass
                return p

        # Never bind an unproven about:blank newcomer. Concurrent user/agent
        # tabs are not ours even when our target still exists in /json/list.
        await asyncio.sleep(0.2)
    return None


async def close_extra_pages(
    browser,
    pre_page_ids: set[int],
    keep_page=None,
    *,
    owned_root_target_id: str | None = None,
) -> int:
    """Close only pages owned by this site run.

    When ``owned_root_target_id`` is supplied (production path), ownership is
    proven by the CDP ``openerId`` chain rooted at our `/json/new` target.  The
    legacy Python-object delta remains only for compatibility tests/callers.
    """
    closed = 0
    owned_ids: set[str] | None = None
    if owned_root_target_id:
        try:
            targets = await asyncio.to_thread(cdp_target_list)
            opener_by_id = {
                str(t.get("id")): str(t.get("openerId"))
                for t in targets
                if isinstance(t, dict) and t.get("id") and t.get("openerId")
            }
            owned_ids = set()
            changed = True
            while changed:
                changed = False
                for target_id, opener_id in opener_by_id.items():
                    if target_id in owned_ids:
                        continue
                    if opener_id == owned_root_target_id or opener_id in owned_ids:
                        owned_ids.add(target_id)
                        changed = True
        except Exception as e:
            print(f"  ! target ownership lookup failed: {e}", flush=True)
            owned_ids = set()  # safe failure: close nothing unknown
    if owned_ids is not None and not owned_ids:
        return 0
    try:
        pages = [p for ctx in browser.contexts for p in ctx.pages]
    except Exception:
        return 0
    for p in pages:
        if owned_ids is not None:
            target_id = await page_cdp_target_id(p)
            if not target_id or target_id not in owned_ids:
                continue
        elif id(p) in pre_page_ids:
            continue
        if keep_page is not None and p is keep_page:
            continue
        try:
            await asyncio.wait_for(p.close(), timeout=CLOSE_TIMEOUT_S)
            closed += 1
        except Exception as e:
            print(f"  ! close extra page failed: {e}", flush=True)
    if closed:
        print(f"  closed extra pages: {closed}", flush=True)
    return closed



# ---------------------------------------------------------------------------
# CDP discovery — reuse existing Chrome, prefer newest headed instance
# ---------------------------------------------------------------------------

_DEFAULT_CDP_PORTS = (
    9222, 9223, 9224, 9225, 9226, 9227, 9228, 9229, 9230,
    9333, 9334, 9444, 19222,
)


def _parse_ps_lstart(tokens_after_pid: list[str]) -> float | None:
    """Best-effort parse of `ps lstart` → epoch seconds. Returns None on failure.

    Expects the English / C-locale form: "Sat Jul 25 02:14:02 2026" (5 tokens).
    `ps -o lstart` is locale-sensitive: under e.g. zh_CN it emits Chinese
    day/month ("一  8月/24 00:25:51 2026"), and datetime.strptime's %a/%b/%c are
    locale-dependent, so parsing is done with calendar.month_name to stay
    independent of the process's environment.
    """
    if len(tokens_after_pid) < 5:
        return None
    raw = " ".join(tokens_after_pid[:5])
    # "Sat Jul 25 02:14:02 2026" regex (7 words in day month day time year).
    m = re.match(r"([A-Za-z]{3}) ([A-Za-z]{3}) (\d{1,2}) (\d{2}):(\d{2}):(\d{2}) (\d{4})", raw)
    if not m:
        return None
    _, mon_name, day, hh, mm, ss, year = m.groups()
    month = {calendar.month_abbr[i]: i for i in range(1, 13)}.get(mon_name.capitalize())
    if month is None:
        return None
    try:
        return datetime(
            int(year), month, int(day), int(hh), int(mm), int(ss)
        ).timestamp()
    except ValueError:
        return None


def _ps_chrome_debug_candidates() -> list[dict[str, Any]]:
    """Parse local process list for Chrome --remote-debugging-port=N."""
    import subprocess

    out: list[dict[str, Any]] = []
    try:
        # pid, lstart (multi-token), command — use wide format then regex.
        # Force LC_ALL=C so `ps lstart` emits English day/month names regardless
        # of the process locale (zh_CN under macOS emits "8月/24"); the parser
        # then always sees the C-locale form.
        env_c = dict(os.environ)
        env_c["LC_ALL"] = "C"
        raw = subprocess.check_output(
            ["ps", "-axo", "pid=,lstart=,command="],
            text=True,
            errors="replace",
            env=env_c,
        )
    except Exception:
        return out
    for ln in raw.splitlines():
        if "remote-debugging-port=" not in ln:
            continue
        if "Helper" in ln or "crashpad" in ln or "--type=" in ln:
            continue
        low = ln.lower()
        if (
            "google chrome" not in low
            and "chromium" not in low
            and "/chrome" not in low
            and "chrome" not in low
        ):
            continue
        mport = re.search(r"--remote-debugging-port=(\d+)", ln)
        if not mport:
            continue
        port = int(mport.group(1))
        mpid = re.match(r"\s*(\d+)\s+(.*)$", ln)
        if not mpid:
            continue
        pid = int(mpid.group(1))
        rest = mpid.group(2).strip()
        # rest starts with lstart then command; split conservatively
        parts = rest.split()
        started = _parse_ps_lstart(parts)
        headless = bool(re.search(r"--headless(=new)?\b", ln)) or "headless=new" in ln
        ud = ""
        mud = re.search(r"--user-data-dir=(\S+)", ln)
        if mud:
            ud = mud.group(1)
        score = 0.0
        if not headless:
            score += 100
        if "chrome-checkin-profile" in ud:
            score += 500
        elif "chrome-secondary-profile" in ud:
            score += 50
        # temp automation profiles (DrissionPage / OS temp userData)
        if "DrissionPage" in ud or "userData/9222" in ud:
            score -= 80
        elif re.search(r"/T/DrissionPage|/var/folders/.*/T/.*Chrome", ud):
            score -= 80
        out.append(
            {
                "pid": pid,
                "port": port,
                "headless": headless,
                "user_data_dir": ud,
                "started": started,  # epoch or None
                "score": score,
                "cmd": ln.strip()[:240],
            }
        )
    return out


def _normalize_cdp_http(http: str) -> str:
    value = (http or "").strip()
    if value.isdigit():
        value = f"http://127.0.0.1:{value}"
    elif value and not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    return value.rstrip("/")


def _probe_cdp_http(http: str, timeout: float = 0.8) -> dict[str, Any] | None:
    base = _normalize_cdp_http(http)
    parsed = urlparse(base)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        req = urllib.request.Request(f"{base}/json/version", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("Browser"):
        return None
    ua = str(data.get("User-Agent") or "")
    browser = str(data.get("Browser") or "")
    headless = "HeadlessChrome" in ua or "Headless" in browser
    pages = 0
    try:
        req2 = urllib.request.Request(f"{base}/json/list", method="GET")
        with urllib.request.urlopen(req2, timeout=timeout) as resp2:
            lst = json.loads(resp2.read().decode("utf-8", errors="replace"))
        if isinstance(lst, list):
            pages = sum(1 for x in lst if isinstance(x, dict) and x.get("type") == "page")
    except Exception:
        pages = 0
    return {
        "port": port,
        "http": base,
        "browser": browser,
        "ua": ua[:160],
        "headless": headless,
        "pages": pages,
        "ws": data.get("webSocketDebuggerUrl") or "",
    }


def _probe_cdp(port: int, timeout: float = 0.8) -> dict[str, Any] | None:
    return _probe_cdp_http(f"http://127.0.0.1:{port}", timeout=timeout)


def ensure_shared_cdp_endpoint(
    port: int = cdp_launch.SHARED_CDP_PORT,
    profile: Path | str = cdp_launch.DEFAULT_SHARED_PROFILE,
    allow_headless: bool = False,
    launch: bool = True,
) -> dict[str, Any]:
    """保证 9222 共享浏览器可用：能 attach 就 attach，真空态才代启。

    契约（2026-10-30 用户定调，见 [[Note/Infra/本机 Windows 常驻进程与内存清理]]）：
      - **运行中实例**：attach-only，绝不 kill / 绝不重启 / 绝不拉第二个实例。
      - **端口真空态**（无监听 + 无 Chrome 进程 + profile 无 Singleton 锁）：
        允许代启，启动 = 恢复，必须带 ``--restore-last-session`` 保住登录态。
    """
    info = _probe_cdp(port)
    if info:
        if info.get("headless") and not allow_headless:
            raise RuntimeError(
                f"CDP :{port} is headless; pass --allow-headless explicitly"
            )
        info.setdefault("reason", "attached")
        return info

    if not launch:
        raise RuntimeError(
            f"No live Chrome CDP on :{port}. Port is vacant but launch was disabled."
        )

    @contextlib.contextmanager
    def _cdp_launch_lock():
        log_dir_raw = os.environ.get("DAILY_CHECKIN_LOG_DIR", "").strip()
        lock_dir = Path(log_dir_raw).expanduser() if log_dir_raw else (Path.home() / ".hermes" / "checkin")
        lock_path = lock_dir / f"cdp-launch-{port}.lock"
        fh = None
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
            fh = lock_path.open("a+")
            if sys.platform == "win32":
                import msvcrt
                deadline = time.monotonic() + 15.0
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"timed out waiting for {lock_path}")
                        time.sleep(0.1)
            elif fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except Exception:
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
                fh = None
        try:
            yield
        finally:
            if fh is not None:
                try:
                    if sys.platform == "win32":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass

    with _cdp_launch_lock():
        state = cdp_launch.inspect_state(port=port, profile=profile)
        if not state.is_vacant:
            if state.port_listening:
                info = _probe_cdp(port)
                if info:
                    if info.get("headless") and not allow_headless:
                        raise RuntimeError(
                            f"CDP :{port} is headless; pass --allow-headless explicitly"
                        )
                    info.setdefault("reason", "attached")
                    return info
            raise RuntimeError(
                f"CDP :{port} is not reachable but NOT in a vacant state ({state.describe()}); "
                "refusing to launch or kill it — attach to the running instance instead"
            )
        print(
            f"CDP :{port} vacant ({state.describe()}) — launching shared Chrome "
            f"(profile={profile}, --restore-last-session)",
            flush=True,
        )
        cdp_launch.launch_shared_browser(port=port, profile=profile)
        info = _probe_cdp(port)
        if not info:
            raise RuntimeError(f"shared Chrome CDP launched but :{port} still unreachable")
        info.setdefault("reason", "launched")
        return info


def discover_cdp_endpoint(
    prefer_port: int | None = None,
    prefer_http: str | None = None,
    allow_headless: bool = False,
    strict_prefer: bool = False,
    allow_launch: bool = False,
) -> dict[str, Any]:
    """
    Find best existing Chrome CDP endpoint. Never launches a browser unless
    ``allow_launch`` is set AND the shared 9222 port is in a fully vacant state.

    Preference:
      1) env CDP_HTTP / CDP_PORT (must be reachable)
      2) prefer_http / prefer_port if given (strict_prefer → fail if down)
      3) live endpoints ranked: headed > dedicated check-in profile > more pages > newer start time
    Default: refuse pure-headless-only (exit path for caller) unless allow_headless.

    ``allow_launch`` only applies to the shared 9222 browser and only when no
    live endpoint was found at all (three-item preflight must pass; see
    [[Note/Infra/本机 Windows 常驻进程与内存清理]]). A running instance is
    never killed, restarted, or duplicated.
    """
    def accept_explicit(info: dict[str, Any], source: str, score: int) -> dict[str, Any]:
        if info.get("headless") and not allow_headless:
            raise RuntimeError(
                f"{source} points to headless Chrome; pass --allow-headless explicitly"
            )
        info["reason"] = source
        info["score"] = score
        return info

    # An explicit CLI URL/port outranks inherited environment settings.
    if prefer_http:
        info = _probe_cdp_http(prefer_http)
        if info:
            return accept_explicit(info, "prefer_http", 900)
        if strict_prefer:
            raise RuntimeError(f"prefer_http={prefer_http} not reachable (strict)")

    if prefer_port is not None:
        info = _probe_cdp(int(prefer_port))
        if info:
            return accept_explicit(info, "prefer_port", 900)
        if strict_prefer:
            raise RuntimeError(f"prefer_port={prefer_port} not reachable (strict)")

    env_http = (os.environ.get("CDP_HTTP") or "").strip()
    env_port = (os.environ.get("CDP_PORT") or "").strip()
    if env_http:
        if env_http.isdigit():
            env_http = f"http://127.0.0.1:{env_http}"
        if not env_http.startswith("http"):
            env_http = f"http://{env_http}"
        info = _probe_cdp_http(env_http)
        if info:
            return accept_explicit(info, "env_CDP_HTTP", 1000)
        raise RuntimeError(f"CDP_HTTP={env_http} not reachable")
    if env_port:
        port = int(env_port)
        info = _probe_cdp(port)
        if info:
            return accept_explicit(info, "env_CDP_PORT", 1000)
        raise RuntimeError(f"CDP_PORT={port} not reachable")


    proc = _ps_chrome_debug_candidates()
    ports: list[int] = []
    for c in proc:
        ports.append(int(c["port"]))
    for p in _DEFAULT_CDP_PORTS:
        if p not in ports:
            ports.append(p)
    try:
        import subprocess

        raw = subprocess.check_output(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
            text=True,
            errors="replace",
        )
        for ln in raw.splitlines():
            if "Google" not in ln and "Chrome" not in ln and "Chromium" not in ln:
                continue
            m = re.search(r":(\d+)\s+\(LISTEN\)", ln)
            if m:
                ports.append(int(m.group(1)))
    except Exception:
        pass

    seen: set[int] = set()
    uniq_ports: list[int] = []
    for p in ports:
        if p in seen:
            continue
        seen.add(p)
        uniq_ports.append(p)

    candidates: list[dict[str, Any]] = []
    # last proc wins per port but prefer higher started
    proc_by_port: dict[int, dict[str, Any]] = {}
    for c in proc:
        prev = proc_by_port.get(int(c["port"]))
        if not prev:
            proc_by_port[int(c["port"])] = c
            continue
        ps, cs = prev.get("started"), c.get("started")
        if cs is not None and (ps is None or cs >= ps):
            proc_by_port[int(c["port"])] = c

    for port in uniq_ports:
        info = _probe_cdp(port)
        if not info:
            continue
        score = 0.0
        if not info["headless"]:
            score += 100
        else:
            score -= 50
        score += min(int(info.get("pages") or 0), 30)
        pc = proc_by_port.get(port)
        started = None
        if pc:
            score += float(pc.get("score") or 0)
            # avoid double-counting headed +100 from proc score base
            # proc score already includes headed/dedicated-profile signals — OK as profile signal
            info["pid"] = pc.get("pid")
            info["user_data_dir"] = pc.get("user_data_dir")
            info["proc_headless"] = pc.get("headless")
            started = pc.get("started")
            info["started"] = started
        # newer start time → higher (primary "latest chrome" signal)
        if isinstance(started, (int, float)):
            # normalize: recent epoch contributes up to ~30 points within ~1y scale noise
            score += (float(started) % 1_000_000_000) / 1e8
        else:
            # weak tie-break only
            score += (int(info.get("pid") or 0) % 1_000_000) / 1e9
        info["score"] = score
        info["reason"] = "discovered"
        candidates.append(info)

    if not candidates:
        if allow_launch:
            # 端口真空态才允许代启共享 9222（运行中实例绝不 kill/重启/重复拉起）
            return ensure_shared_cdp_endpoint(
                port=cdp_launch.SHARED_CDP_PORT,
                profile=cdp_launch.DEFAULT_SHARED_PROFILE,
                allow_headless=allow_headless,
            )
        raise RuntimeError(
            "No live Chrome CDP found. Open remote debugging on an existing headed "
            "Chrome (any port). Do not launch a new browser from this script."
        )

    # Rank: headed first. Among headed, prefer the NEWEST running Chrome
    # (process start time) over raw pages-count, so a freshly opened headed
    # Chrome wins against an older Chrome bloated with many tabs.
    def _rank_key(c: dict) -> tuple:
        headed = 0 if c.get("headless") else 1
        profile = str(c.get("user_data_dir") or "")
        checkin_profile = 1 if "chrome-checkin-profile" in profile else 0
        started = c.get("started")
        started_score = float(started) if isinstance(started, (int, float)) else 0.0
        score = float(c.get("score") or 0)
        return (headed, checkin_profile, started_score, score)

    candidates.sort(key=_rank_key, reverse=True)
    headed = [c for c in candidates if not c.get("headless")]
    if not allow_headless:
        if not headed:
            ports_h = ", ".join(str(c["port"]) for c in candidates[:6])
            raise RuntimeError(
                f"Only headless CDP found (ports: {ports_h}). "
                "Refuse pure headless/DrissionPage for check-in; "
                "start headed Chrome with remote debugging, or pass allow_headless."
            )
        best = headed[0]
    else:
        best = headed[0] if headed else candidates[0]
        if best.get("headless"):
            print(
                f"WARN: using headless CDP :{best['port']} (allow_headless=True)",
                flush=True,
            )

    best = dict(best)
    best["all"] = [
        {
            "port": c["port"],
            "headless": c.get("headless"),
            "pages": c.get("pages"),
            "score": round(float(c.get("score") or 0), 4),
            "pid": c.get("pid"),
            "started": c.get("started"),
        }
        for c in candidates[:8]
    ]
    return best


def set_cdp_http(http: str) -> str:
    """Update module-level CDP_HTTP used by silent tabs / connect."""
    global CDP_HTTP
    http = (http or "").strip()
    if http.isdigit():
        http = f"http://127.0.0.1:{http}"
    if http and not http.startswith("http"):
        http = f"http://{http}"
    CDP_HTTP = http.rstrip("/")
    return CDP_HTTP


class PlaywrightHolder:
    """Manages the local async_playwright driver lifecycle, allowing transparent
    restart of the Playwright driver subprocess if the IPC pipe is severed mid-batch."""

    def __init__(self):
        self._ctx = None
        self._p = None

    async def __aenter__(self):
        if self._p is not None:
            return self
        self._ctx = async_playwright()
        self._p = await self._ctx.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.stop()

    async def stop(self):
        if self._p is not None:
            try:
                await self._p.stop()
            except Exception:
                pass
            self._p = None
            self._ctx = None

    async def restart(self):
        await self.stop()
        self._ctx = async_playwright()
        self._p = await self._ctx.start()
        return self

    @property
    def chromium(self):
        return self._p.chromium

    def __getattr__(self, name):
        return getattr(self._p, name)


def probe_tab_visibility_and_liveness(ws_url: str, timeout: float = 0.35) -> str:
    """Probe a CDP page tab via raw RFC 6455 websocket.
    Returns:
      'visible' -> frontmost active tab in its window
      'hidden'  -> responsive background tab
      'frozen'  -> timed out / suspended renderer (Chrome Memory Saver)
      'unsupported' -> socket or handshake failed
    """
    if not ws_url:
        return "unsupported"
    try:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9222
        path = parsed.path

        s = socket.create_connection((host, port), timeout=timeout)
        s.settimeout(timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            s.sendall(req.encode("ascii"))
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = s.recv(512)
                if not chunk:
                    break
                resp += chunk
            if b"101 " not in resp:
                return "unsupported"

            cmd = json.dumps({
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": "document.visibilityState", "returnByValue": True},
            }).encode("utf-8")
            mask = os.urandom(4)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(cmd))
            hdr = bytes([0x81, 0x80 | len(cmd)]) + mask
            s.sendall(hdr + masked)

            raw = b""
            while len(raw) < 2:
                chunk = s.recv(512)
                if not chunk:
                    break
                raw += chunk
            if len(raw) < 2:
                return "unsupported"
            plen = raw[1] & 0x7f
            offset = 2
            if plen == 126:
                while len(raw) < 4:
                    raw += s.recv(512)
                plen = int.from_bytes(raw[2:4], "big")
                offset = 4
            elif plen == 127:
                while len(raw) < 10:
                    raw += s.recv(512)
                plen = int.from_bytes(raw[2:10], "big")
                offset = 10
            while len(raw) < offset + plen:
                chunk = s.recv(2048)
                if not chunk:
                    break
                raw += chunk
            data = json.loads(raw[offset:offset + plen].decode("utf-8", "replace"))
            val = data.get("result", {}).get("result", {}).get("value")
            if val == "visible":
                return "visible"
            elif val == "hidden":
                return "hidden"
            return "hidden"
        finally:
            try:
                s.close()
            except Exception:
                pass
    except (socket.timeout, TimeoutError):
        return "frozen"
    except Exception:
        return "unsupported"


def wake_suspended_cdp_tabs(cdp_http: str) -> int:
    """Wake up tabs suspended/frozen by Chrome Memory Saver.

    Precision defense:
    1. Probes each page tab via lightweight CDP websocket Runtime.evaluate.
    2. Identifies the user's currently active/visible tab ('visible') to preserve focus.
    3. Identifies ONLY tabs that are genuinely frozen/timed out ('frozen').
    4. Only activates frozen tabs via /json/activate/{id} to un-pause their renderers.
    5. Restores focus immediately to the user's original active tab.
    6. If socket probing is unavailable, falls back to minimal activation.
    """
    try:
        url = cdp_http.rstrip("/") + "/json"
        req = urllib.request.Request(url, headers={"User-Agent": "daily-checkin-runner"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            tabs = json.loads(resp.read().decode("utf-8", "replace"))
        page_tabs = [t for t in tabs if t.get("type") == "page" and "id" in t]
        if not page_tabs:
            return 0

        active_tab_id: str | None = None
        frozen_tab_ids: list[str] = []
        responsive_count = 0

        for tab in page_tabs:
            tid = tab["id"]
            ws_url = tab.get("webSocketDebuggerUrl")
            state = probe_tab_visibility_and_liveness(ws_url, timeout=0.35)
            if state == "visible":
                active_tab_id = tid
                responsive_count += 1
            elif state == "hidden":
                responsive_count += 1
                if active_tab_id is None:
                    active_tab_id = tid
            elif state == "frozen":
                frozen_tab_ids.append(tid)

        if active_tab_id is None:
            active_tab_id = page_tabs[0]["id"]

        # If probe failed across all tabs (e.g. strict firewall), fall back to background tabs
        if responsive_count == 0 and not frozen_tab_ids:
            frozen_tab_ids = [t["id"] for t in page_tabs if t["id"] != active_tab_id]

        if not frozen_tab_ids:
            return 0

        woken = 0
        for tid in frozen_tab_ids:
            try:
                act_req = urllib.request.Request(
                    f"{cdp_http.rstrip('/')}/json/activate/{tid}",
                    headers={"User-Agent": "daily-checkin-runner"},
                )
                with urllib.request.urlopen(act_req, timeout=2.0) as act_resp:
                    _ = act_resp.read()
                woken += 1
            except Exception:
                pass

        if active_tab_id:
            try:
                restore_req = urllib.request.Request(
                    f"{cdp_http.rstrip('/')}/json/activate/{active_tab_id}",
                    headers={"User-Agent": "daily-checkin-runner"},
                )
                with urllib.request.urlopen(restore_req, timeout=2.0) as restore_resp:
                    _ = restore_resp.read()
            except Exception:
                pass

        return woken
    except Exception:
        return 0


async def safe_connect(p) -> Any:
    """connect_over_cdp with bounded retries. A transient handshake hiccup
    (slow page table, race with another CDP client) must not abort the batch."""
    last_err: Exception | None = None
    for attempt in range(max(1, CONNECT_RETRIES)):
        # On first attempt, use a snappier timeout (8s) so a hung suspended tab is
        # detected and woken quickly instead of waiting a full 25s.
        timeout_s = 8.0 if attempt == 0 else CONNECT_TIMEOUT_S
        timeout_ms = max(5000, int(timeout_s * 1000))
        try:
            return await asyncio.wait_for(
                p.chromium.connect_over_cdp(CDP_HTTP, timeout=timeout_ms),
                timeout=timeout_s + 5.0,
            )
        except Exception as e:
            last_err = e
            # If connect timed out or failed, wake any sleeping tabs blocking CDP handshake
            try:
                woken = await asyncio.to_thread(wake_suspended_cdp_tabs, CDP_HTTP)
                if woken > 0:
                    print(f"  ! Woke up {woken} Chrome background tab(s) to clear Memory Saver CDP hang", flush=True)
            except Exception:
                pass
            if hasattr(p, "restart") and callable(p.restart):
                try:
                    await p.restart()
                except Exception as rest_err:
                    print(f"  ! Playwright driver restart error: {rest_err}", flush=True)
            if attempt + 1 < max(1, CONNECT_RETRIES):
                backoff = CONNECT_RETRY_BACKOFF_S * (attempt + 1)
                print(f"  ! CDP connect retry {attempt + 1}: {e} (wait {backoff:.1f}s)", flush=True)
                await asyncio.sleep(backoff)
    raise RuntimeError(f"CDP connect failed after {CONNECT_RETRIES} tries: {last_err}")


async def browser_alive(browser) -> bool:
    """Probe both the live Playwright wire connection and the selected HTTP CDP endpoint."""
    if browser is None:
        return False
    try:
        async def _probe_pw_wire() -> bool:
            if hasattr(browser, "new_browser_cdp_session") and callable(browser.new_browser_cdp_session):
                try:
                    cdp = await asyncio.wait_for(browser.new_browser_cdp_session(), timeout=3.0)
                    await cdp.detach()
                    return True
                except Exception:
                    return False
            return bool(getattr(browser, "contexts", None))

        wire_alive, version = await asyncio.gather(
            _probe_pw_wire(),
            asyncio.wait_for(
                asyncio.to_thread(
                    http_call,
                    "GET",
                    f"{CDP_HTTP}/json/version",
                    3.0,
                ),
                timeout=4.0,
            ),
        )
        return bool(
            wire_alive
            and isinstance(version, dict)
            and version.get("webSocketDebuggerUrl")
        )
    except Exception:
        return False


async def ensure_connected(p, browser, endpoint: dict) -> tuple[Any, bool]:
    """Reconnect if the CDP browser dropped mid-batch (Chrome restarted / WS reset).
    Returns (browser, reconnected). Never launches a new browser — reuses endpoint."""
    if browser is not None and await browser_alive(browser):
        return browser, False
    http = (endpoint or {}).get("http", CDP_HTTP)
    if http:
        set_cdp_http(http)
    print("  ! browser dropped mid-batch — reconnecting CDP", flush=True)
    await safe_disconnect(browser)
    return await safe_connect(p), True


async def safe_disconnect(browser):
    """Release only this runner's local CDP client state.

    ``connect_over_cdp`` attaches to a user-owned Chrome process. Calling
    ``Browser.close()`` on that remote object is an ownership boundary
    violation: it may close the attached browser instead of merely dropping
    this client's transport. The surrounding ``async_playwright`` context
    tears down the local Playwright driver; the runner itself closes only the
    target IDs it created through ``/json/new``.
    """
    # Remote CDP attachments deliberately receive no browser lifecycle call.
    return None


# ---------------------------------------------------------------------------
# Page utils
# ---------------------------------------------------------------------------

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
            "button:has-text('点击完成安全验证'), button:has-text('完成安全验证')"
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
            "button:has-text('点击完成安全验证'), button:has-text('完成安全验证')"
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


async def try_click_challenge_widgets(page) -> bool:
    """
    Best-effort click CF Turnstile / common checkbox challenges.
    Cannot solve image hCaptcha — only checkbox-style when reachable.
    """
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


async def has_cf_clearance(page) -> bool:
    """True once Cloudflare has minted cf_clearance (Turnstile passed)."""
    try:
        current_url = await page_url(page)
        cookies = await page.context.cookies([current_url]) if current_url else []
        return any(
            (c.get("name") or "").lower() == "cf_clearance" for c in cookies
        )
    except Exception:
        return False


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


async def wait_out_captcha(page, max_s: float = CAPTCHA_WAIT_S) -> str | None:
    """
    Wait for human (or auto-pass) captcha on the selected headed Chrome CDP.
    Poll until captcha no longer blocks OR success text appears.
    Return 'INTERACTIVE' if still blocked after max_s, else None.
    """
    if not await captcha_blocking(page):
        return None
    started = time.monotonic()
    print(
        f"  captcha/人机 — 请在 Chrome({CDP_HTTP}) 完成验证，最多等 {max_s:.0f}s…",
        flush=True,
    )
    last_click = 0.0
    last_log = -10.0
    while time.monotonic() - started < max_s:
        elapsed = time.monotonic() - started
        if elapsed - last_click >= 6.0:
            if await try_click_challenge_widgets(page):
                print(f"  captcha widget click @{elapsed:.0f}s", flush=True)
            last_click = elapsed
        if not await captcha_blocking(page) or await _cf_gate_cleared(page):
            print(f"  captcha cleared after {elapsed:.0f}s", flush=True)
            return None
        try:
            text = await page_text(page, 900)
            # same strict gate as mark path — never bare 已领取/额度
            if is_valid_checkin_confirm(text):
                print("  captcha wait: success/already text", flush=True)
                return None
        except Exception:
            pass
        if elapsed - last_log >= 10.0:
            print(f"  waiting captcha… {elapsed:.0f}s", flush=True)
            last_log = elapsed
        await asyncio.sleep(1.2)
    if await captcha_blocking(page):
        return "INTERACTIVE"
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
        r"(请先登录|需要登录|登录后继续|登录您的账户|登录您的帐户|"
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


def classify_page_block(text: str, url: str = "") -> tuple[str, str] | None:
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
        r"timed_out|address_unreachable|name_not_resolved|empty_response|network_changed)|"
        r"无法访问此网站|意外终止了连接|响应时间过长|找不到服务器\s*ip\s*地址|this site can(?:'|’)?t be reached",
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
        r"签到.*阈值|余额.*(?:超过|高于|达到|大于|上限).*阈值|资格不足|无法签到|"
        r"\d{1,2}:\d{2}\s*(?:开放|开始)签到)",
        eligibility_blob,
    ):
        return "business_ineligible", (text or "business eligibility unmet")[:160]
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
    # 7x-style after check-in: 「已签到」+「今天 +¥20」(may be multi-line)
    # MUST require 已签到/已领取/今日已签… — never bare 「签到」 or short 「已签」
    # (「已签」 matches 已签名 etc.; false positive on non-checkin copy).
    money_today = re.search(r"今天\s*\+\s*[¥￥$]?\s*[\d.]+", t)
    money_jr = re.search(r"今日\s*\+\s*[¥￥$]?\s*[\d.]+", t)
    done_for_money = bool(
        re.search(r"已签到|已领取|今日已签|今天已签", t)
    )
    if money_today and done_for_money:
        return True
    if money_jr and done_for_money:
        return True
    # weak token + today context (allow newlines between)
    # 日历图例防假阳性: 未签页也常驻「今日 / 11 月签到日历 / ● 已签到」这类
    # 图例(innerText 逐块换行),会让下面的 today+已签到 弱启发式在首屏就命中
    # (ajimage 2026-11-12 实证: 未领取却 ALREADY 4.2s,真实按钮没点)。
    # 把 签到日历 之后 40 字内的图例词中性化(跨行);真正的已签标题
    # 「今日已签到」不带 签到日历,仍然正常命中。
    weak_text = re.sub(
        r"签到日历[\s\S]{0,40}?(?:已签到|已领取)",
        lambda m: re.sub(r"已签到|已领取", "日历状态", m.group(0)),
        t,
    )
    weak_text = re.sub(
        r"(?:尚未|没有|还未|请先|未能|未)(?:今日|今天)?(?:已签到|已签|已领取|签到成功)",
        "未签状态",
        weak_text,
    )
    if any(k in weak_text for k in WEAK_NEED_TODAY):
        if re.search(r"今日|今天|today", weak_text, re.I):
            if re.search(r"今日已签|今天已签|今日签到成功|今天签到成功|今日已领取", weak_text):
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
                r"已领取(?!\s*\d+\s*(?:天|次|个))(?:[\s\S]{0,40}?(?:今天|今日))"
                r"|(?:今天|今日)[\s\S]{0,40}?已领取(?!\s*\d+\s*(?:天|次|个))",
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
    # Reset once per wait, not once per poll: preserve done signals and keep
    # repeated non-CTA labels from flooding the cron log.
    first_visible._skip_logs = 0  # type: ignore[attr-defined]
    first_visible._done_signal = ""  # type: ignore[attr-defined]
    generic_sign_cta._reject_logged = False  # type: ignore[attr-defined]
    while time.monotonic() < deadline:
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
            if is_cloudflare(await page_url(page), await page_text(page, 400)):
                return None, "CLOUDFLARE"
        except Exception:
            pass
        await asyncio.sleep(0.6)
    if saw_done:
        return None, f"DONE:{saw_done}"
    return None, None


async def bypass_chrome_interstitial_if_needed(page) -> bool:
    """Bypass Chrome's 'Dangerous site' / SSL interstitial warning screen.

    Automatically clicks through '#details-button' -> '#proceed-link'
    if the browser is blocked on chrome-error://chromewebdata/.
    """
    for _ in range(3):
        try:
            url = await page_url(page)
            text = await page_text(page, 400)
            is_interstitial = (
                "chrome-error://" in url
                or "chromewebdata" in url
                or "危险网站" in text
                or "不安全" in text
                or "NET::ERR_" in text
            )
            if not is_interstitial:
                return False
            print("  Chrome warning page detected, bypassing interstitial...", flush=True)
            try:
                await page.click("#details-button", timeout=1500)
                await asyncio.sleep(0.5)
            except Exception:
                pass
            try:
                await page.click("#proceed-link", timeout=2000)
                await asyncio.sleep(2.5)
                print("  Bypassed Chrome interstitial warning.", flush=True)
                return True
            except Exception as e:
                print(f"  Failed to click proceed link: {e}", flush=True)
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False


async def wait_out_cloudflare(page, max_s: float = CF_WAIT_S) -> str | None:
    """
    Wait for managed CF / Turnstile on real Chrome.
    Best-effort click challenge widgets; do NOT exit immediately.
    Return 'CLOUDFLARE' if still stuck, else None.
    """
    started = time.monotonic()
    saw = False
    last_click = 0.0
    while time.monotonic() - started < max_s:
        url = await page_url(page)
        text = await page_text(page, 500)
        if not is_cloudflare(url, text):
            if saw:
                print(f"  CF cleared after {time.monotonic()-started:.0f}s", flush=True)
            return None
        saw = True
        elapsed = time.monotonic() - started
        print(f"  CF/Turnstile… {elapsed:.0f}s (请在 Chrome 完成验证若卡住)", flush=True)
        if elapsed - last_click >= 8.0:
            if await try_click_challenge_widgets(page):
                print("  tried challenge widget click", flush=True)
            last_click = elapsed
        await asyncio.sleep(1.5)
    url = await page_url(page)
    text = await page_text(page, 500)
    if is_cloudflare(url, text):
        return "CLOUDFLARE"
    return None


def terms_kind_is_checkbox(kind: str) -> bool:
    """True only for real terms checkboxes.

    ``checkbox`` = a native input; ``wrap`` = an element containing one;
    ``role`` = a custom role=checkbox/aria-checked element. Everything else
    (bare text, links) is ``skip`` — e.g. mofas's "我已阅读并同意用户协议"
    span is a link that opens /user-agreement in a new tab.
    """
    return kind in ("checkbox", "wrap", "role")


async def check_terms(page) -> int:
    """Must run BEFORE LinuxDO. Only terms/privacy checkboxes — never links, never twice."""
    hits = 0
    clicked: set[str] = set()
    for sel in TERMS_CLICK_SELECTORS:
        try:
            loc = page.locator(sel)
            count = min(await loc.count(), 4)
            for i in range(count):
                item = loc.nth(i)
                try:
                    if not await item.is_visible(timeout=250):
                        continue
                    aria = await item.get_attribute("aria-checked")
                    if aria == "true":
                        continue
                    kind = await item.evaluate(
                        """(el) => {
                          if (el.tagName === 'A') return 'skip';
                          if (el.tagName === 'INPUT' && el.type === 'checkbox') return 'checkbox';
                          if (el.querySelector('input[type="checkbox"]')) return 'wrap';
                          if (el.getAttribute('role') === 'checkbox' || el.getAttribute('aria-checked') !== null) return 'role';
                          return 'skip';
                        }"""
                    )
                    if not terms_kind_is_checkbox(kind):
                        continue
                    # evaluate() cannot hand back a DOM node (it serializes to
                    # 'ref: <Node>' as a str), so resolve the inner checkbox via
                    # locator instead — otherwise is_checked() raises AttributeError.
                    if kind == "checkbox":
                        boxloc = item
                    else:
                        boxloc = item.locator('input[type="checkbox"]')
                    if await boxloc.count():
                        if await boxloc.first.is_checked():
                            continue
                        key = await boxloc.first.evaluate("(el) => el.outerHTML.slice(0, 160)")
                    else:
                        key = await item.evaluate("(el) => el.outerHTML.slice(0, 160)")
                    if key in clicked:
                        continue
                    clicked.add(key)
                    await item.click(timeout=1200, force=True)
                    hits += 1
                    await asyncio.sleep(0.15)
                except Exception:
                    continue
        except Exception:
            continue

    # Checkbox path: only if nearby label/text looks like terms (no blanket check-all)
    try:
        boxes = page.locator('input[type="checkbox"]')
        n = min(await boxes.count(), 12)
        for i in range(n):
            box = boxes.nth(i)
            try:
                if await box.is_checked():
                    continue
                nearby = ""
                try:
                    nearby = await box.evaluate(
                        """(el) => {
                          const bits = [];
                          const lab = el.closest('label');
                          if (lab) bits.push(lab.innerText || '');
                          const wrap = el.closest('.ant-checkbox-wrapper, .el-checkbox, .n-checkbox, [class*="checkbox"]');
                          if (wrap) bits.push(wrap.innerText || wrap.getAttribute('aria-label') || '');
                          if (el.getAttribute('aria-label')) bits.push(el.getAttribute('aria-label'));
                          if (el.parentElement) bits.push(el.parentElement.innerText || '');
                          return bits.join(' ').slice(0, 200);
                        }"""
                    )
                except Exception:
                    nearby = ""
                if not re.search(r"协议|同意|条款|隐私|Terms|Privacy|我已阅读|已阅读", nearby or "", re.I):
                    continue
                try:
                    await box.check(timeout=800, force=True)
                    hits += 1
                    continue
                except Exception:
                    pass
                await box.evaluate(
                    """(el) => {
                        if (el.checked) return false;
                        el.click();
                        el.checked = true;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return true;
                    }"""
                )
                hits += 1
            except Exception:
                continue
    except Exception:
        pass

    try:
        extra = await page.evaluate(
            """() => {
            let n = 0;
            const isTerms = (s) => /协议|同意|条款|隐私|Terms|Privacy|我已阅读|已阅读/i.test(s || '');
            document.querySelectorAll('[role="checkbox"], [role="switch"], .ant-checkbox-wrapper, .el-checkbox, .n-checkbox, label').forEach(el => {
              const t = (el.innerText || el.getAttribute('aria-label') || '').trim();
              if (!t || t.length > 200 || !isTerms(t)) return;
              if (el.tagName === 'LABEL') {
                if (!el.querySelector('input[type="checkbox"]') && !el.getAttribute('for')) return;
                if (el.querySelector('a')) return;
              }
              if (el.getAttribute('aria-checked') === 'true') return;
              if (el.classList && (el.classList.contains('is-checked') || String(el.className).includes('checked'))) return;
              try { el.click(); n++; } catch (e) {}
            });
            // Only terms-adjacent native checkboxes (never blanket all boxes)
            document.querySelectorAll('input[type="checkbox"]').forEach(cb => {
              if (cb.checked || cb.disabled) return;
              const lab = cb.closest('label');
              const wrap = cb.closest('.ant-checkbox-wrapper, .el-checkbox, .n-checkbox, [class*="checkbox"]');
              const blob = [
                (lab && lab.innerText) || '',
                (wrap && (wrap.innerText || wrap.getAttribute('aria-label'))) || '',
                cb.getAttribute('aria-label') || '',
                (cb.parentElement && cb.parentElement.innerText) || '',
              ].join(' ');
              if (!isTerms(blob)) return;
              try {
                cb.click();
                cb.checked = true;
                cb.dispatchEvent(new Event('input', { bubbles: true }));
                cb.dispatchEvent(new Event('change', { bubbles: true }));
                n++;
              } catch (e) {}
            });
            return n;
        }"""
        )
        if isinstance(extra, int):
            hits += extra
    except Exception:
        pass

    if hits:
        await asyncio.sleep(0.4)
    return hits


# Bare-token anchor selectors: the text carries only "LinuxDO" / "Linux DO" /
# "Linux.do" / "Continue with Linux". These also match unrelated chrome and nav
# links, so they need an intent check on top of the href check. Selectors that
# spell out a login action ("使用 LinuxDO 继续", ...) are unambiguous and skip it.
_LINUXDO_BARE_ANCHORS = frozenset({
    'a:has-text("LinuxDO")',
    'a:has-text("Linux DO")',
    'a:has-text("Linux.do")',
    'a:has-text("Continue with Linux")',
})

# Textual evidence that an element starts a login instead of being a nav item
# (jianzhile 2026-10-23 live probe: "Linux.DO Credit 兑换" -> /console/linuxdo-credit).
_LINUXDO_LOGIN_WORDS = (
    "登录", "登陆", "继续", "授权", "绑定", "关联",
    "sign in", "signin", "log in", "login", "continue",
    "authorize", "approve", "connect",
)

# Destinations that plausibly initiate OAuth even when the anchor text is bare.
_LINUXDO_OAUTH_INIT_RE = re.compile(
    r"oauth|authorize|(?:^|/)auth(?:/|$)|login|signin|sign-in|sso|callback",
    re.I,
)

# How many DOM matches of a selector to inspect before giving up. Chrome and a
# real CTA can share the same bare text; scanning past the first match stops a
# chrome link that sorts first from hiding the real CTA behind it.
_LINUXDO_CTA_SCAN_LIMIT = 5


def _linuxdo_own_host(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return h == "linux.do" or h.endswith(".linux.do")


def _linuxdo_handler_href(href: str) -> bool:
    """True for hrefs that carry no destination (JS-only / same-page anchors)."""
    h = (href or "").strip()
    return not h or h.startswith("#") or h.lower().startswith("javascript:")


def _linuxdo_site_root_href(href: str) -> bool:
    """True when a href points at the site's home page (a logo/brand link)."""
    h = (href or "").strip()
    if _linuxdo_handler_href(h):
        return False
    try:
        path = (urlparse(h).path or "").lower().rstrip("/")
    except Exception:
        return False
    return path in {"", "/index", "/index.html", "/home", "index", "index.html"}


async def _linuxdo_page_context(page) -> tuple[str, bool]:
    """Return ``(base_url, on_auth_page)`` for the current document.

    Bare-token anchors are only suspicious when the page is not asking for a
    login. On a login/auth surface every non-chrome anchor is a plausible SSO
    entry — some sites route it through a path that names neither oauth nor
    login (e.g. ``/linuxdo``) — so the intent gate stays off there and the
    href destination guard alone decides.
    """
    try:
        base = await page_url(page)
    except Exception:
        base = ""
    try:
        on_auth = is_auth_page_url(base)
    except Exception:
        on_auth = False
    if not on_auth:
        try:
            on_auth = looks_logged_out(await page_text(page, 400))
        except Exception:
            on_auth = False
    return base, on_auth


def _linuxdo_cta_destination_ok(href: str, base_url: str) -> bool:
    """Whether a matched LINUXDO_SELECTORS candidate may be clicked as a CTA.

    LINUXDO_SELECTORS deliberately carries broad text matchers ("Linux DO",
    "LinuxDO", "Linux.do"). LINUX DO's own pages render chrome links with that
    exact text — the authorize page's nav brand (``<a href="/">LINUX DO
    Connect</a>``) and footer (``<a href="https://linux.do">LINUX DO</a>``), plus
    the account dashboard at ``connect.linux.do/``. force-clicking one of those
    navigates away from the OAuth authorize UI onto the account page and drops
    the confirm step. 2026-10-22: 22 nav-brand hits and tabs stranded on
    https://connect.linux.do/ across fengwind/landppt/pool/67/pipiwangcom.

    A real CTA never targets LINUX DO's own chrome. On a linux.do host only the
    OAuth authorize endpoint is allowed; empty or handler-only hrefs (a site's
    own button rendered as ``<a href="#" onclick=...>``) stay allowed.

    Unparseable hrefs fail open by design: a real CTA is never unparseable, and
    refusing would turn a markup quirk into NO_BUTTON. Intent for bare-text
    anchors is enforced separately by ``_linuxdo_bare_anchor_ok``.
    """
    if _linuxdo_handler_href(href):
        return True
    try:
        parsed = urlparse(urljoin(base_url or "", href.strip()))
    except Exception:
        return True
    if not _linuxdo_own_host(parsed.hostname or ""):
        return True
    path = (parsed.path or "").lower()
    return "oauth2/authorize" in path or path.endswith("/oauth/authorize")


def _linuxdo_bare_anchor_ok(sel: str, text: str, href: str, on_auth_page: bool = False) -> bool:
    """Bare-token anchors must prove login intent.

    The href guard only rejects LINUX DO's own hosts. A site's own nav link can
    still carry the bare text ("Linux.DO Credit 兑换" -> /console/linuxdo-credit)
    and would be clicked as if it were the SSO CTA. Accept such an anchor only
    when its text names a login action or its destination looks like an OAuth
    entry point. Handler-only anchors are rejected here: with bare text and no
    destination there is nothing left to prove intent, and clicking one is
    exactly the chrome misclick this guards against.

    ``on_auth_page`` disables the gate: on a page that is itself asking for a
    login, a bare-token anchor is the SSO entry by default. Two shapes stay
    rejected even there — handler-only hrefs (nothing proves intent) and site
    root hrefs (``<a href="/">LinuxDO</a>`` is a logo, not a login button).
    """
    if sel not in _LINUXDO_BARE_ANCHORS:
        return True
    if any(word in (text or "").lower() for word in _LINUXDO_LOGIN_WORDS):
        return True
    if _linuxdo_handler_href(href):
        return False
    if on_auth_page:
        return not _linuxdo_site_root_href(href)
    try:
        parsed = urlparse(urljoin("https://placeholder.invalid/", href.strip()))
    except Exception:
        return False
    return bool(_LINUXDO_OAUTH_INIT_RE.search(parsed.path or ""))


async def _linuxdo_cta_candidate(page, sel: str, timeout_each: int, base_url=None,
                                 on_auth_page: bool = False):
    """Return (locator, skipped_any) for the first *allowed* `sel` match.

    Scans up to _LINUXDO_CTA_SCAN_LIMIT visible matches instead of only the
    first: a chrome link can sort before the real CTA under the same bare
    selector, and stopping at ``.first`` would report NO_BUTTON.
    """
    try:
        locs = page.locator(sel)
        total = int(await locs.count())
    except Exception:
        return None, False
    if base_url is None:
        base_url = await page_url(page)
    skipped = False
    for i in range(min(total, _LINUXDO_CTA_SCAN_LIMIT)):
        try:
            loc = locs.nth(i)
            if not await loc.is_visible(timeout=timeout_each):
                continue
        except Exception:
            continue
        try:
            href = await loc.get_attribute("href") or ""
        except Exception:
            href = ""
        try:
            text = (await loc.inner_text() or "").strip()
        except Exception:
            text = ""
        if _linuxdo_cta_destination_ok(href, base_url) and _linuxdo_bare_anchor_ok(
            sel, text, href, on_auth_page
        ):
            return loc, skipped
        skipped = True
    return None, skipped


def _linuxdo_page_host(base_url: str) -> str:
    try:
        return urlparse(base_url or "").hostname or ""
    except Exception:
        return ""


async def has_linuxdo_cta(page) -> bool:
    try:
        host = _linuxdo_page_host(await page_url(page))
    except Exception:
        host = ""
    if _linuxdo_own_host(host):
        # LINUX DO-hosted pages (authorize UI, account dashboard) carry their
        # own "Linux DO" chrome links; they are never an origin login CTA.
        return False
    base_url, on_auth_page = await _linuxdo_page_context(page)
    for sel in LINUXDO_SELECTORS:
        loc, _skipped = await _linuxdo_cta_candidate(
            page, sel, 250, base_url, on_auth_page
        )
        if loc is not None:
            return True
    return False


async def click_linuxdo_cta(page, timeout_each: int = 1200) -> str | None:
    """Click the first LINUX DO login CTA whose destination and intent are safe.

    Skips LINUX DO's own chrome/dashboard links and bare-text nav links instead
    of force-clicking them, so the SSO flow cannot be hijacked onto
    connect.linux.do account pages or a site's own unrelated pages.
    """
    try:
        host = _linuxdo_page_host(await page_url(page))
    except Exception:
        host = ""
    if _linuxdo_own_host(host):
        # Structural guard: on LINUX DO's own pages nothing is an origin CTA.
        # The destination whitelist already blocks them; this keeps a future
        # widening of the bare-text gate from ever re-enabling the misclick.
        print("  skip LinuxDO CTA scan (on linux.do host)", flush=True)
        return None
    base_url, on_auth_page = await _linuxdo_page_context(page)
    for sel in LINUXDO_SELECTORS:
        loc, skipped = await _linuxdo_cta_candidate(
            page, sel, timeout_each, base_url, on_auth_page
        )
        if loc is None:
            if skipped:
                print(f"  skip LinuxDO CTA {sel} (LINUX DO chrome/dashboard link)", flush=True)
            continue
        try:
            await loc.click(timeout=3000, force=True)
            return sel
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# SSO
# ---------------------------------------------------------------------------

def is_linuxdo_authorize_url(url: str) -> bool:
    """Only LinuxDO-owned OAuth *authorize* pages.

    The host must be linux.do or a *.linux.do subdomain AND the path must carry
    an authorize segment. Without the path check, any resident linux.do tab
    (a topic page like https://linux.do/t/topic/…/n, the home page, a user
    profile) is misclassified as the authorization UI. try_linuxdo_sso's main
    loop then breaks on that resident tab before reaching the real
    connect.linux.do/oauth2/authorize tab, clicks AUTHORIZE_SELECTORS on a page
    with no 「允许」 button, and every SSO site times out with
    saw_linuxdo=True / authorize:0.
    """
    try:
        parsed = urlparse(url or "")
    except Exception:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not (host == "linux.do" or host.endswith(".linux.do")):
        return False
    path = (parsed.path or "").lower()
    return "authorize" in path


def is_github_authorize_url(url: str) -> bool:
    """GitHub-owned OAuth *authorize* pages only.
    The host must be github.com or a *.github.com subdomain AND the path must
    carry an authorize segment (`/login/oauth/authorize`). Without the path
    check, any resident github.com tab (a repo page, the home page) would be
    misclassified as the authorization UI and AUTHORIZE_SELECTORS could click
    an unrelated button.
    """
    try:
        parsed = urlparse(url or "")
    except Exception:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not (host == "github.com" or host.endswith(".github.com")):
        return False
    path = (parsed.path or "").lower()
    return "authorize" in path


def sso_terminal_page_status(text: str, url: str) -> str | None:
    """Map deterministic OAuth-path failures without waiting for SSO timeout."""
    block = classify_page_block(text, url)
    if block and block[0] == "upstream_unavailable":
        return "UPSTREAM_UNAVAILABLE"
    return None


def _sso_origin_matches(origin_host: str, url: str) -> bool:
    """SSO 回跳判定:解析 URL 后比较 netloc,绝不做子串匹配(短 host 会误配其它域)。"""
    if not origin_host:
        return False
    u = url if "//" in url else "https://" + url
    try:
        return urlparse(u).netloc.lower() == origin_host.lower()
    except Exception:
        return False


async def try_linuxdo_sso(page, origin_host: str = "", browser=None) -> str:
    """
    Full SSO:
      1) overlay off
      2) wait CTA (no instant NO_BUTTON)
      3) check terms
      4) click LinuxDO
      5) long wait authorize/redirect/CF  — never return in a few seconds after click
      6) finally close oauth popups opened during this SSO
    """
    try:
        await asyncio.wait_for(page.evaluate(OVERLAY_ZAPPER_JS), timeout=5.0)
    except Exception:
        pass

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return "CLOUDFLARE"

    # 若 gate page 本身已是 connect.linux.do 授权页(站点未登录自动重定向直落 OAuth),
    # 不要再找/点 origin CTA:LINUXDO_SELECTORS 的裸文本会命中授权页自身 nav-brand
    # (「LINUX DO Connect」→ /)把流程导航到账号详情页。直接进主循环点「允许」。
    page_is_authorize = is_linuxdo_authorize_url(await page_url(page))
    if page_is_authorize:
        print("  LinuxDO: page already on authorize UI; skipping origin CTA", flush=True)
    else:
        _, found = await wait_for_any_visible(page, LINUXDO_SELECTORS, CTA_WAIT_S)
        if found == "CLOUDFLARE":
            cf = await wait_out_cloudflare(page, CF_WAIT_S)
            if cf:
                return "CLOUDFLARE"
            _, found = await wait_for_any_visible(page, LINUXDO_SELECTORS, 8.0)

        if found is None:
            login_clicked = await click_first_visible(page, LOGIN_SELECTORS, timeout_each=700)
            if login_clicked:
                print(f"  opened login via {login_clicked}", flush=True)
                await wait_text_ready(page, 30, 10)
                await asyncio.sleep(1.0)
                cf = await wait_out_cloudflare(page, CF_WAIT_S)
                if cf:
                    return "CLOUDFLARE"
                _, found = await wait_for_any_visible(page, LINUXDO_SELECTORS, CTA_WAIT_S)
            if found is None or found == "CLOUDFLARE":
                return "NO_BUTTON"

        hits = await check_terms(page)
        print(f"  terms_hits={hits}", flush=True)
        await asyncio.sleep(0.45)

    pre_ids = page_ids(browser) if browser is not None else set()
    pre_ids.add(id(page))
    sso_root_target_id = await page_cdp_target_id(page)
    before_targets = sso_target_snapshot(browser)
    popup_pages: dict[int, Any] = {}
    popup_tracker = register_sso_popup_tracker(page, popup_pages)

    async def _sso_cleanup():
        if browser is None or not sso_root_target_id:
            return
        await close_extra_pages(
            browser,
            pre_ids,
            keep_page=page,
            owned_root_target_id=sso_root_target_id,
        )

    if page_is_authorize:
        # The page already IS the authorize UI; the main loop will click the
        # 「允许」 approve link. Never hunt for an origin CTA here.
        clicked = "already-on-authorize"
        print(f"  SSO targets before click: {before_targets}", flush=True)
        print(f"  clicked LinuxDO: {clicked}", flush=True)
    else:
        await wait_turnstile_token(page)
        clicked = await click_linuxdo_cta(page, timeout_each=1200)
        if not clicked:
            await check_terms(page)
            await asyncio.sleep(0.4)
            clicked = await click_linuxdo_cta(page, timeout_each=1500)
        if not clicked:
            return "NO_BUTTON"

        print(f"  SSO targets before click: {before_targets}", flush=True)
        print(f"  clicked LinuxDO: {clicked}", flush=True)
    click_t0 = time.monotonic()

    try:
        await asyncio.sleep(2.5)

        active = page
        deadline = time.monotonic() + SSO_TIMEOUT_S
        saw_linuxdo = False
        authorize_clicks = 0
        cloudflare_since = None
        reclicked = False

        while time.monotonic() < deadline:
            try:
                if browser is not None:
                    for ctx in browser.contexts:
                        for p in list(ctx.pages):
                            try:
                                u = (p.url or "").lower()
                            except Exception:
                                continue
                            if is_linuxdo_authorize_url(u):
                                active = p
                                saw_linuxdo = True
                                break
                            if id(p) not in pre_ids and u and u != "about:blank":
                                if any(k in u for k in ("oauth", "authorize", "connect", "login", "sign")):
                                    active = p
                                # OAuth 授权点完后常在新 tab 秒回原站点(如 agentrouter
                                # 回 /console/personal),authorize 页随之关闭。回跳页 URL
                                # 不含 oauth/authorize/connect/login/sign,旧选页逻辑选不到,
                                # active 停在已关的 authorize 页 → 死磕 closed 直到超时。
                                # 已 saw_linuxdo 或点过 authorize 后,把指向 origin_host 的新
                                # tab 也纳入候选(优先级低于 authorize 页)。
                                # 2026-08-26 smoke4 实证 linuxdo 回跳 agentrouter 漏判根因。
                                elif (saw_linuxdo or authorize_clicks) and origin_host and origin_host in u:
                                    active = p
                        if saw_linuxdo:
                            break
                for pp in list(popup_pages.values()):
                    try:
                        u = (pp.url or "").lower()
                    except Exception:
                        continue
                    if is_linuxdo_authorize_url(u):
                        active = pp
                        saw_linuxdo = True
                        break
            except Exception:
                pass

            await asyncio.sleep(SSO_POLL_S)
            try:
                url = await page_url(active)
                text = await page_text(active, 900)
            except Exception:
                # active 页可能在 OAuth 跳转中被关掉(如 authorize 页点完「允许」
                # 后站点把该 tab 关了)。死磕已关的 active 会一直抛「Target page,
                # context or browser has been closed」直到超时,漏判回跳。
                # 回退到 gate page,下一轮开头的目标重扫会重新选 active。
                # 2026-08-26 smoke4 实证 linuxdo=FAIL 根因即此(点「允许」后 ×9 closed)。
                if active is not page:
                    try:
                        await page_url(page)
                        active = page
                    except Exception:
                        pass
                continue

            if hasattr(active, "is_closed") and active.is_closed():
                if active is not page:
                    active = page
                continue

            lower_url = url.lower()
            elapsed = time.monotonic() - click_t0

            terminal_status = sso_terminal_page_status(text, url)
            if terminal_status:
                return terminal_status

            if is_cloudflare(url, text):
                if cloudflare_since is None:
                    cloudflare_since = time.monotonic()
                    print("  CF on OAuth path…", flush=True)
                if time.monotonic() - cloudflare_since > CF_WAIT_S:
                    remain = MIN_DWELL_AFTER_SSO_CLICK_S - (time.monotonic() - click_t0)
                    if remain > 0:
                        await asyncio.sleep(remain)
                    return "CLOUDFLARE"
                continue
            cloudflare_since = None

            # authorize only on oauth host — avoid misclick origin "Continue"
            if is_linuxdo_authorize_url(lower_url):
                saw_linuxdo = True
                await check_terms(active)
                auth = await click_first_visible(active, AUTHORIZE_SELECTORS, timeout_each=1000)
                if auth:
                    authorize_clicks += 1
                    print(f"  authorize: {auth}", flush=True)
                    await asyncio.sleep(5.0)
                else:
                    await asyncio.sleep(1.5)
                continue

            if saw_linuxdo and _sso_origin_matches(origin_host, lower_url):
                await wait_text_ready(active, 40, 12)
                text2 = await page_text(active, 900)
                if not looks_logged_out(text2):
                    remain = MIN_DWELL_AFTER_SSO_CLICK_S - (time.monotonic() - click_t0)
                    if remain > 0:
                        await asyncio.sleep(remain)
                    return "OK"
                continue

            parsed_path = ""
            try:
                parsed_path = urlparse(lower_url).path
            except Exception:
                pass
            is_login_path = any(s in parsed_path for s in ("/sign-in", "/signin", "/login", "/auth"))

            if any(k in text for k in ("退出登录", "退出", "登出", "Logout", "个人中心", "钱包管理")):
                if text and not looks_logged_out(text) and not is_login_path:
                    remain = MIN_DWELL_AFTER_SSO_CLICK_S - (time.monotonic() - click_t0)
                    if remain > 0:
                        await asyncio.sleep(remain)
                    return "OK"

            if text and not looks_logged_out(text) and not is_login_path and any(
                k in parsed_path for k in ("profile", "console", "personal", "wallet", "check-in", "checkin", "dashboard")
            ):
                if saw_linuxdo or authorize_clicks or (_sso_origin_matches(origin_host, lower_url) and not is_login_path):
                    remain = MIN_DWELL_AFTER_SSO_CLICK_S - (time.monotonic() - click_t0)
                    if remain > 0:
                        await asyncio.sleep(remain)
                    return "OK"

            if looks_logged_out(text) and not saw_linuxdo and not reclicked and 18 < elapsed < 24:
                reclicked = True
                print("  re-click LinuxDO (OAuth not started)", flush=True)
                await check_terms(active)
                await click_linuxdo_cta(active, timeout_each=800)

        remain = MIN_DWELL_AFTER_SSO_CLICK_S - (time.monotonic() - click_t0)
        if remain > 0:
            await asyncio.sleep(remain)
        after_targets = sso_target_snapshot(browser)
        print(
            f"  SSO timeout: saw_linuxdo={saw_linuxdo} popup_events={popup_tracker['events']} "
            f"targets_before={before_targets} targets_after={after_targets}",
            flush=True,
        )
        return "TIMEOUT"
    finally:
        await _sso_cleanup()


async def maybe_sso_if_needed(
    page, force: bool = False, browser=None, allow_linuxdo: bool = True
) -> str | None:
    # allow_linuxdo=False:调用方明确禁止 LinuxDO SSO(如 leileihog,用户要求
    # 一律用站内账密登录)。此时连「授权页点允许」都不做,统一返回 NO_BUTTON,
    # 让上层 _attempt_account_login_then_reload 用账密兜底;账密也失败就如实
    # 报 auth_required。同时按 host 兜底判断,防止调用方漏传参数。
    cur_url = await page_url(page)
    try:
        _sso_host = urlparse(cur_url).netloc
    except Exception:
        _sso_host = ""
    if not allow_linuxdo or is_leileihog_site(_sso_host):
        if not allow_linuxdo:
            print("  LinuxDO SSO disabled for this site: account/password only", flush=True)
        return "NO_BUTTON"

    # 站点把未登录访问直接重定向到 connect.linux.do/oauth2/authorize 时,
    # page 已是授权页:直接点「允许」完成授权(勿再找 origin CTA)。
    if is_linuxdo_authorize_url(cur_url):
        print("  already on LinuxDO authorize page; approving directly", flush=True)
        used = await _approve_linuxdo_authorize(page)
        return "OK" if used else "TIMEOUT"

    text = await page_text(page, 900)
    cta = await has_linuxdo_cta(page)
    logged_out = looks_logged_out(text)

    if not force and not logged_out and not cta:
        return None

    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return "CLOUDFLARE"

    host = ""
    try:
        host = urlparse(await page_url(page)).netloc
    except Exception:
        pass

    if not cta:
        if not logged_out and not force:
            return None
        if force and not logged_out:
            _, found = await wait_for_any_visible(page, LINUXDO_SELECTORS, 4.0)
            if found is None:
                return "NO_BUTTON"

    return await try_linuxdo_sso(page, origin_host=host, browser=browser)


async def try_github_oauth(page, timeout: float = SSO_TIMEOUT_S, browser=None, return_host: str = "agentrouter.org") -> str:
    """GitHub OAuth authorization handoff (仿 try_linuxdo_sso 模式).

    Called AFTER the site CTA pointed us at github.com/oauth/authorize. The
    staging Chrome profile (9222) usually holds GitHub cookies; this flow only
    clicks through the authorization page. It deliberately NEVER fills GitHub
    username/password — an unauthenticated GitHub session reports AUTH_REQUIRED,
    and the operator signs GitHub into 9222 manually first.

    Returns "OK" when the authorize button was clicked (or the authorize page
    redirect back to an authenticated origin), "AUTH_REQUIRED" when the user is
    not logged into GitHub (login form shown) and account/password can't be
    filled here, "CLOUDFLARE" on a CF wall, and "TIMEOUT" otherwise. All
    non-OK returns are failures; never treat them as a successful sign-in.
    """
    deadline = time.monotonic() + float(timeout)
    saw_authorize = False
    authorize_clicks = 0
    cloudflare_since = None
    pre_ids = page_ids(browser) if browser is not None else set()
    pre_ids.add(id(page))
    github_root_target_id = await page_cdp_target_id(page) if browser is not None else None

    async def _gh_loop() -> str:
        nonlocal saw_authorize, authorize_clicks, cloudflare_since
        while time.monotonic() < deadline:
            cur = page
            try:
                if browser is not None:
                    for ctx in browser.contexts:
                        for p in list(ctx.pages):
                            try:
                                if is_github_authorize_url(p.url or ""):
                                    cur = p
                                    break
                            except Exception:
                                continue
            except Exception:
                pass

            try:
                text = await page_text(cur, 900)
                url = await page_url(cur)
            except Exception:
                text, url = "", ""

            lower_url = url.lower()

            if is_cloudflare(url, text):
                if cloudflare_since is None:
                    cloudflare_since = time.monotonic()
                    print("  GitHub OAuth: CF …", flush=True)
                if time.monotonic() - cloudflare_since > CF_WAIT_S:
                    return "CLOUDFLARE"
                await asyncio.sleep(SSO_POLL_S)
                continue
            cloudflare_since = None

            if is_github_authorize_url(lower_url):
                saw_authorize = True
                # 未登录 GitHub:authorize 页会内嵌 GitHub 登录表单,绝不会出现
                # Authorize/Allow 按钮。先退 aground,避免把登录表单当授权页磨蹭。
                if _is_github_login_page(text, lower_url):
                    return "AUTH_REQUIRED"
                auth = await click_first_visible(cur, GITHUB_AUTHORIZE_SELECTORS, timeout_each=1000)
                if auth:
                    authorize_clicks += 1
                    print(f"  GitHub authorize: {auth}", flush=True)
                    await asyncio.sleep(4.0)
                    return "OK"
                # 授权页出现了但没点到 Authorize → 继续轮询(偶尔按钮延迟渲染)
                await asyncio.sleep(1.5)
                continue

            # 站点回跳(非未登录态)且确实走过了授权页 → 视为授权完成
            if saw_authorize and not looks_logged_out(text):
                return "OK"

            # GitHub 已登录时授权页常一闪即回跳,SSO_POLL_S 轮询未必抓到 authorize
            # URL,saw_authorize 永不为 True → 旧逻辑超时。且 OAuth 常在新 tab 打开
            # 完成回跳(原 gate page 仍停在 /login 未登录态),只看 cur 会漏判。
            # 故遍历所有 page:任一已落回目标站点(return_host,且非 GitHub 登录表单、
            # 非未登录态)→ 视为授权完成回跳。
            # 实证:2026-08-26 smoke 点「使用 GitHub 继续」后新 tab 秒回 agentrouter
            # /console/token(已登录),原 page 仍在 /login,旧逻辑超时。
            # 收紧:必须回跳到目标站点本身,否则像 base64.us 这种早先开着
            # 的无关已登录标签页会被误判成 OAuth 回跳成功(2026-08-26 smoke4 实证
            # 误报 OK,实则 GitHub terms_hits=0 没签到)。
            # return_host 参数化:agentrouter 传 agentrouter.org(默认),tabitoken 传 tabitoken.com。
            if browser is not None:
                for ctx in browser.contexts:
                    for tp in list(ctx.pages):
                        try:
                            tu = (tp.url or "").lower()
                            if return_host not in tu:
                                continue
                            tt = await page_text(tp, 600)
                        except Exception:
                            continue
                        if (
                            not is_github_authorize_url(tu)
                            and not _is_github_login_page(tt, tu)
                            and not looks_logged_out(tt)
                        ):
                            print(f"  GitHub OAuth: 回跳 {return_host} 已登录态 {tu[:60]},视为授权完成", flush=True)
                            return "OK"

            # 落到 GitHub 登录表单 → 绝不填账密,AUTH_REQUIRED
            if _is_github_login_page(text, lower_url):
                return "AUTH_REQUIRED"

            await asyncio.sleep(SSO_POLL_S)

        # 授权页出现过但没点成功 → 诚实报 AUTH_REQUIRED/TIMEOUT,不误报 OK
        if saw_authorize and authorize_clicks == 0:
            return "AUTH_REQUIRED"
        return "TIMEOUT"

    try:
        return await _gh_loop()
    finally:
        if browser is not None and github_root_target_id:
            try:
                await close_extra_pages(
                    browser, pre_ids, keep_page=page,
                    owned_root_target_id=github_root_target_id,
                )
            except Exception:
                pass


def _is_github_login_page(text: str, url: str = "") -> bool:
    """'GitHub 登录表单' 判别——识别后返回 AUTH_REQUIRED,绝不代填账密。

    Strict: on `github.com/login/oauth/authorize` the user may be asked to
    sign in first (GitHub's own login form) or presented the authorize
    button. Only text/URLs that unambiguously describe a GitHub credential
    form qualify — the site's own 登录 header (which contains 密码 because of
    a sign-in dropdown) must NOT cause a false AUTH_REQUIRED.

    ⚠️ 域名守卫:必须先确认页面属于 GitHub 域(github.com / *.github.com)。
    2026-08-26 tabitoken 实测踩坑:tabitoken 自身登录页(/sign-in)同样含「用户名
    或电子邮件」+「密码」文本,旧逻辑(纯文本匹配、无域名守卫)把 tabitoken 登录
    卡误判成 GitHub 登录表单 → try_github_oauth 首轮就 AUTH_REQUIRED,即使 CTA
    网页本可正常跳转 OAuth。非 GitHub 域任何 URL 一律不判(返回 False),让流程
    继续轮询,直到真落到 github.com/login/oauth/authorize。
    """
    t = text or ""
    u = (url or "").lower()
    # 域名守卫:非 GitHub 域绝不判登录表单(tabitoken/sign-in 自带「用户名或邮箱+密码」
    # 文本,旧纯文本匹配会误判成 GitHub 登录表单)。is_github_authorize_url 同款域解析。
    try:
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower().rstrip(".")
    except Exception:
        host = ""
    if not (host == "github.com" or host.endswith(".github.com")):
        return False
    if "sign in to github" in t.lower():
        return True
    if "sign in · github" in t.lower():  # GitHub login page title
        return True
    if ("用户名或电子邮件" in t or "账号或邮箱" in t) and "密码" in t:
        return True
    if "sign in" in u and ("password" in u or "login" in u):
        return True
    return False


# Post-submit login verification: poll instead of one-shot (slow SPA redirects).
LOGIN_VERIFY_POLL_S = 0.6
LOGIN_VERIFY_TIMEOUT_S = 8.0


async def try_account_login_if_needed(
    page,
    adapter,
    *,
    _get_credential=None,
    _fill_first_visible=None,
) -> str:
    """Try account+password login for sites with no OAuth (纯账密站).

    Returns 'OK' | 'NO_BUTTON' | 'NO_CREDENTIAL' | 'FAIL'.
    Only attempts when (a) the site has registered credentials in the vault doc
    AND (b) the page currently shows a password input. Never prints the password.

    Gating order matters: no credential → NO_CREDENTIAL without touching the page
    (so unregistered sites never get a password box probed / risk no misfill).

    _get_credential / _fill_first_visible are sync/async injection seams for tests;
    production uses get_account_credential (sync) and fill_first_visible (async).
    """
    get_cred = _get_credential or get_account_credential
    fill = _fill_first_visible or fill_first_visible

    creds = get_cred(getattr(adapter, "name", "") or "")
    if not creds:
        return "NO_CREDENTIAL"

    # Probe for a password field (strong signal of a real account+password form).
    # 注意: 有的 New API 系把密码框渲染成 type=text(name=password)(columbina
    # 2026-08-26 inspect: input[name=password] type=text)。若只认 type=password
    # 会漏掉该站 → 用 input[name='password'] 兜底(type=text 也命中)。
    try:
        pw_loc = page.locator("input[type='password']").first
        pw_visible = await pw_loc.is_visible(timeout=1000)
        if not pw_visible:
            pw_loc = page.locator("input[name='password']").first
            pw_visible = await pw_loc.is_visible(timeout=1000)
    except Exception:
        pw_visible = False
    if not pw_visible:
        return "NO_BUTTON"

    account, password = creds[0], creds[1]
    acct_sel = await fill(page, ACCOUNT_FIELD_SELECTORS, account)
    pw_sel = await fill(page, PASSWORD_FIELD_SELECTORS, password)
    if acct_sel is None or pw_sel is None:
        return "FAIL"  # password box existed but account/password field missing

    # Some clones gate the submit button behind a terms checkbox.
    try:
        await check_terms(page)
    except Exception:
        pass

    submit_sel = None
    # Some New API clones gate the login form behind Cloudflare Turnstile
    # (turnstile_check=true, e.g. ssftt 蓝鹰 N站 2026-10-24). Wait for the token
    # before submitting, else the POST is rejected. No widget → instant no-op.
    await wait_turnstile_token(page, min(TURNSTILE_TOKEN_WAIT_S, 8.0))
    # Submit: standard click first (actionability-checked) — React/Semi forms like
    # Sub2API need a real click event; force=True can fire before the handler binds
    # and the POST never goes out. Fall back to force, then native evaluate click.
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
        try:
            for sel in LOGIN_SUBMIT_SELECTORS:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=400):
                    await btn.evaluate("(el) => el.click()")
                    submit_sel = sel
                    break
        except Exception:
            pass
    if submit_sel is None:
        return "FAIL"

    # Verify login succeeded: URL leaves /login AND page no longer looks logged
    # out. SPA redirects can lag well past the first seconds (tokenrouter
    # 2026-10-23: still /login?expired=true at 2.5s, /console a few seconds
    # later) — one-shot checks return a false FAIL that strands a valid session,
    # so poll up to LOGIN_VERIFY_TIMEOUT_S instead.
    deadline = time.monotonic() + LOGIN_VERIFY_TIMEOUT_S
    while True:
        await asyncio.sleep(LOGIN_VERIFY_POLL_S)
        try:
            url = await page_url(page)
            text = await page_text(page, 600)
        except Exception:
            return "FAIL"
        if not is_auth_page_url(url) and not looks_logged_out(text):
            print(f"  account login OK for {adapter.name}", flush=True)
            return "OK"
        if time.monotonic() >= deadline:
            return "FAIL"


async def _ensure_account_logged_in(page, adapter) -> bool:
    """Pre-flight account+password login for credential-bearing sites.

    Pure-account sites (no OAuth) often 502 or hard-gate their /check-in route
    for guests, so the main goto(site_url) would bail on upstream_unavailable
    before any auth_required branch fires. For sites with registered account
    credentials, navigate to the derived /login page first and log in if a
    password form is present; if already logged in (no password box) this is a
    silent no-op. Never blocks the main flow on failure — the 4 auth_required
    sites downstream still act as fallbacks."""
    if not get_account_credential(adapter.name):
        return False
    # derive login page: adapter.login_url override, else scheme://netloc/login
    # (gemai 的 /login 404,真登录卡在 /sign-in,靠 login_url 字段 override)。
    login_url = (getattr(adapter, "login_url", "") or "").strip()
    if not login_url:
        try:
            parts = urlparse(adapter.url)
            login_url = f"{parts.scheme}://{parts.netloc}/login"
        except Exception:
            return False
    try:
        await page.goto(login_url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 40, 10)
    except Exception:
        return False
    try:
        status = await try_account_login_if_needed(page, adapter)
    except Exception:
        return False
    return status == "OK"


async def _attempt_account_login_then_reload(page, adapter, site_url: str) -> bool:
    """Account-login gate for the 4 auth_required sites in legacy_checkin_on_page.
    Returns True only when account login succeeded AND the page was reloaded onto
    site_url so the caller can fall through to normal CTA scanning. Returns False
    (no side effects beyond a failed login attempt) so the caller keeps its
    original auth_required failure path."""
    try:
        status = await try_account_login_if_needed(page, adapter)
    except Exception as exc:
        print(f"  account login error for {adapter.name}: {exc}", flush=True)
        return False
    if status != "OK":
        return False
    await asyncio.sleep(2.5)
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 40, 12)
    except Exception:
        pass
    return True


def sso_fail_msg(status: str | None) -> str:
    if not status:
        return "FAIL:not logged in (sso not attempted)"
    return f"FAIL:not logged in ({status.lower()})"


def result_from_sso_failure(status: str, adapter: str) -> CheckinResult:
    if status == "UPSTREAM_UNAVAILABLE":
        return fail_result(
            "upstream_unavailable",
            detail="SSO callback upstream unavailable",
            adapter=adapter,
            stage="auth",
        )
    return result_from_legacy(sso_fail_msg(status), adapter=adapter)


# ---------------------------------------------------------------------------
# Check-in
# ---------------------------------------------------------------------------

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
    - multi-line card with 已签到 + 今天/今日: OK
    Empty string = not a done signal (do NOT mark).
    """
    t = (lab or "").strip()
    if not t:
        return ""
    # collapse whitespace for exact-ish matches
    compact = re.sub(r"\s+", "", t)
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


async def _enabled_sign_cta_visible(page) -> bool:
    """True when an ENABLED 立即签到/立即打卡 button is on the page.

    An enabled sign CTA is the site's own declaration that today's check-in is
    still open — authoritative over any bare ``text=`` substring match (zerocat
    2026-10-27: 常驻日历说明「点选已签到日期，查看奖励」被 text=已签到 命中,
    trusted_already 盲回退把它当成已签态 → 未签日恒假 ALREADY). A genuinely
    done page flips or removes the CTA; if some site kept it enabled while
    done, the suppressed already-signal merely falls through to a click.
    """
    for sel in ('button:has-text("立即签到")', 'button:has-text("立即打卡")'):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=300) and not await loc.is_disabled():
                return True
        except Exception:
            continue
    return False


async def already_done(
    page, already_selectors: list[str], *, trusted_already: bool = False
) -> str:
    """
    Return non-empty confirm/detail signal if already checked in, else "".
    STRICT: bare enabled 「已签到」 is NOT enough.
    """
    sig = await scan_done_dom_signal(page)
    if sig:
        return sig

    text = await page_text(page, 2000)
    if "开始转动" in text:
        return ""
    if is_valid_checkin_confirm(text):
        return confirm_signal(text) or "text-confirm"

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
            if lab:
                node_sig = done_button_signal(lab, disabled)
                if node_sig:
                    return node_sig
            if trusted_already:
                # Curated adapter phrase matched a visible element — that is
                # the site's own done-state indicator (今日签到获得鸡腿N个).
                # Body confirm first; when the body carries NO business confirm
                # at all, a bare substring match must not beat an enabled sign
                # CTA (the page is declaring itself unchecked — zerocat 2026-10-27).
                body = await page_text(page, 2000)
                body_sig = confirm_signal(body)
                if body_sig:
                    return body_sig
                if await _enabled_sign_cta_visible(page):
                    continue
                return f"sel:{sel}"
            # text selectors still need body confirm for weak labels
            untrusted_body = await page_text(page, 2000)
            if is_valid_checkin_confirm(untrusted_body):
                return confirm_signal(untrusted_body) or "sel-confirm"
        except Exception:
            continue
    return ""


def is_bohe_site(site_url: str) -> bool:
    u = (site_url or "").lower()
    return "x666.me" in u or "qd.x666" in u


def is_arkengine_site(site_url: str) -> bool:
    """小鸡毛(Ark Engine 首页签到)站点判定.

    特判仅针对 game.ark717.com 首页右上角 #checkinBtn 按钮的小鸡毛签到站。
    **绝不能用宽泛的 "arkengine" 子串匹配**: 同品牌的 game.arkengine.me
    (activities/checkin 签到页、activities/wheel 幸运转盘) 是另一站点, 走通用
    browser 流程, 若被子串误判会强 route 到 ark717_checkin 而硬跳转到
    game.ark717.com(小鸡毛), 导致转盘/签到根本没在该站点执行(2026-09-04 实测
    bug: wheel 大 转盘被劫持跳小鸡毛)。
    """
    u = (site_url or "").lower()
    return "game.ark717.com" in u


# 小鸡毛 Ark Engine 专用流:签到在 game.ark717.com 首页右上角。
# 登录走 /auth/login → linux.do OAuth（共享 profile 通常已有 session）。
_ARK717_CHECKIN_URL = "https://game.ark717.com/"


async def _approve_linuxdo_authorize(page) -> str | None:
    """在 connect.linux.do/oauth2/authorize 页点「允许」。返回所用 selector 或 None。"""
    # A CF/Turnstile wall over the authorize page hides 「允许」. Callers that
    # reach this directly (maybe_sso_if_needed's authorize-page guard) would
    # otherwise time out where try_linuxdo_sso's loop clears CF first.
    try:
        if await wait_out_cloudflare(page, CF_WAIT_S):
            return None
    except Exception:
        pass
    for _ in range(2):
        if not is_linuxdo_authorize_url(await page_url(page)):
            return None
        used = await click_first_visible(page, AUTHORIZE_SELECTORS, timeout_each=1200)
        if used:
            print(f"  arkengine linuxdo 授权: {used}", flush=True)
            await asyncio.sleep(4.0)
            return used
        await asyncio.sleep(1.0)
    return None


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
    if any(k in text for k in already_markers):
        return confirmed_done_result("text-confirm", adapter=kind)

    # 找签到按钮: #checkinBtn 文本「签到+1」或「签到+N」
    sign_selectors = ['button:has-text("签到")', '#checkinBtn']
    btn, used = await wait_for_any_visible(page, sign_selectors, 12.0)
    if btn is None:
        text2 = await page_text(page, 700)
        if any(k in text2 for k in already_markers) or is_valid_checkin_confirm(text2):
            return confirmed_done_result(confirm_signal(text2) or "text-confirm", adapter=kind)
        return fail_result("no_button", detail=text2[:80], adapter=kind)

    print(f"  ark717 点击签到: {used}", flush=True)
    await btn.click(timeout=3000, force=True)
    await asyncio.sleep(2.5)

    for _ in range(10):
        text3 = await page_text(page, 800)
        if any(k in text3 for k in already_markers) or is_valid_checkin_confirm(text3):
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
    if any(k in text4 for k in already_markers) or is_valid_checkin_confirm(text4):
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


def is_agentrouter_site(site_url: str) -> bool:
    """agentrouter.org 专属站判定."""
    u = (site_url or "").lower()
    return "agentrouter.org" in u


# agentrouter 签到触发机制特殊:必须登出后重新登录一次才触发(双账号:
# GitHub OAuth + Linux.do OAuth)。不挂账密凭据;复用 staging 9222 登录态。
AGENTROUTER_SITE_URL = "https://agentrouter.org/"
# OAuth 登录入口在 /login 页(首页只有「登录/注册」普通导航,GitHub/LinuxDO
# 按钮在 /login 弹出的登录卡上,见 inspect 实证 2026-08-26)。
AGENTROUTER_LOGIN_URL = "https://agentrouter.org/login"
AGENTROUTER_TOPUP_URL = "https://agentrouter.org/console/topup"
# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
AGENTROUTER_OAUTH_RETURN_S = 2.0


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


# --------------------------------------------------------------------------
# tabitoken.com(TaBiAI / New API 系)—— 单账号(GitHub OAuth)登录即签到。
# 与 agentrouter 同类但有关键差异(2026-08-26 inspect 实证):
#   1) 单账号,仅 GitHub,无需双账号两轮登出/登录。
#   2) 登出菜单「登出」不可靠——点 [role=menuitem] 不发网络请求、cookie 不变
#      (menuitem 未绑 handler),UI 登出无效。正确登出 = 清 new_api_refresh cookie
#      (httpOnly, path=/api/user/auth) 或 POST /api/user/auth/logout。这里走
#      CDP Network.deleteCookies 精确删单 cookie(domain=tabitoken.com)。
#      ⚠️ 绝不能 context.clear_cookies() 全清:9222 是共享 profile,全清会破坏
#      GitHub + 其他站 session。
#   3) 已登录态 /login 自动跳 /dashboard/overview(agentrouter 跳 /console)。
#      清掉 cookie 后 /sign-in 是真登录卡(有「使用 GitHub 继续」按钮)。
#   4) 登录页路径是 /sign-in(agentrouter 是 /login)。
#   5) GitHub CTA 文案与 agentrouter 一致(「使用 GitHub 继续」),直接复用 GITHUB_SELECTORS。
# 签到机制=「登录即触发额度」,无签到按钮/确认文字,OAuth 登录成功回跳已登录态=签到 OK。
# --------------------------------------------------------------------------

TABITOKEN_SITE_URL = "https://tabitoken.com/"
# 登录入口在 /sign-in(实证:未登录态 /login 会停在登录卡;已登录态 /login 跳
# /dashboard/overview。/sign-in 是稳定的登录卡路径,清 cookie 后必停在此)。
TABITOKEN_SIGNIN_URL = "https://tabitoken.com/sign-in"
# 会话 cookie:httpOnly,path=/api/user/auth。清掉它即登出(实证 UI 登出菜单失效)。
TABITOKEN_SESSION_COOKIE = "new_api_refresh"
TABITOKEN_SESSION_COOKIE_PATH = "/api/user/auth"
# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
TABITOKEN_OAUTH_RETURN_S = 2.0


def is_tabitoken_site(site_url: str) -> bool:
    """tabitoken.com 专属站判定."""
    u = (site_url or "").lower()
    return "tabitoken.com" in u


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


def is_justwoker_site(site_url: str) -> bool:
    """api.justwoker.icu 专属站判定."""
    u = (site_url or "").lower()
    return "justwoker" in u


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


def is_gorouter_site(site_url: str) -> bool:
    """gorouter.app 专属站判定."""
    u = (site_url or "").lower()
    return "gorouter.app" in u


def is_mzlone_site(site_url: str) -> bool:
    """mzlone.top 专属站判定."""
    u = (site_url or "").lower()
    return "mzlone.top" in u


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
    await wait_text_ready(page, 30, adapter.ready_rounds)
    prof_url = await page_url(page)
    if "sign-in" in prof_url:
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

    al_text = await page_text(page, 2000)
    # 「每日仅可签到一次」是说明文案,未签到页也有,绝不能当已签(同 guxiaomo/llmroutes).
    already_indicators = ['今日已签到', '今日已签', '已经签到', '已签到']
    if any(ind in al_text for ind in already_indicators):
        print(f"  mzlone already-checked-in: {al_text[:80]!r}", flush=True)
        return confirmed_done_result(
            "already checked in on /profile",
            adapter=kind,
        )

    # 扫「立即签到」按钮 → 点击
    btn = await click_first_visible(page, adapter.sign_selectors, timeout_each=1500)
    if not btn:
        _, btn = await wait_for_any_visible(page, adapter.sign_selectors, 4.0)
        if btn:
            try:
                await page.click(btn, timeout=2000)
            except Exception:
                pass

    if not btn:
        # 再次尝试确认是否已在“已签到”或没有签到按钮（如当日无资格或已完成）
        curr_text = await page_text(page, 2000)
        if any(ind in curr_text for ind in already_indicators):
            return confirmed_done_result("already checked in on /profile", adapter=kind)
        return fail_result("no_button", adapter=kind, stage="confirm")

    # 确认签到成功(立即签到 → 签到成功 / 今日已签到 等)
    await asyncio.sleep(2.5)
    try:
        after_text = await page_text(page, 800)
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


def is_llmroutes_site(site_url: str) -> bool:
    """llmroutes.cn 专属站判定."""
    u = (site_url or "").lower()
    return "llmroutes.cn" in u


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


def is_ultrarouter_site(site_url: str) -> bool:
    """ultrarouter.org 专属站判定."""
    u = (site_url or "").lower()
    return "ultrarouter.org" in u


def is_ultrarouter_name(name: str) -> bool:
    """按站点任务名判定(DB/sites.yaml name 可能是 'ultrarouter' 或带后缀)."""
    n = (name or "").strip().lower()
    return n.startswith("ultrarouter")


async def ultrarouter_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """ultrarouter.org(New API 克隆)单账号 LinuxDo 签到(New API 两步)。

    2026-09-16 更新:该站 GitHub OAuth 已被站方移除(/sign-in 只剩
    「使用 LinuxDo 继续」,/auth/github 返回 404),站点账号 your_github(GitHub)
    已无法再登录;因此删除双账号流程,只保留唯一入口 LinuxDo。

    2026-09-21:与其它 New API 站对齐——优先复用 9222 已有登录态,直接在
    /profile 点「立即签到」。强制 CDP 删 cookie 再 SSO 会把已登录会话打到
    /sign-in(无 LinuxDo 按钮 → NO_BUTTON),且 /profile 现文案是 @mangoqwq
    不是旧的 @yourhandle(→ WRONG_ACCOUNT(none))。仅确认未登录才走 SSO。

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
        await _ultrarouter_goto_profile(authed, adapter)
        if await _ultrarouter_session_ready(authed):
            print(f"  ultrarouter: login {g2} but session ready, sign in", flush=True)
            return await _ultrarouter_signin_current(authed, adapter)
        return fail_result(
            g2,
            detail=f"ultrarouter linuxdo login {g2}",
            adapter=kind, stage="login",
        )
    res = await _ultrarouter_signin_current(authed, adapter)
    return res


# ---- ultrarouter 专属常量与辅助 ----------------
ULTRAROUTER_SITE_URL = "https://ultrarouter.org/"
ULTRAROUTER_SIGNIN_URL = "https://ultrarouter.org/sign-in"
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
    """对 ultrarouter LinuxDo 账号走 OAuth 登录,回跳后校验真的切到目标账号.

    该站 GitHub OAuth 已被站方移除(2026-09-16 实证),不再走 GitHub 分支。
    仅剩 LinuxDo 入口,用 try_linuxdo_sso(不预点,SSO 自点)登录 yourhandle。

    登出/清 session 仅限 ultrarouter.org 域(P0 红线)。返回 (authed_page_or_None, status)。
    """
    expect = "linuxdo"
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

    print("  ultrarouter linuxdo: try_linuxdo_sso (no pre-click)", flush=True)
    status = await try_linuxdo_sso(page, origin_host="ultrarouter.org", browser=browser)
    if status != "OK":
        return None, status

    # 等 OAuth 回跳落稳:OAuth 常开新 tab 回跳,gate page(在 /sign-in)不知情。
    await asyncio.sleep(ULTRAROUTER_OAUTH_RETURN_S)
    tgt = None
    deadline = time.monotonic() + 18.0
    while time.monotonic() < deadline:
        tgt = await _ultrarouter_find_authed_tab(page, browser, expect=expect)
        if tgt is not None:
            break
        await asyncio.sleep(1.0)

    if tgt is None:
        cb = await _ultrarouter_find_callback_tab(page, browser)
        tgt = cb or page
        await _ultrarouter_goto_profile(tgt, adapter)
        cur = await _ultrarouter_profile_account(tgt)
        if not cur:
            await asyncio.sleep(1.5)
            await _ultrarouter_goto_profile(tgt, adapter)
            cur = await _ultrarouter_profile_account(tgt)
        if cur != expect:
            return None, f"WRONG_ACCOUNT({cur or 'none'})"
        return tgt, "OK"

    await _ultrarouter_goto_profile(tgt, adapter)
    cur = await _ultrarouter_profile_account(tgt)
    if not cur:
        await asyncio.sleep(1.5)
        await _ultrarouter_goto_profile(tgt, adapter)
        cur = await _ultrarouter_profile_account(tgt)
    if cur != expect:
        return None, f"WRONG_ACCOUNT({cur or 'none'})"
    return tgt, "OK"


async def _ultrarouter_find_authed_tab(page, browser, *, expect: str):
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
            if ("/sign-in" in tu or "/signin" in tu or "/login" in tu or "/oauth/" in tu):
                continue
            try:
                await _ultrarouter_goto_profile(tp, None)
                cur = await _ultrarouter_profile_account(tp)
            except Exception:
                cur = ""
            if cur == expect:
                return tp
        await asyncio.sleep(0.05)
    return None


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
            return tp
    return None


def _ultrarouter_profile_account_page_text(txt: str) -> str:
    # 实测 ultrarouter /profile 把绑定信息分行展示。
    # 2026-09-07:@yourhandle + LinuxDO/已绑定 各占一行。
    # 2026-09-21 9222 实况:不再展示 LinuxDO 字样,账号行是 @mangoqwq。
    # 旧检测只认 @yourhandle/LinuxDO → SSO 成功后仍 WRONG_ACCOUNT(none)。
    if "privaterelay.linux.do" in txt:
        return "linuxdo"
    if "@yourhandle" in txt or "@mangoqwq" in txt or "LinuxDO" in txt or "Linux Do" in txt:
        return "linuxdo"
    if "GitHub 已绑定" in txt or ("GitHub" in txt and "OAuth" in txt):
        return "github"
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


# ===========================================================================
# abnt.it(「纪元」API / aeon.abnt.it,原 api.abnt.it)——LinuxDo OAuth New API 站(abnt_checkin)
#
# 接入(2026-09-11):`/api/status` 实测标准 New API 实例——`checkin_enabled=true`、
# `linuxdo_oauth=true`(唯一 OAuth)、`github_oauth=false`、无 turnstile。
#
# 为什么不能走通用 newapi_profile 流程:该 fork 的 LinuxDO OAuth 点「允许」后,
# 回跳经常落在 `/sign-in?redirect=...`(一个仍展示登录表单的页),而真实登录态
# 却落在另一个带会话的 `/profile` tab。通用流程的 gate page 停在 `/sign-in` 判
# 不出已登录 → 报 `auth_required(not logged in)`,二次 SSO 也失败。
# 专用适配:SSO 后显式定位到带真实登录态的 /profile tab(同 ultrarouter 的
# 「回跳落新 tab」处理范式),再走标准 New API 签到。P0 cookie 红线守(绝不全清)。
# ===========================================================================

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


def is_abnt_site(site_url: str) -> bool:
    """判断是否为 api.abnt.it 的签到 URL。"""
    u = (site_url or "").lower()
    return "abnt.it" in u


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
        return fail_result(reason, detail=detail, adapter=kind)
    has_done = any(ind in text0 for ind in ABNT_DONE_INDICATORS)
    if has_done:
        return confirmed_done_result("abnt already checked in on /profile", adapter="abnt")

    await wait_turnstile_token(page, 3.0)
    btn = await click_first_visible(page, ABNT_SIGN_SELECTORS, timeout_each=1500)
    if not btn:
        _, btn2 = await wait_for_any_visible(page, ABNT_SIGN_SELECTORS, 4.0)
        if btn2:
            try:
                await page.click(btn2, timeout=2000)
                btn = btn2
            except Exception:
                pass
    if not btn:
        return fail_result("no_button", adapter="abnt", stage="confirm")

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

    deadline = time.monotonic() + 15.0
    api_detail = ""
    while time.monotonic() < deadline:
        try:
            after = await page_text(page, 4000)
        except Exception:
            after = ""
        if any(ind in after for ind in ABNT_DONE_INDICATORS) or (
            "立即签到" not in after and is_valid_checkin_confirm(after)
        ):
            return confirmed_done_result(
                f"abnt check-in clicked ({btn}) confirm=yes(dom)", adapter="abnt",
                action=ActionEvidence(kind="dom_click", target=btn, attempted_at=datetime.now().isoformat(timespec="seconds")),
            )
        checked, api_detail = await _abnt_api_checked_today()
        if checked:
            return confirmed_done_result(
                f"abnt check-in clicked ({btn}) confirm=yes({api_detail})", adapter="abnt",
                action=ActionEvidence(kind="dom_click", target=btn, attempted_at=datetime.now().isoformat(timespec="seconds")),
            )
        await asyncio.sleep(1.5)

    # DOM 未翻 + API 未见已签:补点一次再短轮询(防丢击;幂等,已签时服务端不重复发)
    try:
        await click_first_visible(page, ABNT_SIGN_SELECTORS, timeout_each=1500)
        for _ in range(6):
            await asyncio.sleep(1.5)
            checked, api_detail = await _abnt_api_checked_today()
            if checked:
                return confirmed_done_result(
                    f"abnt check-in clicked (reclick) confirm=yes({api_detail})", adapter="abnt",
                    action=ActionEvidence(kind="dom_click", target=btn, attempted_at=datetime.now().isoformat(timespec="seconds")),
                )
            try:
                after = await page_text(page, 4000)
            except Exception:
                after = ""
            if any(ind in after for ind in ABNT_DONE_INDICATORS) or (
                "立即签到" not in after and is_valid_checkin_confirm(after)
            ):
                return confirmed_done_result(
                    f"abnt check-in clicked (reclick) confirm=yes(dom)", adapter="abnt",
                    action=ActionEvidence(kind="dom_click", target=btn, attempted_at=datetime.now().isoformat(timespec="seconds")),
                )
    except Exception:
        pass

    # 有界一次 reload 重扫兜底(防新加坡节点/CF 代理回源翻转慢,只读不重点击)
    try:
        await _abnt_goto_profile(page)
        after = await page_text(page, 4000)
        checked, api_detail = await _abnt_api_checked_today()
        if checked or any(ind in after for ind in ABNT_DONE_INDICATORS) or (
            "立即签到" not in after and is_valid_checkin_confirm(after)
        ):
            return confirmed_done_result(
                f"abnt check-in confirm=yes after reload({api_detail or 'dom'})", adapter="abnt",
                action=ActionEvidence(kind="dom_click", target=btn, attempted_at=datetime.now().isoformat(timespec="seconds")),
            )
    except Exception:
        pass
    return fail_result(
        "no_confirm", detail=f"clicked {btn} but no done text (api={api_detail or 'n/a'})", adapter="abnt", stage="confirm",
    )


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
        return fail_result(reason, detail=detail, adapter=kind)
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

    await _abnt_goto_profile(page)
    return await _abnt_sign_current(page, adapter)

# ---------------------------------------------------------------------------
# relayfor.xyz(RelayFor / 词元贷借贷站)—— 2026-09-11 接入。
# 站点 `https://relayfor.xyz/console/#benefits`「我的福利 / 公益福利 · 词元贷」不是
# 普通每日签到,而是一个 4 天借贷周期:第 1 天点「确认借款」领额度,之后每天点
# 「今日签到还款」还贷,第 4 次结清,溢出额度累增下一笔借款上限。已登录态复用
# 9222 共享 profile(不配账号密码)。每日运行按 DOM 自判:
#   - 「确认借款」可见且可用 → 点它借额度 → OK;
#   - 否则「今日签到还款」可见且可用 → 点它还款 → OK;
#   - 两按钮均 disabled / 已还清 / 无可借 → ALREADY(今日已处理)。
# P0 红线:只点站内特定借款/还款按钮,绝不调用 clear_cookies/_clear_newapi_session
# 全清 9222 其它域。实测点击无弹窗、无二次确认,直接生效(余额 +$1.00)。
# ---------------------------------------------------------------------------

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
    const cards = Array.from(document.querySelectorAll('.checkin-user-card')).filter(isVisible);
    for (const c of cards) {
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


def is_relayfor_site(site_url: str) -> bool:
    """relayfor.xyz 专属站判定."""
    u = (site_url or "").lower()
    return "relayfor.xyz" in u


def is_relayfor_name(name: str) -> bool:
    """relayfor 站点名称判定."""
    n = (name or "").lower()
    return "relayfor" in n


def is_relayfor_go_name(name: str) -> bool:
    """relayfor-go (RelayFor Go 会员每日签到) 独立任务判定."""
    n = (name or "").lower()
    return "relayfor" in n and ("go" in n or "会员" in n)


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


async def _relayfor_today_done(page) -> bool:
    """站点「今日已签到 / 已还清 / 活动已签」在位且无待领按钮 → 今日已处理,不再借/还.

    实测(2026-09-19):当日还款完成后页面仍放出「确认借款」按钮(下一周期
    预告),仅按「动作按钮优先」会误点借款。完结态按钮存在时必须先于借/还
    决策返回 ALREADY。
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
    if await _relayfor_campaign_status(page):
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
    # 2026-10-03 实证:国庆活动卡片(RelayFor Checkin)首次渲染延迟超 12s,导致
    # 限时签到按钮未被及时捕获而误判为"词元贷已结清"。放宽到 25s 兜底慢渲染。
    deadline = time.monotonic() + max(SIGN_WAIT_S, 25.0)
    action_sel = None
    campaign_sel = None
    done = ""
    while True:
        if not campaign_sel:
            campaign_sel = await _relayfor_available_button(page, RELAYFOR_CAMPAIGN_SELECTORS)
        borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
        repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
        if borrow or repay:
            # 还款优先:词元贷的「每日签到」就是还款,借款只开出新周期。
            # 待还未结清期间站点也可能放出「确认借款」(下一周期预告),先点借款
            # 会把当天的签到漏掉(2026-10-30 事故)。
            if borrow and not repay:
                # 只见借款不代表该借:本轮的「今日签到还款」可能晚一拍挂载,
                # 先给它一个短宽限,等到还款就不借(2026-10-30 残留竞态)。
                repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
            action_sel = repay or borrow

        if campaign_sel or action_sel:
            break
        done = await _relayfor_done_state(page)
        if await _relayfor_today_done(page):
            break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)

    actions_executed = []
    action_evidence = None

    # 3. 执行限时活动签到 (循环点击所有未领取的活动/会员签到, 覆盖 RelayFor Checkin、RelayFor Go 等多活动)
    seen_claims = set()
    for _ in range(5):
        c_sel = await _relayfor_available_button(page, RELAYFOR_CAMPAIGN_SELECTORS)
        if not c_sel:
            break
        try:
            loc = await _relayfor_pick_visible(page, c_sel)
            if loc is None:
                loc = page.locator(c_sel).first
            claim_attr = c_sel
            if hasattr(loc, "get_attribute"):
                try:
                    claim_attr = (
                        (await loc.get_attribute("data-checkin-claim"))
                        or (await loc.get_attribute("data-claim-unified-benefit"))
                        or (await loc.get_attribute("data-claim-benefit"))
                        or (await loc.get_attribute("data-token-loan-loss-pool-cut"))
                        or c_sel
                    )
                except Exception:
                    pass
            if claim_attr in seen_claims:
                break
            seen_claims.add(claim_attr)

            print(f"  relayfor: clicking campaign/benefit claim ({claim_attr})...", flush=True)
            await loc.click(timeout=5000, force=True)
            action_evidence = ActionEvidence(
                kind="native_click" if adapter.use_native_click else "dom_click",
                target=f"{c_sel}[{claim_attr}]",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            await asyncio.sleep(1.5)
            # 文案按 selector 归类(claim_attr 可能是属性值如 "go",不能作为签到/领奖判据)
            action_desc = "活动签到成功" if ("checkin" in c_sel or "立即签到" in c_sel or "补签" in c_sel) else f"领取福利成功({claim_attr})"
            actions_executed.append(action_desc)
        except Exception as e:
            print(f"  ! relayfor campaign claim click: {e}", flush=True)
            break

    # 5. 今日完结态优先:当日还款后页面仍可能预告「确认借款」按钮,
    # 「今日已签到」disabled 按钮在位时必须先于借款返回(2026-09-19 实证)
    today_done = await _relayfor_today_done(page)
    if not actions_executed and today_done:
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

    # 6. 若未完结且有借/还动作按钮未解析,重新抓取一次(可能在活动签到后挂载)
    if not today_done and not action_sel:
        borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
        repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
        if borrow or repay:
            if borrow and not repay:
                repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
            action_sel = repay or borrow

    # 7. 执行词元贷借款 / 还款
    if not today_done and action_sel:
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
                # 页面已有未结清金额 → 借款只是预告,等满还款按钮的挂载窗口;
                # 真正的新周期(待还=0/无)只给短宽限,不白白拖慢借款日。
                repay_wait = RELAYFOR_REPAY_READY_WAIT_S
            late_repay = await _wait_relayfor_repay_button(page, repay_wait)
            if late_repay:
                action_sel, is_borrow = late_repay, False
        which = "借款" if is_borrow else "还款"
        reason, err, action = await _relayfor_click_and_confirm(
            page, action_sel, which,
            wait_s=RELAYFOR_ACTION_CONFIRM_WAIT_S,
            evidence_native_click=adapter.use_native_click,
        )
        if reason == "no_click":
            return fail_result("no_click", detail=f"relayfor 点击{which}失败: {err}", adapter=kind, action=action)
        if reason == "no_confirm":
            return fail_result(
                "no_confirm",
                detail=f"relayfor 点击{which}后未见落账变化",
                adapter=kind,
                action=action,
            )
        actions_executed.append(f"{which}成功")
        action_evidence = action

        # 借款只开出本周期;词元贷的「每日签到」是还款,借出当天必须再还一次,
        # 否则当天没有签到记录(2026-10-30 事故:08:18 借出 $1.00 就返回 OK,
        # 页面仍是待还 $1.00 / 签到进度 0/7,直到人工点「今日签到还款」才落账)。
        if is_borrow:
            repay_sel = await _wait_relayfor_repay_button(page)
            if not repay_sel:
                return fail_result(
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
                return fail_result(
                    "no_click",
                    detail=f"relayfor 借款后点击还款失败: {err}",
                    adapter=kind,
                    action=repay_action,
                )
            if reason == "no_confirm":
                return fail_result(
                    "no_confirm",
                    detail="relayfor 借款成功但今日还款未落账",
                    adapter=kind,
                    action=repay_action,
                )
            actions_executed.append("还款成功")
            action_evidence = repay_action

    # 7. 若执行了任何动作，直接返回 OK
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

    # 8. 没有动作按钮时：检查已处理态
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
    try:
        card_payload = await page.evaluate("""() => {
            const card = document.querySelector("[data-token-loan-card]");
            const remaining = document.querySelector("[data-token-loan-remaining]");
            return {
                present: Boolean(card),
                hidden: card ? card.classList.contains("hidden") : false,
                remaining: (remaining && remaining.textContent) || "",
            };
        }""")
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
            # SSO 成功后回到福利面板重探一轮(按钮/完结态/结清)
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
            borrow = await _relayfor_available_button(page, RELAYFOR_BORROW_SELECTORS)
            repay = await _relayfor_available_button(page, RELAYFOR_REPAY_SELECTORS)
            if borrow or repay:
                if borrow and not repay:
                    repay = await _wait_relayfor_repay_button(page, RELAYFOR_REPAY_GRACE_S)
                action_sel = repay or borrow
            if action_sel:
                if repay == action_sel:
                    which = "repay"
                else:
                    which = "borrow"
                err, detail_e, act = await _relayfor_click_and_confirm(
                    page, action_sel, which,
                    wait_s=(
                        RELAYFOR_REPAY_CONFIRM_WAIT_S
                        if which == "repay"
                        else RELAYFOR_ACTION_CONFIRM_WAIT_S
                    ),
                )
                if err:
                    return fail_result(
                        "no_confirm" if err == "no_confirm" else "action_failed",
                        detail=f"relayfor SSO 后{('还款' if which == 'repay' else '借款')}失败: {detail_e[:120]}",
                        adapter=kind,
                        action=act,
                    )
                actions_executed.append("SSO 修复后还款成功" if which == "repay" else "SSO 修复后借款成功")
                action_evidence = act
            else:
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
                    card_payload = await page.evaluate("""() => {
                        const card = document.querySelector("[data-token-loan-card]");
                        const remaining = document.querySelector("[data-token-loan-remaining]");
                        return {
                            present: Boolean(card),
                            hidden: card ? card.classList.contains("hidden") : false,
                            remaining: (remaining && remaining.textContent) || "",
                        };
                    }""")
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


# ---------------------------------------------------------------------------
# nexavlinks.com(NexaVlinks 聚合 / New API 系 AI 聚合站)—— 2026-09-11 拆分单账号:
#   ① nexavlinks-linuxdo  = LinuxDo OAuth(复用 9222 共享 profile 的 linux.do 会话);
#   ② nexavlinks-email    = 邮箱+密码(账号密码从 accounts 文件按站名读取)。
# 签到机制:登录后需在 /check-in 点「立即签到」才落账(非登录即签)。登录态存
# **localStorage**(auth_token / auth_user / refresh_token),不是 cookie——所以
# 切账号/登出不能用 _clear_newapi_session(那是清 cookie),必须走站内「退出登录」
# (用户下拉菜单),它只清 NEXA 域 localStorage,绝不动 9222 其它域(P0 红线)。
# 每个任务:先登出 → 单账号登录 → /check-in 签到,不再双账号聚合轮换。
# ---------------------------------------------------------------------------

NEXA_SITE_URL = "https://www.nexavlinks.com/"
NEXA_LOGIN_URL = "https://www.nexavlinks.com/login"
NEXA_CHECKIN_URL = "https://www.nexavlinks.com/check-in"
# OAuth 回跳后等待站点渲染/结算的静默时长(秒)。
NEXA_OAUTH_RETURN_S = 2.5
# 密码不落代码(P0):nexavlinks 拆成两个独立签到任务,真实账号来自 accounts
# 文件(DAILY_CHECKIN_ACCOUNTS_FILE / staging data/accounts.md,已被 .gitignore
# 隔离),按 site 名读取:
#   - nexavlinks-email   → 下一行(账号邮箱)/再下一行(密码),登录+签到用。
#   - nexavlinks-linuxdo → 第1行是 Linux 绑定到 NEXA 的邮箱(只用于登录后校验),
#                          密码字段不用(吃一个占位值即可,如 '12345678')。
# 每个任务先登出(点站内「退出登录」,只清 NEXA 域 localStorage,P0 红线)。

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



def is_nexa_site(site_url: str) -> bool:
    """nexavlinks.com 专属站判定."""
    u = (site_url or "").lower()
    return "nexavlinks.com" in u


def is_nexa_name(name: str) -> bool:
    """按站点任务名判定(DB/sites.yaml name 可能是 'nexavlinks' 或带后缀)."""
    n = (name or "").strip().lower()
    return n.startswith("nexa")


def is_nexa_email_name(name: str) -> bool:
    """拆分子流程:名字含 email/mail/邮箱 → 邮箱+密码单账号任务."""
    n = (name or "").strip().lower()
    return is_nexa_name(n) and any(tok in n for tok in ("email", "mail", "邮箱"))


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


def is_mengmaai_site(site_url: str) -> bool:
    """MengMa AI mengmaai.pro 专属站判定（Sub2API 系网关，二步签到）。"""
    return "mengmaai.pro" in (site_url or "").lower()


_MENGMA_DRAW_SELECTORS = [
    'button:has-text("开启幸运盲盒")',
    'button:has-text("幸运盲盒")',
]
_MENGMA_ALREADY_MARKERS = ("今日盲盒已开启", "已签到")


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
        return "今日盲盒已开启" in text or bool(confirm_signal(text))

    # --- 导航（整流程 dispatch 在 goto 之前被调用,同 arkengine）---
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as goto_err:
        print(f"  ! mengmaai goto note: {goto_err}", flush=True)
    await wait_text_ready(page, 40, max(adapter.ready_rounds, 12))
    cf = await wait_out_cloudflare(page, CF_WAIT_S)
    if cf:
        return fail_result("cloudflare", adapter=kind)

    # --- 第 1 步：签到（若未签）---
    # SPA 水合分两拍：侧栏文本 1s 就绪（wait_text_ready 即返），签到卡片
    # 再晚 1s 才挂上。首采样立刻读会把过渡态误判为「未签」，随后拿已签态
    # 找「签到并开启盲盒」按钮必然 no_button（已签页没有该按钮）。先 settle
    # 再采样；按钮等不到时复采样一次文本认 done，而不是报 no_button。
    await asyncio.sleep(2.0)
    text = await page_text(page, 900)
    action: ActionEvidence | None = None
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


def is_cross_site(site_url: str) -> bool:
    """newapi-checkin.keungliang.dpdns.org 专属站判定."""
    u = (site_url or "").lower()
    return "keungliang" in u or "newapi-checkin" in u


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

    if res.get("already"):
        return confirmed_done_result("今日已签到", adapter="cross")

    if res.get("error"):
        return fail_result("checkin_failed", detail=str(res.get("error")), adapter="cross")

    checkin_data = res.get("checkinData") or {}
    if checkin_data.get("error") and "已签到" in str(checkin_data.get("error")):
        return confirmed_done_result(str(checkin_data.get("error")), adapter="cross")

    if checkin_data.get("can_checkin") is False or checkin_data.get("leaderboard"):
        return confirmed_done_result("签到成功", adapter="cross", action=ActionEvidence(
            kind="pow_checkin", target="/api/checkin", attempted_at=datetime.now().isoformat(timespec="seconds")
        ))

    return confirmed_done_result("签到完成", adapter="cross")


def is_darkforger_site(site_url: str) -> bool:
    """welfare.darkforger.com 专属站判定."""
    u = (site_url or "").lower()
    return "darkforger.com" in u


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
        return fail_result(reason, detail=detail, adapter=kind)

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
    max_wait_s = 45.0
    ready = False
    probe = {}

    while time.monotonic() - started < max_wait_s:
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
        await asyncio.sleep(0.5)

    if not ready:
        detail_msg = probe.get("text") if probe.get("found") else "submit button not found in modal"
        return fail_result("verification_timeout", detail=f"Turnstile/PoW timeout ({detail_msg})", adapter=kind, stage="action")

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
        after_text = await page_text(page, 500)
        return fail_result("no_confirm", detail=f"submit clicked but no confirm text: {after_text[:100]}", adapter=kind, action=action, stage="confirm")

    return confirmed_done_result(
        f"darkforger 签到成功 ({confirm_detail})",
        adapter=kind,
        action=action,
    )


def is_pool_site(site_url: str) -> bool:
    """pool.983698.xyz 专属站判定."""
    u = (site_url or "").lower()
    return "pool.983698.xyz" in u or "983698.xyz" in u


def is_xiebanle_site(site_url: str) -> bool:
    """xiebanle.xyz (Image Studio) 专属站判定."""
    u = (site_url or "").lower()
    return "xiebanle.xyz" in u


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
    login_btn = page.locator(
        'button:has-text("LinuxDO"), a:has-text("LinuxDO"), '
        'button:has-text("登录"), a:has-text("登录")'
    ).first
    body_probe = await page_text(page, 600)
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

    # 第一步：点顶栏「积分 N」按钮打开每日签到弹层
    points_btn = page.locator(
        'button.nav-pill:has-text("积分"), button:has-text("积分")'
    ).first
    if await points_btn.count() == 0 or not await points_btn.is_visible(timeout=4000):
        body = await page_text(page, 800)
        if "每日签到" in body:
            print("  xiebanle: modal already open, skip points click", flush=True)
        else:
            return fail_result(
                "no_button", detail=f"积分 entry not found: {body[:120]}",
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


def is_switched_site(site_url: str) -> bool:
    """panel.switched.cloud (Cloud Tokens 每日 Claim) 专属站判定."""
    u = (site_url or "").lower()
    return "panel.switched.cloud" in u or "switched.cloud" in u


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


def is_sub2api_site(site_url: str) -> bool:
    """sub2api.0api.me 专属站判定."""
    u = (site_url or "").lower()
    return "sub2api.0api.me" in u or ("sub2api" in u and "0api" in u)


def is_sub2api_name(name: str) -> bool:
    """sub2api 站点名称判定."""
    return "sub2api" in (name or "").lower()


def is_chatflows_site(site_url: str) -> bool:
    """chatflowsai (ai.chatflowsai.com, Sub2API 产品系) 站判定 — 2026-11-24 接入."""
    return "chatflowsai.com" in (site_url or "").lower()


def is_chatflows_name(name: str) -> bool:
    """chatflowsai 站点名称判定."""
    return "chatflows" in (name or "").lower()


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

    if "今日已签" in badge_text or "今日已签到" in btn_text or "已领取" in btn_text:
        return confirmed_done_result(f"sub2api 已签到 (badge={badge_text}, btn={btn_text})", adapter=kind)
    try:
        if await btn.count() > 0 and not await btn.is_enabled() and ("已签" in btn_text or "已领取" in btn_text):
            return confirmed_done_result(f"sub2api 已签到 (btn disabled: {btn_text})", adapter=kind)
    except Exception:
        pass

    if "未开放" in badge_text:
        return fail_result("not_enabled", detail=f"sub2api 签到未开放 (badge={badge_text})", adapter=kind, stage="action")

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


def is_nailao_site(site_url: str) -> bool:
    """nailao.biz 奶酪公益站判定."""
    return "nailao.biz" in (site_url or "").lower()


def is_nailao_name(name: str) -> bool:
    """nailao 站点名称判定."""
    return "nailao" in (name or "").lower()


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


def is_liuguang_site(site_url: str) -> bool:
    """liuguang.ai / llmlux.com (流光集 / LLMlux) 站判定.

    2026-11-27 站点品牌迁移:liuguang.ai 跳 llmlux.com, 会话 cookie 只在新域
    有效(旧域只剩导航 cookie → /api/account/checkin 401)。两域 API 协议相同,
    判定函数同时认两个域, 迁移期 yaml/DB 旧 URL 仍能正确路由到本通道。
    """
    u = (site_url or "").lower()
    return "liuguang.ai" in u or "llmlux.com" in u


def is_liuguang_name(name: str) -> bool:
    """liuguang 站点名称判定."""
    return "liuguang" in (name or "").lower()


_LIUGUANG_SLIDE_MAX_TRIES = 4

# 2026-11-27 域名迁移 fallback: 旧域 liuguang.ai 会话已失效时自动切到新域。
# 只在本站专用通道内换 URL 重开页面, 不动 yaml/DB 里的 catalog URL(那些
# 由运维侧同步), 也不碰任何 cookie。新域 401 才真正判 auth_required。
_LIUGUANG_MIGRATED_URL = "https://llmlux.com/chat?view=assets"
_LIUGUANG_LEGACY_HOST = "liuguang.ai"


def is_91token_site(site_url: str) -> bool:
    """91token.com(91Token 工厂)站判定 — 自研拼图滑块签到专用通道."""
    u = (site_url or "").lower()
    return "91token.com" in u


def is_91token_name(name: str) -> bool:
    """91token 站点名称判定."""
    return "91token" in (name or "").lower()


# 91token 自研滑块:React Aria .slider__thumb + 拼图 bg/piece(data:image)。
# 前端协议(从线上 bundle 还原):POST /api/user/daily-reward/captcha →
# {id,width,height,piece_size,y,background,piece,expires_in};拖 thumb 释放(或
# 点「验证」)→ POST .../captcha/verify {id,x} → {token} → 前端以
# X-Captcha-Token 头 POST /api/user/daily-reward 完成签到。全程无轨迹校验,
# 故本地页内求解 + CDP 真拖即可,不需要 slidex(其 provider 只覆盖阿里系)。
_91TOKEN_SLIDE_MAX_TRIES = 4

# 页内求解 JS: piece 是带 alpha 的拼图块(52x52,内缩 8px),bg 缺口被压暗,
# 直接 masked-NCC 相关只有 0.3~0.5(会偏左 5~7px)。主判据用「缺口暗列形状
# vs piece alpha 列占用」的 IoU(4/4 样本精确命中),NCC 仅作互证参考。
_91TOKEN_SOLVE_JS = r"""async () => {
  const bg = document.querySelector('img.block.w-full');
  const pc = document.querySelector('img.pointer-events-none.absolute');
  if (!bg || !pc) return { err: 'dom_missing' };
  const load = (src) => new Promise((res, rej) => {
    const im = new Image(); im.onload = () => res(im); im.onerror = rej; im.src = src;
  });
  const px = (im) => {
    const c = document.createElement('canvas');
    c.width = im.naturalWidth; c.height = im.naturalHeight;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(im, 0, 0);
    return { w: c.width, h: c.height, d: ctx.getImageData(0, 0, c.width, c.height).data };
  };
  const bgim = px(await load(bg.src)), pcim = px(await load(pc.src));
  const gray = (d, i) => d[i] * 0.299 + d[i + 1] * 0.587 + d[i + 2] * 0.114;
  const W = bgim.w, H = bgim.h, PS = pcim.w;
  const topPct = parseFloat((pc.style.top || '0%').replace('%', '')) || 0;
  const y = Math.round(topPct / 100 * H);
  const ys = Math.max(0, y), ph = Math.min(H, y + PS) - ys;
  const a = pcim.d;
  const g2 = new Float64Array(PS * PS);
  for (let cy = 0; cy < PS; cy++) for (let cx = 0; cx < PS; cx++)
    g2[cy * PS + cx] = gray(a, (cy * PS + cx) * 4);
  const g1 = new Float64Array(W * H);
  for (let i = 0, j = 0; i < W * H; i++, j += 4) g1[i] = gray(bgim.d, j);
  const mask = new Uint8Array(PS * PS);
  let mcnt = 0;
  for (let i = 3, j = 0; i < PS * PS * 4; i += 4, j++)
    if (a[i] > 128) { mask[j] = 1; mcnt++; }
  // NCC(暗化背景会让峰偏左 5~7px,只作互证)
  let bestN = -2, nx = 0;
  for (let x = 0; x <= W - PS; x++) {
    let s1 = 0, s2 = 0, s11 = 0, s22 = 0, s12 = 0;
    for (let cy = 0; cy < ph; cy++) for (let cx = 0; cx < PS; cx++) {
      if (!mask[cy * PS + cx]) continue;
      const v1 = g1[(ys + cy) * W + x + cx], v2 = g2[cy * PS + cx];
      s1 += v1; s2 += v2; s11 += v1 * v1; s22 += v2 * v2; s12 += v1 * v2;
    }
    const n = mcnt || 1, d1 = s1 / n, d2 = s2 / n;
    const num = s12 - n * d1 * d2;
    const den = Math.sqrt(Math.max(1e-9, s11 - n * d1 * d1)) *
                Math.sqrt(Math.max(1e-9, s22 - n * d2 * d2));
    const c = num / den;
    if (c > bestN) { bestN = c; nx = x; }
  }
  // IoU:缺口暗列(按行中位数 -25)的 x 占用 vs piece alpha 列占用
  const band = [];
  for (let cy = ys; cy < ys + ph; cy++) band.push(Array.from(g1.slice(cy * W, cy * W + W)));
  const rowmed = band.map((r) => { const s = [...r].sort((p, q) => p - q); return s[Math.floor(r.length / 2)]; });
  const colcnt = new Array(W).fill(0);
  for (let cy = 0; cy < ph; cy++) for (let cx = 0; cx < W; cx++)
    if (band[cy][cx] < rowmed[cy] - 25) colcnt[cx]++;
  const tmpl = new Uint8Array(PS);
  for (let cx = 0; cx < PS; cx++) {
    let n = 0;
    for (let cy = 0; cy < ph; cy++) if (mask[cy * PS + cx]) n++;
    tmpl[cx] = n > 10 ? 1 : 0;
  }
  const tcnt = tmpl.reduce((s, v) => s + v, 0);
  let bestI = -1, ix = 0;
  for (let x = 0; x <= W - PS; x++) {
    let inter = 0, extra = 0;
    for (let cx = 0; cx < PS; cx++) {
      const seg = colcnt[x + cx] >= 10 ? 1 : 0;
      if (seg && tmpl[cx]) inter++;
      if (seg && !tmpl[cx]) extra++;
    }
    const iou = (tcnt + extra) ? inter / (tcnt + extra) : 0;
    if (iou > bestI) { bestI = iou; ix = x; }
  }
  // 两阶段投票: 与 IoU 峰值差 < 0.02 的候选(平票/假峰),按
  // iou(x) + max(0, ncc(x-7)) 重排。背景暗化让 NCC 峰稳定偏左 5~7px,
  // 故取候选 x-7 处的 NCC 作旁证——暗色假峰处 NCC 为负被丢弃。
  // 窗口内取 score 最大者(严格大于才更新,同分自然取最左)。
  let maxScore = -1, finalX = ix;
  for (let x = 0; x <= W - PS; x++) {
    let inter = 0, extra = 0;
    for (let cx = 0; cx < PS; cx++) {
      const seg = colcnt[x + cx] >= 10 ? 1 : 0;
      if (seg && tmpl[cx]) inter++;
      if (seg && !tmpl[cx]) extra++;
    }
    const iou = (tcnt + extra) ? inter / (tcnt + extra) : 0;
    if (iou < bestI - 0.02) continue;
    const j = Math.max(0, x - 7);
    let s1 = 0, s2 = 0, s11 = 0, s22 = 0, s12 = 0;
    for (let cy = 0; cy < ph; cy++) for (let cx = 0; cx < PS; cx++) {
      if (!mask[cy * PS + cx]) continue;
      const v1 = g1[(ys + cy) * W + j + cx], v2 = g2[cy * PS + cx];
      s1 += v1; s2 += v2; s11 += v1 * v1; s22 += v2 * v2; s12 += v1 * v2;
    }
    const n = mcnt || 1, d1 = s1 / n, d2 = s2 / n;
    const num = s12 - n * d1 * d2;
    const den = Math.sqrt(Math.max(1e-9, s11 - n * d1 * d1)) *
                Math.sqrt(Math.max(1e-9, s22 - n * d2 * d2));
    const score = iou + Math.max(0, num / den);
    if (score > maxScore) { maxScore = score; finalX = x; }
  }
  return { nccX: nx, ncc: bestN, iouX: finalX, iou: bestI, W, H, PS };
}"""


# ---------------------------------------------------------------------------
# slidex 打码站远端兜底（slider_cdp 类型，2026-11-25 liuguang 接入随车）
#
# liuguang_checkin 的本地 masked-NCC 求解器是主通道；站点改版（puzzle 形状/
# 坐标系/校验协议变化）时本地会整批 captcha_failed,此时把页面交给自建打码站
# 的 slider_cdp 附着模式求解（slidex ≥0.14.3,协议见知识库「slidex 打码站部署
# 与运维」）。三重门控:CAPTCHA_RUN_KEY 未配 / 9222 不可达 / 打码站双端点都
# 失败 → 一律落回本地通道,签到链路永不断。与 z.ai 注册链路
# (~/.zfind/slider_remote.py)同款附着语义:附着页不归服务端,solve 结束只断
# 连接,不动调用方页面。9222 Chrome 只绑回环,故进程内开 TCP 转发器把 mesh
# 地址转进回环(端口取 19224,避开 z.ai 链路的 19223)。
# ---------------------------------------------------------------------------

_LIUGUANG_SLIDEX_RELAY_PORT = 19224
_LIUGUANG_SLIDEX_MESH_IP = "10.144.144.100"
_LIUGUANG_SLIDEX_SOLVE_TIMEOUT_S = 190  # 站点硬预算 170s,留余量


def _liuguang_slidex_key() -> str:
    return os.environ.get("CAPTCHA_RUN_KEY", "").strip()


def _liuguang_slidex_bases() -> list:
    base = os.environ.get("CAPTCHA_RUN_BASE", "").strip() or "http://10.144.144.9:8077"
    backup = os.environ.get("CAPTCHA_RUN_BACKUP", "").strip() or "http://10.144.144.88:8077"
    return [base, backup]


def _liuguang_slidex_relay_ip() -> str:
    return os.environ.get("DAILY_CHECKIN_SLIDEX_RELAY_IP", "").strip() or _LIUGUANG_SLIDEX_MESH_IP


def _liuguang_local_cdp_host_port() -> tuple[str, int]:
    parsed = urlparse(CDP_HTTP)
    return (parsed.hostname or "127.0.0.1"), int(parsed.port or 9222)


def _liuguang_allowed_peer_ips() -> set[str]:
    allowed = {"127.0.0.1", "::1"}
    for base in _liuguang_slidex_bases():
        host = (urlparse(base).hostname or "").strip()
        if not host:
            continue
        allowed.add(host)
        try:
            for _fam, _type, _proto, _canon, sockaddr in socket.getaddrinfo(host, None):
                ip_part = str(sockaddr[0]).split("%", 1)[0]
                if ip_part:
                    allowed.add(ip_part)
        except OSError:
            pass
    return allowed


async def _liuguang_ensure_slidex_relay() -> "asyncio.AbstractServer":
    """mesh 侧按需 19224 → 本地 CDP 的受限 TCP 转发，solve 结束后立即关闭。"""
    local_host, local_port = _liuguang_local_cdp_host_port()
    relay_ip = _liuguang_slidex_relay_ip()
    allowed_ips = _liuguang_allowed_peer_ips()

    async def _pipe(r, w):
        try:
            while True:
                data = await r.read(65536)
                if not data:
                    break
                w.write(data)
                await w.drain()
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    async def _handle(reader, writer):
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]).split("%", 1)[0] if peer else ""
        if peer_ip not in allowed_ips:
            try:
                writer.close()
            except Exception:
                pass
            return
        try:
            up_r, up_w = await asyncio.open_connection(local_host, local_port)
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            return
        try:
            await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))
        finally:
            for w in (writer, up_w):
                try:
                    w.close()
                except Exception:
                    pass

    return await asyncio.start_server(_handle, relay_ip, _LIUGUANG_SLIDEX_RELAY_PORT)


def _liuguang_slidex_cdp_ws() -> str:
    """GET /json/version 取 browser ws 端点,host 改写成 mesh 侧转发地址."""
    import urllib.request as _urlreq

    local_host, local_port = _liuguang_local_cdp_host_port()
    relay_ip = _liuguang_slidex_relay_ip()
    req = _urlreq.Request(f"{CDP_HTTP.rstrip('/')}/json/version")
    op = _urlreq.build_opener(_urlreq.ProxyHandler({}))
    with op.open(req, timeout=5) as r:
        info = json.loads(r.read())
    ws = info.get("webSocketDebuggerUrl") or ""
    if not ws:
        raise RuntimeError("no webSocketDebuggerUrl from CDP")
    return ws.replace(
        f"{local_host}:{local_port}",
        f"{relay_ip}:{_LIUGUANG_SLIDEX_RELAY_PORT}",
        1,
    )


def _liuguang_slidex_http_json(url: str, payload: dict, timeout: float) -> dict:
    import urllib.request as _urlreq

    body = json.dumps(payload).encode()
    req = _urlreq.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_liuguang_slidex_key()}",
        "User-Agent": "daily-checkin-slidex/0.1",
    })
    op = _urlreq.build_opener(_urlreq.ProxyHandler({}))
    with op.open(req, timeout=timeout) as r:
        return json.loads(r.read())


async def _liuguang_open_slider_ui(page) -> bool:
    """把页面 UI 铺到滑块对话框弹出(slider-captcha-dialog 可见)。

    slidex slider_cdp 是附着式求解:远端只操作已有 DOM,自己不会点菜单。
    本地通道全程走纯 API fetch,页面上没有滑块对话框 —— 远端 solve 前必须
    在这侧把 UI 铺好:banner「更多功能」→「每日签到」tile → 浮层 claim。
    实测探针序(probe 2026-11-25):点击后各等 ~1.5s 浮层渲染。
    """
    try:
        opened = await page.evaluate(
            """async () => {
                const click = (el) => el && el.dispatchEvent(
                    new MouseEvent('click', {bubbles: true, cancelable: true, view: window})
                );
                const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
                // 2026-11-27 llmlux 新站默认弹「公告中心」遮罩,会拦截后续
                // 菜单/claim 点击(实测停在 claim_unready)。先关掉它。
                const noticeClose = document.querySelector('button.notice-close')
                    || Array.from(document.querySelectorAll('button'))
                        .find((e) => /我知道了|知道了/.test(e.innerText || ''));
                if (noticeClose) {
                    click(noticeClose);
                    await sleep(1200);
                }
                const dialog = () => document.querySelector('.checkin-dialog');
                // 浮层已开就直接到 claim;否则先开「更多功能」菜单。
                // 2026-11-27 llmlux 改版:页面有两个 .chat-asset-navigation
                // (「返回创作」+「更多功能」),querySelector 命中前者会把页面
                // 导航到 /chat,菜单根本不出。优先用 .chat-assets-entry 精确定位,
                // 旧版 liuguang.ai 只有单个 .chat-asset-navigation 时兜底。
                if (!dialog()) {
                    const banner = document.querySelector('button.chat-assets-entry')
                        || document.querySelector('button.chat-asset-navigation');
                    if (!banner) return {ok: false, stage: 'no_banner'};
                    click(banner);
                    await sleep(1500);
                }
                const tile = Array.from(document.querySelectorAll('button.chat-more-tile'))
                    .find((e) => (e.innerText || '').includes('每日签到'));
                if (!tile) return {ok: false, stage: 'no_tile'};
                click(tile);
                await sleep(1500);
                // 等对话框加载完成(claim 按钮退出「正在加载…」),最多 10s
                for (let i = 0; i < 10; i++) {
                    const btn = document.querySelector('.checkin-claim');
                    if (btn && !btn.disabled) break;
                    await sleep(1000);
                }
                const claim = document.querySelector('.checkin-claim');
                if (!claim || claim.disabled) return {ok: false, stage: 'claim_unready'};
                click(claim);
                // 等 slider-captcha-dialog 出现(claim 触发滑块),最多 8s
                for (let i = 0; i < 8; i++) {
                    const sl = document.querySelector('.slider-captcha-dialog');
                    if (sl && sl.querySelector('.slider-captcha-knob')) return {ok: true};
                    await sleep(1000);
                }
                return {ok: false, stage: 'no_slider_dialog'};
            }""",
        )
    except Exception as e:
        print(f"  liuguang slider ui: evaluate failed: {e}", flush=True)
        return False
    if isinstance(opened, dict) and opened.get("ok"):
        return True
    print(f"  liuguang slider ui: {opened}", flush=True)
    return False


async def _liuguang_slidex_remote_solve(page) -> bool:
    """把当前页面交给 slidex slider_cdp 附着求解。True=远端成功。

    前置条件:页面 UI 已走到滑块对话框弹出(_liuguang_open_slider_ui)。
    三重门控任一失败都返回 False(调用方落回本地),绝不抛异常打断签到链路。
    端点语义:主端点传输异常/429 busy 才试备端点;code!=0 是业务失败(同页面
    同滑块,备端点解不了),直接 break 不白烧备端点 190s 预算。
    """
    if not _liuguang_slidex_key():
        return False
    relay_server = None
    try:
        # 先取 ws(轻量 /json/version)再绑转发端口:ws 失败不留端口残留
        ws = _liuguang_slidex_cdp_ws()
        relay_server = await _liuguang_ensure_slidex_relay()
    except Exception as e:
        print(f"  liuguang slidex: cdp endpoint unavailable: {e}", flush=True)
        return False
    # attachUrlMatch 是纯子串匹配(solver.py `match in candidate.url`,不支持
    # 正则/多值)。滑块 UI 只在新域铺(liuguang.ai 401 时 fallback 换域后才走
    # 兜底),所以匹配串用新域;旧域页面根本走不到滑块分支。
    payload = {"type": "slider_cdp", "cdpEndpoint": ws, "attachUrlMatch": "llmlux.com"}
    try:
        for base in _liuguang_slidex_bases():
            try:
                resp = await asyncio.wait_for(
                    asyncio.to_thread(
                        _liuguang_slidex_http_json,
                        f"{base}/v1/solve", payload, _LIUGUANG_SLIDEX_SOLVE_TIMEOUT_S,
                    ),
                    timeout=_LIUGUANG_SLIDEX_SOLVE_TIMEOUT_S + 10,
                )
                ok = resp.get("code") == 0
                print(f"  liuguang slidex: {base} -> code={resp.get('code')} ok={ok}", flush=True)
                if ok:
                    return True
                # 业务失败(滑块未找到/求解失败):同一页面备端点不会更好,终止
                break
            except Exception as e:
                # 传输异常/429 busy:试备端点
                print(f"  liuguang slidex: {base} error: {e}", flush=True)
        return False
    finally:
        if relay_server is not None:
            try:
                relay_server.close()
                await asyncio.wait_for(relay_server.wait_closed(), timeout=3.0)
            except Exception:
                pass


async def _liuguang_api(page, path: str, method: str = "GET", payload=None) -> dict:
    """在页面内(同源 + 会话 Cookie)调用 liuguang API,结构与 _pmcat_api 对齐."""
    try:
        data = await page.evaluate(
            """async ([path, method, payload]) => {
                const headers = { Accept: 'application/json' };
                if (payload !== null && payload !== undefined) headers['Content-Type'] = 'application/json';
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


async def _liuguang_ensure_page(page, site_url: str, adapter: SiteAdapter) -> bool:
    """打开站点并等到 SPA 可交互;False = Cloudflare 挡住."""
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as e:
        print(f"  liuguang goto warning (continuing): {e}", flush=True)
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    return not await wait_out_cloudflare(page, CF_WAIT_S)


def _liuguang_slide_result(resp: dict) -> CheckinResult:
    """把 /api/account/checkin POST 回包折成 CheckinResult."""
    body = resp.get("body") if isinstance(resp.get("body"), dict) else {}
    if resp.get("_http_status") == 200:
        balance = body.get("balance")
        reward = body.get("reward")
        if body.get("alreadyClaimed"):
            return ok_result(
                "ALREADY", adapter="liuguang", detail=f"liuguang 已领过 (balance={balance})",
                action=ActionEvidence(kind="api_post", target="/api/account/checkin"),
                confirmation=dom_confirmation("今天已经领取过了", done_state=True),
                pre_state="DONE", post_state="DONE", transition="NONE", attribution="site",
            )
        detail = f"liuguang 签到成功 (+{reward} 积分, balance={balance})"
        return ok_result(
            "OK", adapter="liuguang", detail=detail,
            action=ActionEvidence(
                kind="api_post", target="/api/account/checkin",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
            confirmation=dom_confirmation(f"签到成功 +{reward} 积分" if reward is not None else "签到成功", done_state=True),
            pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE", attribution="runner",
        )
    message = str(body.get("error") or body.get("_raw") or resp.get("_err") or f"HTTP {resp.get('_http_status')}")
    return fail_result("captcha_or_api", detail=f"liuguang checkin POST: {message[:120]}", adapter="liuguang", stage="confirm")


async def liuguang_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """liuguang.ai / llmlux.com (流光集 / LLMlux) 签到 — 滑块验证码专用流程.

    2026-11-27 品牌迁移: liuguang.ai 旧域会话失效时自动切 llmlux.com 重查。

    站点形态: Next.js SPA, 签到入口在顶部 banner「更多功能」→「每日签到」
    浮层, claim 后弹自研拼图滑块。UI 全链路是 React 状态机, 通用 browser
    通道既点不到两层菜单导航也解不了滑块, 故走纯 API(页面内 fetch,
    同源会话 Cookie):
      1. GET  /api/account/checkin      → {checkedIn, balance, available}
      2. POST /api/security/captcha     {purpose:'checkin'} → {nonce, puzzle}
      3. 求解缺口 (masked-NCC, 挑战图是 2x 分辨率, x 按 scale 换算到拼图坐标)
      4. POST /api/security/captcha/slide {purpose,nonce,x,track} → {ticket}
      5. POST /api/account/checkin      {captcha:{nonce,ticket,randstr}}
    滑块失败(非 429/401/403)可原地换挑战重试;轨迹要求单调 x、起点 [0,0,0]。
    """
    kind = "liuguang"
    site_url = adapter.url or "https://liuguang.ai/chat?view=assets"
    print(f"  liuguang flow: {adapter.name} -> {site_url}", flush=True)

    if not await _liuguang_ensure_page(page, site_url, adapter):
        return fail_result("cloudflare", adapter=kind)

    status = await _liuguang_api(page, "/api/account/checkin")
    status_code = status.get("_http_status")
    if status_code in (401, 403):
        # 2026-11-27 品牌迁移 liuguang.ai → llmlux.com: 旧域只剩导航 cookie,
        # API 401 但会话实际在 new 域(实测新域 /api/account/checkin 200)。
        # 旧域 401 时自动切新域重开页面再查一次——只换导航 URL, 不动 cookie,
        # 新域仍 401 才真正判 auth_required。yaml/DB 的 catalog URL 由运维侧
        # 同步, 这里运行时兜底保证迁移期晨批不因旧 URL 静默失败。
        if _LIUGUANG_LEGACY_HOST in (site_url or "").lower():
            print(
                f"  liuguang: /api/account/checkin HTTP {status_code} on legacy domain, "
                f"retrying migrated domain {_LIUGUANG_MIGRATED_URL}",
                flush=True,
            )
            site_url = _LIUGUANG_MIGRATED_URL
            if not await _liuguang_ensure_page(page, site_url, adapter):
                return fail_result("cloudflare", adapter=kind)
            status = await _liuguang_api(page, "/api/account/checkin")
            status_code = status.get("_http_status")
        if status_code in (401, 403):
            return fail_result(
                "auth_required",
                detail=f"/api/account/checkin HTTP {status_code}(9222 会话失效,含迁移域 fallback)",
                adapter=kind, stage="auth",
            )
    if status_code is None or status_code != 200:
        page_txt = (await page_text(page, 300) or "").replace("\n", " ")
        if is_cloudflare(await page_url(page), page_txt):
            return fail_result("cloudflare", adapter=kind)
        return fail_result(
            "api_unavailable",
            detail=f"/api/account/checkin HTTP {status_code} {status.get('_err') or page_txt[:80]}",
            adapter=kind, stage="precheck",
        )

    st = status.get("body") if isinstance(status.get("body"), dict) else {}
    if st.get("checkedIn"):
        return confirmed_done_result(
            f"liuguang 已签到 (balance={st.get('balance')}, reward={st.get('reward')})",
            adapter=kind,
        )
    if st.get("available") is False:
        return pending_result(
            "not_ready", detail=f"liuguang available=false (today={st.get('today')})",
            adapter=kind, stage="precheck",
        )

    # 滑块挑战 + 求解 + 校验, 同 nonce 失败可原地重试(换新挑战)
    last_err = ""
    for attempt in range(1, _LIUGUANG_SLIDE_MAX_TRIES + 1):
        ch = await _liuguang_api(page, "/api/security/captcha", "POST", {"purpose": "checkin"})
        ch_body = ch.get("body") if isinstance(ch.get("body"), dict) else {}
        puzzle = ch_body.get("puzzle") if isinstance(ch_body.get("puzzle"), dict) else None
        nonce = ch_body.get("nonce") or ""
        if not ch_body.get("required") or not nonce or not puzzle:
            return fail_result(
                "captcha_unavailable",
                detail=f"challenge HTTP {ch.get('_http_status')} provider={ch_body.get('provider')}",
                adapter=kind, stage="captcha",
            )
        solved = await page.evaluate(
            """async ([puzzle, attempt]) => {
                const {width: W, height: H, pieceWidth: PW, background: BG, piece: PC} = puzzle;
                const load = (src) => new Promise((res, rej) => {
                    const im = new Image(); im.onload = () => res(im); im.onerror = rej; im.src = src;
                });
                const px = (im) => {
                    const c = document.createElement('canvas');
                    c.width = im.naturalWidth; c.height = im.naturalHeight;
                    const ctx = c.getContext('2d', { willReadFrequently: true });
                    ctx.drawImage(im, 0, 0);
                    return { w: c.width, h: c.height, d: ctx.getImageData(0, 0, c.width, c.height).data };
                };
                const bg = px(await load(BG)), pc = px(await load(PC));
                const gray = (d, i) => d[i] * 0.299 + d[i + 1] * 0.587 + d[i + 2] * 0.114;
                const scale = bg.w / W;

                // ---- 算法 A (2026-11-27 新站主通道): 缺口轮廓峰对检测 ----
                // 新版背景自带缺口块轮廓(左右竖向边缘 + 暗化填充),piece 是
                // 全高竖条切片。在 piece 的 alpha y 带内算 bg 列边缘强度,
                // 找间距 ≈ pieceWidth*scale 的强峰对,左峰即缺口左缘。
                // 离线 + 真机实证 corr 0.26~0.47 全挂的题,峰对法一次过。
                let y0 = 1e9, y1 = -1;
                for (let cy = 0; cy < pc.h; cy++) for (let cx = 0; cx < pc.w; cx++) {
                    if (pc.d[(cy * pc.w + cx) * 4 + 3] > 40) {
                        if (cy < y0) y0 = cy; if (cy > y1) y1 = cy;
                    }
                }
                const edge = new Float64Array(bg.w);
                if (y1 >= y0) {
                    for (let cx = 1; cx < bg.w; cx++) {
                        let s = 0;
                        for (let cy = y0; cy <= y1; cy++) {
                            s += Math.abs(gray(bg.d, (cy * bg.w + cx) * 4) - gray(bg.d, (cy * bg.w + cx - 1) * 4));
                        }
                        edge[cx] = s;
                    }
                }
                const sm = new Float64Array(bg.w);
                for (let cx = 0; cx < bg.w; cx++) {
                    let s = 0, n = 0;
                    for (let k = -5; k <= 5; k++) {
                        const j = cx + k;
                        if (j >= 0 && j < bg.w) { s += edge[j]; n++; }
                    }
                    sm[cx] = s / n;
                }
                // 轮廓峰对间距: 主体宽 PW*scale≈116px, 但离线样本实测
                // 左缘→右缘只有 ~80px(缺口块主体宽 40*2,116 含右侧凸起延伸)。
                // 两种间距都试,取强度最高且位置最靠左的峰(缺口左缘)。
                const gapPx = Math.max(20, Math.round(PW * scale));
                const order = Array.from({length: Math.max(0, bg.w - 20)}, (_, i) => i + 10)
                    .sort((a, b) => sm[b] - sm[a]);
                let edgeX = null, edgeScore = 0;
                let bestPair = null;
                for (const a of order.slice(0, 40)) {
                    for (const delta of [gapPx * 0.68, gapPx - 2, gapPx, gapPx + 2, gapPx + 8]) {
                        const b = a + delta;
                        if (b >= bg.w - 5) continue;
                        const score = sm[a] + sm[b];
                        if (!bestPair || score > bestPair.score) bestPair = { a, score };
                    }
                }
                if (bestPair) {
                    edgeX = Math.round(bestPair.a / scale * 10) / 10;
                    edgeScore = Math.round(bestPair.score);
                }

                // ---- 算法 B (旧站/兜底): masked-NCC ----
                const pts = [];
                for (let cy = 0; cy < pc.h; cy++) for (let cx = 0; cx < pc.w; cx++) {
                    if (pc.d[(cy * pc.w + cx) * 4 + 3] > 40) {
                        pts.push([cx / scale, cy / scale, gray(pc.d, (cy * pc.w + cx) * 4)]);
                    }
                }
                const n = pts.length;
                let pm = 0; for (const p of pts) pm += p[2]; pm /= n;
                let pv = 0; for (const p of pts) pv += (p[2] - pm) ** 2; pv = Math.sqrt(pv) || 1;
                let best = { x: 0, c: -2 };
                for (let gx = 0; gx + pc.w / scale <= bg.w + 1; gx++) {
                    const bxi = Math.min(gx / scale, bg.w - pc.w / scale);
                    let wm = 0;
                    for (const p of pts) wm += gray(bg.d, (Math.round(p[1]) * bg.w + Math.round(bxi + p[0])) * 4);
                    wm /= n;
                    let cov = 0, wv = 0;
                    for (const p of pts) {
                        const g = gray(bg.d, (Math.round(p[1]) * bg.w + Math.round(bxi + p[0])) * 4);
                        cov += (p[2] - pm) * (g - wm); wv += (g - wm) ** 2;
                    }
                    wv = Math.sqrt(wv) || 1;
                    const corr = cov / (pv * wv);
                    if (corr > best.c) best = { x: bxi, c: corr };
                }
                const nccX = Math.round(best.x * 10) / 10;

                // 交替策略: 偶数次优先 NCC(旧站已验证主通道),奇数次用峰对
                // (新站轮廓兜底)。峰对抓左/右缘有 ±几 px 歧义,故不设为首选;
                // NCC 无结果时一律回峰对,任一算法都不会让整批卡死。
                const useEdge = (attempt % 2 === 0 && edgeX !== null);
                const targetX = useEdge ? edgeX : nccX;
                // 拟人轨迹: 单调 x、起点 [0,0,0]、≤360 点, 服务端会拒绝直线/过快
                const track = [[0, 0, 0]];
                const steps = 30 + Math.floor(Math.random() * 8);
                const total = 560 + Math.floor(Math.random() * 220);
                let prev = 0;
                for (let i = 1; i <= steps; i++) {
                    const t = i / steps;
                    const ease = 0.5 - 0.5 * Math.cos(Math.PI * Math.min(1, t));
                    let x = Math.round(targetX * ease * 10) / 10;
                    if (x < prev) x = prev;
                    prev = x;
                    track.push([Math.round(total * t), x, Math.round((Math.random() * 2 - 1) * 1.4 * 10) / 10]);
                }
                return { targetX, method: useEdge ? 'edge' : 'ncc', edgeX, edgeScore, nccX,
                         corr: Math.round(best.c * 1000) / 1000, track, scale };
            }""",
            [puzzle, attempt],
        )
        if not isinstance(solved, dict) or solved.get("err"):
            last_err = f"solve evaluate failed: {solved}"
            print(f"  liuguang: solve attempt {attempt} error: {last_err[:120]}", flush=True)
            continue
        target_x = solved.get("targetX")
        track = solved.get("track") or []
        print(
            f"  liuguang: attempt {attempt} solve[{solved.get('method')}] x={target_x} "
            f"edge={solved.get('edgeX')}(score={solved.get('edgeScore')}) "
            f"ncc={solved.get('nccX')}(corr={solved.get('corr')}) (scale={solved.get('scale')})",
            flush=True,
        )
        slide = await _liuguang_api(page, "/api/security/captcha/slide", "POST", {
            "purpose": "checkin", "nonce": nonce, "x": target_x, "track": track,
        })
        slide_code = slide.get("_http_status")
        slide_body = slide.get("body") if isinstance(slide.get("body"), dict) else {}
        ticket = slide_body.get("ticket") or ""
        if slide_code == 200 and isinstance(ticket, str) and ticket:
            captcha = {"nonce": nonce, "ticket": ticket, "randstr": slide_body.get("randstr") or ""}
            claim = await _liuguang_api(page, "/api/account/checkin", "POST", {"captcha": captcha})
            return _liuguang_slide_result(claim)
        if slide_code in (429, 401, 403) and slide_body.get("code") != "captcha_failed":
            # 频率/封禁/会话类 4xx: 换挑战也救不了, 直接归因
            reason = "rate_limited" if slide_code == 429 else "auth_required"
            return fail_result(
                reason, detail=f"slide HTTP {slide_code} {str(slide_body.get('error') or '')[:80]}",
                adapter=kind, stage="captcha",
            )
        last_err = f"slide HTTP {slide_code} {str(slide_body.get('error') or slide.get('_err') or '')[:80]}"
        print(f"  liuguang: attempt {attempt} slide failed: {last_err}", flush=True)

    # 本地 masked-NCC 整批失败(站点改版/坐标系变化):交 slidex slider_cdp
    # 附着同页求解。远端只操作已有 DOM,必须先把 UI 铺到滑块对话框弹出
    # (本地通道全程 API fetch,页面没有滑块 DOM——不铺 UI 远端必 slider_not_found)。
    # 远端 solve 成功 = 页面滑块已放行,直接刷新签到状态(若已代签则转 ALREADY)。
    if await _liuguang_open_slider_ui(page) and await _liuguang_slidex_remote_solve(page):
        print("  liuguang: slidex remote solve ok, re-checking status", flush=True)
        post = await _liuguang_api(page, "/api/account/checkin")
        if post.get("_http_status") == 200:
            st2 = post.get("body") if isinstance(post.get("body"), dict) else {}
            if st2.get("checkedIn"):
                return confirmed_done_result(
                    f"liuguang 已签到 (slidex 远端求解, balance={st2.get('balance')})",
                    adapter=kind,
                )
        return fail_result(
            "captcha_remote_unconfirmed",
            detail="liuguang slidex 远端求解成功但 checkin 状态未确认,留待下轮重试",
            adapter=kind, stage="confirm", keep_pending=True,
        )

    return fail_result("captcha_failed", detail=f"liuguang {last_err}", adapter=kind, stage="captcha")


async def _91token_ensure_ui(page, site_url: str, adapter: SiteAdapter) -> bool:
    """打开 /profile 并等到可交互; 已签到直接返回 False(调用方复查状态)."""
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception as e:
        print(f"  91token goto warning (continuing): {e}", flush=True)
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)
    if await wait_out_cloudflare(page, CF_WAIT_S):
        return False
    return True


async def _91token_open_slider(page) -> str:
    """点「立即签到」铺出安全验证弹窗. 返回 ok / already / error."""
    clicked = await page.evaluate("""() => {
      const b = Array.from(document.querySelectorAll('button'))
        .filter((e) => e.getBoundingClientRect().width > 0 && !e.disabled)
        .find((e) => (e.innerText || '').includes('立即签到'));
      if (b) { b.click(); return true; }
      return false;
    }""")
    if not clicked:
        # 页面上没有可点的「立即签到」——多半已签到
        txt = await page_text(page, 500) or ""
        if "已签到" in txt or "已领取" in txt:
            return "already"
        return "error"
    # 前端有最长 2 秒网络检测,再渲染 React Aria 滑块
    for _ in range(12):
        await page.wait_for_timeout(400)
        if await page.locator(".slider__thumb").count():
            return "ok"
    return "error"


async def _91token_verify_via_ui(page, solved: dict) -> tuple[bool, str]:
    """按给定 x 拖 thumb 释放触发 verify. 返回 (verify 是否成功,实发 x)."""
    W, PS = solved["W"], solved["PS"]
    target = int(solved["iouX"])
    tb = await page.locator(".slider__thumb").bounding_box()
    tr = await page.locator(".slider__track").bounding_box()
    if not tb or not tr:
        return False, "no_geometry"
    sx, sy = tb["x"] + tb["width"] / 2, tb["y"] + tb["height"] / 2
    # React Aria 拖动是「相对抓取点位移 × trackW/(max-min)」——thumb 中心
    # 不在 track 起点(有 12px 内偏移),必须按位移算,不能按 track 绝对坐标。
    delta = target / max(1, W - PS) * tr["width"]
    await page.mouse.move(sx, sy)
    await page.mouse.down()
    steps = 25
    for k in range(1, steps + 1):
        jitter = math.sin(k / 3) * 1.2
        await page.mouse.move(sx + delta * k / steps, sy + jitter)
        await page.wait_for_timeout(20 + (k % 3) * 12)
    await page.wait_for_timeout(120)
    await page.mouse.up()
    await page.wait_for_timeout(2000)
    state = await page.evaluate("""() => {
      const t = document.body.innerText || '';
      return { modal: !!document.querySelector('.slider__thumb'),
               done: /今日已签到|签到成功|已签到/.test(t) && !document.querySelector('.slider__thumb'),
               fail: /失败或已过期|验证失败/.test(t) };
    }""")
    return (bool(state.get("done")), str(target))


async def _91token_refresh_puzzle(page) -> bool:
    """失败后点「刷新拼图」换新题; 返回是否点中."""
    return bool(await page.evaluate("""() => {
      const b = Array.from(document.querySelectorAll('button'))
        .find((e) => (e.innerText || '').includes('刷新拼图'));
      if (b) { b.click(); return true; }
      return false;
    }"""))


async def _91token_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """91token.com 签到 — 自研拼图滑块专用流程(2026-11-27).

    站点前端是 New API 二开 fork,但签到先弹自研拼图安全验证,通用
    newapi_profile 通道点完「立即签到」只能停在滑块弹窗(no_confirm)。
    本通道还原前端协议:立即签到 → 滑块弹窗 → 页内 IoU/NCC 求解缺口 x
    → CDP 真拖 thumb 释放自动 verify(带会话 token,无需读取凭据) →
    签到成功 toast / 已签到卡。失败点「刷新拼图」换题重试。
    """
    kind = "91token"
    site_url = adapter.url or "https://91token.com/profile"
    print(f"  91token flow: {adapter.name} -> {site_url}", flush=True)
    if not await _91token_ensure_ui(page, site_url, adapter):
        return fail_result("cloudflare", adapter=kind)

    opened = await _91token_open_slider(page)
    if opened == "already":
        return confirmed_done_result("91token 今日已签到", adapter=kind)
    if opened != "ok":
        return fail_result(
            "no_confirm",
            detail="91token 未铺出安全验证弹窗(会话失效或签到入口变更)",
            adapter=kind, stage="ui",
        )

    last_err = ""
    for attempt in range(1, _91TOKEN_SLIDE_MAX_TRIES + 1):
        try:
            solved = await page.evaluate(_91TOKEN_SOLVE_JS)
        except Exception as e:
            last_err = f"solve JS: {e}"
            break
        if not isinstance(solved, dict) or solved.get("err"):
            last_err = f"solve: {(solved or {}).get('err')}"
            break
        iou_x, ncc_x = int(solved["iouX"]), int(solved["nccX"])
        agree = abs((ncc_x - 7) - iou_x) <= 6
        print(
            f"  91token: attempt {attempt} solve x={iou_x} "
            f"(iou={solved['iou']:.2f}, ncc={ncc_x}({solved['ncc']:.2f}), agree={agree})",
            flush=True,
        )
        # IoU 是主判据(4/4 样本精确); NCC 与 IoU-7 互证时再 strengthen 日志。
        ok, posted = await _91token_verify_via_ui(page, solved)
        if ok:
            txt = await page_text(page, 600) or ""
            m = re.search(r"(?:今天|今日)\s*\+\s*[¥￥$]?\s*([\d.]+)", txt)
            reward = m.group(1) if m else None
            detail = "91token 滑块验证通过并签到成功"
            if reward:
                detail += f" (+¥{reward})"
            return ok_result(
                "OK", adapter=kind, detail=detail,
                action=ActionEvidence(
                    kind="cdp_drag", target=".slider__thumb → captcha/verify",
                    attempted_at=datetime.now().isoformat(timespec="seconds"),
                ),
                confirmation=dom_confirmation(
                    f"签到成功 今天 +¥{reward}" if reward else "已签到", done_state=True
                ),
                pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE",
                attribution="runner",
            )
        last_err = f"verify x={posted} not accepted (iou={solved['iou']:.2f})"
        if attempt < _91TOKEN_SLIDE_MAX_TRIES:
            if not await _91token_refresh_puzzle(page):
                break
            await page.wait_for_timeout(2200)
    return fail_result(
        "captcha_failed", detail=f"91token {last_err}", adapter=kind, stage="confirm",
        keep_pending=True,
    )


def is_howtofix_site(site_url: str) -> bool:
    """howtofix.id HowToFix 站判定."""
    return "howtofix.id" in (site_url or "").lower()


def is_howtofix_name(name: str) -> bool:
    """howtofix 站点名称判定."""
    return "howtofix" in (name or "").lower()


def _howtofix_device_id() -> str:
    """Reproduce howtofixcli's device fingerprint (chunk-ZDRKAGKM hwid v1):
    darwin → IOPlatformUUID; fallback hostname. device_id = HMAC-SHA256
    (key='howtofix-cli-hwid-v1', msg=UUID) hex[:32]. 服务端按 device 去重
    「device already claimed」。
    """
    import hashlib as _hashlib
    import platform as _platform
    import subprocess as _subprocess
    value = ""
    try:
        if _platform.system() == "Darwin":
            out = _subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
            value = m.group(1) if m else ""
    except Exception:
        value = ""
    if not value:
        value = _platform.node() or "unknown-host"
    import hmac as _hmac
    return _hmac.new(
        "howtofix-cli-hwid-v1".encode(), value.encode(), _hashlib.sha256
    ).hexdigest()[:32]


async def howtofix_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """howtofix (howtofix.id / HowToFix) 签到 — 2026-11-14 接入的专用 CLI 协议流程。

    站点把网页签到在服务端禁用了:POST /api/user/checkin(网页 Bearer)恒回
    200 + {"success":false,"message":"Daily check-in is available in the
    HowToFix CLI only"}。真签到入口是 CLI 网关(逆向 howtofixcli@0.7.46):
      POST https://api.howtofix.id/v1/cli/checkin
      Headers: Authorization: Bearer <sk- API key>
               X-HowToFix-Device: <hwid 指纹, HMAC-SHA256('howtofix-cli-hwid-v1', IOPlatformUUID)[:32]>
               X-HowToFix-Client: CLI (0.7.46)
    - GET 同路径 → {"data":{"checked_in_today":bool, "enabled":bool,...}}
    - POST success:true → {"data":{"checkin_date","quota_awarded"}} (quota/500000 = USD)
    - 已签再 POST → message 带 already/claimed 语义; blocked → device/account 拦截
    api.howtofix.id 有 Cloudflare 1010 TLS 指纹拦截(裸 urllib/python-requests 全被拒),
    所以必须借 9222 浏览器上下文发 fetch(真实 Chrome TLS 指纹)。

    sk- key 来自账密文件 get_account_credential('howtofix')[1](第二行),经
    /keys UI「复制」取得;token 不出页面、不落日志。
    """
    kind = adapter.kind or "howtofix"
    print(f"  howtofix CLI flow: {adapter.name}", flush=True)

    creds = get_account_credential(adapter.name)
    api_key = creds[1].strip() if creds else ""
    if not api_key.startswith("sk-"):
        return fail_result(
            "auth_required",
            detail="howtofix: no sk- API key registered in accounts file",
            adapter=kind, stage="auth",
        )

    device_id = _howtofix_device_id()
    try:
        # 打开站点页(借会话环境;fetch 是跨域 CORS-open 的 API 域,不受站点同源限制)
        # 用 adapter.url 而非硬编码,URL 漂移时 yaml/DB 改了即生效。
        try:
            await page.goto(adapter.url or "https://howtofix.id/profile", wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            await asyncio.sleep(3)
        except Exception:
            pass

        js = """async ([key, did]) => {
            const H = {'Authorization': 'Bearer ' + key,
                       'X-HowToFix-Device': did,
                       'X-HowToFix-Client': 'CLI (0.7.46)'};
            try {
                const g = await fetch('https://api.howtofix.id/v1/cli/checkin', {method:'GET', headers:H});
                const gj = await g.json().catch(() => ({}));
                if (g.status === 401 || g.status === 403) {
                    return {stage:'auth', status:g.status, body:JSON.stringify(gj).slice(0,160)};
                }
                const d = (gj && gj.data) || {};
                if (gj.success && d.checked_in_today) {
                    return {stage:'already', quota_today:Number(d.quota_today ?? 0) || 0};
                }
                if (gj.success && d.enabled === false) {
                    return {stage:'disabled'};
                }
                // 未签 → POST
                const p = await fetch('https://api.howtofix.id/v1/cli/checkin', {method:'POST', headers:H});
                const pj = await p.json().catch(() => ({}));
                if (pj.success === true) {
                    return {stage:'claimed', quota_awarded:Number((pj.data||{}).quota_awarded ?? 0) || 0};
                }
                const msg = typeof pj.message === 'string' ? pj.message : `gateway answered ${p.status}`;
                // 只认实测到的已签语义(already/claimed/once per day);「签到|今日」等
                // 宽匹配会把「签到失败/维护中」误判 ALREADY(zerocat/huaweicloud 同款假阳性)。
                if (/already|claimed|once per day/i.test(msg)) {
                    return {stage:'already', message:msg.slice(0,120)};
                }
                return {stage:'error', status:p.status, message:msg.slice(0,160)};
            } catch (e) {
                return {stage:'exception', message:String(e && e.message || e).slice(0,120)};
            }
        }"""
        res = await page.evaluate(js, [api_key, device_id])
    except Exception as exc:
        # evaluate 挂了(页面被 CF 整页拦/浏览器侧网络异常)属网关链路问题,
        # 归 upstream_unavailable,不落 no_confirm(那是「点击后无确认」语义)。
        return fail_result("upstream_unavailable", detail=f"howtofix fetch failed: {str(exc)[:100]}", adapter=kind, stage="gateway")

    stage = res.get("stage")
    if stage == "claimed":
        quota = res.get("quota_awarded", 0)
        dollars = round(quota / 500000.0, 4)
        detail = f"howtofix CLI 签到成功 (+${dollars:.2f})"
        action = ActionEvidence(
            kind="api_post",
            target="/v1/cli/checkin",
            attempted_at=datetime.now().isoformat(timespec="seconds"),
        )
        return ok_result(
            "OK", adapter=kind, detail=detail, action=action,
            confirmation=dom_confirmation(f"check-in successful +${dollars:.2f}", done_state=True),
            pre_state="PENDING", post_state="DONE", transition="PENDING_TO_DONE", attribution="runner",
        )
    if stage == "already":
        quota = res.get("quota_today", 0)
        dollars = round(quota / 500000.0, 4)
        msg = res.get("message") or (f"今日已签到 (+${dollars:.2f})" if quota else "今日已签到")
        return ok_result(
            "ALREADY", adapter=kind, detail=f"howtofix {msg}",
            action=ActionEvidence(kind="none"),
            confirmation=dom_confirmation(msg, done_state=True),
            pre_state="DONE", post_state="DONE", transition="NONE", attribution="site",
        )
    if stage == "auth":
        return fail_result("auth_required", detail=f"howtofix gateway rejected key ({res.get('status')})", adapter=kind, stage="auth")
    if stage == "disabled":
        return fail_result("no_grant", detail="howtofix checkin disabled for this account", adapter=kind, stage="confirm")
    if stage == "exception":
        return fail_result("upstream_unavailable", detail=f"howtofix gateway unreachable: {res.get('message','')}", adapter=kind)
    return fail_result("no_grant", detail=f"howtofix: {res.get('message') or res}", adapter=kind, stage="confirm")


def is_huaweicloud_site(site_url: str) -> bool:
    """developer.huaweicloud.com 华为云开发者成长中心判定."""
    u = (site_url or "").lower()
    return "developer.huaweicloud.com" in u or "huaweicloud.com/grow" in u


def is_huaweicloud_name(name: str) -> bool:
    """huaweicloud 站点名称判定."""
    n = (name or "").lower()
    return "huaweicloud" in n or "华为云" in n


def is_dygyz_site(site_url: str) -> bool:
    """dygyz.pmcat.top 专属站判定.

    2026-11-01 收紧:原来的宽匹配 "pmcat.top" 会把 plan.pmcat.top(PM-Plan,
    滑块验证签到)一起吞掉;这里只认 dygyz 子域,pap.pmcat.top 继续按原样
    匹配(pap 走自身 yaml 条目,不依赖本谓词)。
    """
    u = (site_url or "").lower()
    return "dygyz.pmcat.top" in u or ("pmcat.top" in u and "plan.pmcat.top" not in u)


def is_dygyz_name(name: str) -> bool:
    """dygyz 站点名称判定."""
    n = (name or "").lower()
    return "dygyz" in n


def is_mulink_site(site_url: str) -> bool:
    """demo.dev2.mulink.top 专属站判定."""
    u = (site_url or "").lower()
    return "dev2.mulink.top" in u or ("mulink" in u and "top" in u)


async def mulink_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """mulink (demo.dev2.mulink.top) 签到。

    2026-09-06 前端改版:签到从 /wallet 直显改为「点导航里的 钱包 → 进入 /wallet
    iframe → 额度池卡片里的「领取」按钮」；若直接 goto /wallet 会被 shell 重定向送回
    shell。2026-09-12 再次改版:shell 迁至 /os-desktop(旧 /dashboard/overview 302 到新页),
    新 shell 侧边栏默认已展开。因此必须:
      1) 打开 /os-desktop shell;侧边栏默认展开,钱包不可见时才点 Open navigation 展开
      2) 点「钱包」菜单项,等 /wallet iframe 出现
      3) 在 iframe 额度池里点「领取」(可领) 或判定「今日已领取」(已领)
    确认文案「今日已领取 / 今天 +」或按钮变「签到」/已领状态。
    2026-09-13 措辞改版:额度池 CTA 文案从「领取」改为「签到」(副标题「余额不满足
    领取条件」只是常驻说明,按钮 enabled 可点),点击成功后按钮消失、副标题变
    「今日已打卡」+ CTA 位变「今天已打卡」+ 日历当日翻 ✓。已领预判/确认门同补
    「打卡」措辞(「领取」措辞保留向后兼容)。
    """
    kind = adapter.kind or "mulink"
    print(f"  mulink flow: {adapter.name}", flush=True)
    # 2026-10-08 改版: 前端 SPA 架构改用 /next?app=wallet 直达内嵌钱包模态 (No-IFrame)。
    # 旧路由 /os-desktop 与 /wallet 均 302/重定向至 /next。
    shell_url = adapter.url if (adapter.url and "next?app=wallet" in adapter.url) else "https://demo.dev2.mulink.top/next?app=wallet"

    try:
        await page.goto(shell_url, wait_until="networkidle", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await wait_text_ready(page, 40, max(adapter.ready_rounds or 12, 15))
    await asyncio.sleep(3)

    async def get_wallet_container():
        # 1. 2026-10-08 新架构: 内嵌模态卡片 (No-IFrame), 直接存在于主页面 page
        try:
            ptext = await page.evaluate("() => document.body ? document.body.innerText : ''")
            if "额度池" in ptext:
                return page
        except Exception:
            pass

        # 2. 向后兼容旧架构: 检查是否有 /wallet iframe
        for f in page.frames:
            if "/wallet" in (f.url or ""):
                return f

        return None

    wf = await get_wallet_container()

    # 若未直接展示额度池模态(例如跳转到了纯 /next)，尝试在主页面点击「钱包」唤起模态
    if wf is None:
        for sel in [
            'button:text-is("钱包")',
            'button[title="钱包"]',
            'a[title="钱包"]',
            'button:has-text("钱包")',
            'a:has-text("钱包")',
        ]:
            try:
                wallet_btn = page.locator(sel).first
                if await wallet_btn.count() and await wallet_btn.is_visible():
                    await wallet_btn.click(timeout=4000, force=True)
                    await asyncio.sleep(2)
                    wf = await get_wallet_container()
                    if wf is not None:
                        break
            except Exception:
                continue

    # 等待钱包容器 (页面模态或 iframe) 就绪
    for _ in range(8):
        if wf is not None:
            break
        await asyncio.sleep(1)
        wf = await get_wallet_container()

    if wf is None:
        text = await page_text(page, 700)
        return fail_result("no_wallet_frame", detail=text[:120], adapter=kind, stage="action")

    # 已领态预判:「今日已领取/今日已领」(旧措辞)、「今日已打卡/今天已打卡」
    # (2026-09-13 新措辞)。注意未签页脚注只有「本月已领」,不含「今日已领」。
    wtext = await wf.evaluate("document.body ? document.body.innerText : ''")
    if (
        "今日已领取" in wtext or "今日已领" in wtext
        or "今日已打卡" in wtext or "今天已打卡" in wtext
    ):
        detail = "text=今日已打卡" if "已打卡" in wtext else "text=今日已领取"
        return confirmed_done_result(detail, adapter=kind)

    # 找额度池「领取」按钮
    # 根因(2026-09-07):mulink 额度池卡片头<button>文本为「额度池/本周期还可领取 1 次」,
    # 也命中 has-text("领取")("可领取"子串),且 DOM 顺序排在真领取按钮之前,.first 会点错
    # 到卡片折叠头而非签到。改为按「精确文本=领取」定位(:text-is),实测只命中真领取按钮。
    # 2026-09-13:CTA 文案改为「签到」,精确 text-is 实测唯一命中真按钮
    # (卡片头「额度池/余额不满足领取条件」与「取消」均不含「签到」,无碰撞)。
    claim = None
    for sel in [
        'button:text-is("领取")',
        'button:text-is("今日领取")',
        'button:text-is("签到领取")',
        'button:text-is("签到")',
        'button:text-is("打卡")',
        'button:has-text("领取"):not(:has-text("已领取"))',
    ]:
        try:
            loc = wf.locator(sel).first
            if await loc.count():
                txt = (await loc.inner_text()).strip()
                # 精确文本命中即为真领取按钮;模糊命中再排除折叠头(含"本周期/额度池"等)
                if txt in ("领取", "今日领取", "签到领取", "签到", "打卡"):
                    claim = loc
                    break
                if "领取" in txt and "已领取" not in txt and "本周期" not in txt and "额度池" not in txt:
                    claim = loc
                    break
        except Exception:
            continue
    if claim is None:
        return fail_result("no_button", detail=(wtext[:80] if "额度池" not in wtext else wtext[wtext.find("额度池"):wtext.find("额度池")+200]), adapter=kind, stage="action")

    print(f"  mulink 领取 click", flush=True)
    try:
        await claim.click(timeout=4000, force=True)
    except Exception as e:
        return fail_result("click_failed", detail=str(e)[:100], adapter=kind)
    await asyncio.sleep(5)

    wtext2 = await wf.evaluate("document.body ? document.body.innerText : ''")
    if (
        "今日已领取" in wtext2 or "今日已领" in wtext2 or "今天 +" in wtext2
        or "今日已打卡" in wtext2 or "今天已打卡" in wtext2
    ):
        return confirmed_done_result(
            "打卡成功" if "已打卡" in wtext2 else "领取成功", adapter=kind,
            action=ActionEvidence(
                kind="dom_click", target="claim",
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            ),
        )
    # 按钮变「签到」或额度池显示成功
    return fail_result("no_confirm", detail=(wtext2[:80] if "额度池" not in wtext2 else wtext2[wtext2.find("额度池"):wtext2.find("额度池")+200]), adapter=kind)


XMIAOM_HOST = "ai.xmiaom.com"
XMIAOM_ORIGIN = f"https://{XMIAOM_HOST}"
XMIAOM_DASHBOARD_URL = f"{XMIAOM_ORIGIN}/dashboard/overview"
XMIAOM_SIGNIN_URL = f"{XMIAOM_ORIGIN}/sign-in?redirect=%2Fdashboard%2Foverview"
# 2026-10-27 实测: /api/user/self 在**已登录**状态下也回 401(该部署要求
# New-Api-User 头), 所以不能拿它当"会话是否失效"的证据。注销只认 fetch 成功。
# 2026-10-27 实证: LinuxDO 授权页点了「允许」偶发不回跳(30s 超时), 隔 3s
# 重跑同一流程即成功。重试窗口用来避免把站点级 wall clock 撑爆。
XMIAOM_SSO_RETRY_DELAY_S = 3.0
XMIAOM_SSO_RETRY_WINDOW_S = 60.0
# 登录后 SPA 外壳先渲染(body 已有导航文本), 签到卡片还要再等几秒才挂载;
# 只等 wait_text_ready 会在卡片出现前就扫描, 误报 no_button。
XMIAOM_CARD_WAIT_S = 20.0


def is_xmiaom_site(site_url: str) -> bool:
    """咕嘎咕嘎 (ai.xmiaom.com) 专属站判定."""
    u = (site_url or "").lower()
    return "xmiaom.com" in u


def is_xmiaom_name(name: str) -> bool:
    """咕嘎咕嘎名称判定."""
    n = (name or "").lower()
    return "咕嘎" in n or "xmiaom" in n


async def _xmiaom_on_site(page) -> bool:
    """当前页面是否停在站点源上 (相对路径 fetch 只在这个源上有效)."""
    try:
        return urlparse(await page_url(page) or "").hostname == XMIAOM_HOST
    except Exception:
        return False


async def xmiaom_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """咕嘎咕嘎生图站 (ai.xmiaom.com) 专用签到流程.

    架构与业务特征:
    1. 签到页位于 /dashboard/overview (原 /profile 不再提供签到功能).
    2. 主 CTA 按钮: button:has-text("立即签到").
    3. 已签到态: button:has-text("已签到") (处于 disabled 状态) 或页面文本包含「已签到」.
    4. 会话新鲜度要求 (2026-10-27 起强制):
       服务端 POST /api/user/daily-reward 只接受「当天登录」的会话。过期会话
       即使页面仍显示登录态, 点击也会被静默拒绝(无请求/无确认)或页面直接
       不渲染「立即签到」(no_button)。因此**每次签到前**先 GET /api/user/logout
       (仅本站) 再走 LinuxDO OAuth 重新登录, 铸造当日会话; 注销前先确认页面
       在 ai.xmiaom.com 源上(否则先回站点根), 注销后用 /api/user/self 的 401
       确认会话真失效, SSO 超时则原地重试一次。
       点击后若仍出现 checkin_login_required / "签到需要当天登录的会话", 再刷新一次。
    5. LinuxDO 登录要求:
       在 /sign-in 页面必须先勾选服务协议复选框 (span[role=checkbox]),再点击「使用 LinuxDO 继续」.
    """
    kind = adapter.kind or "xmiaom"
    site_url = adapter.url or XMIAOM_DASHBOARD_URL
    if "/profile" in site_url:
        site_url = XMIAOM_DASHBOARD_URL

    print(f"  xmiaom flow: {adapter.name} ({site_url})", flush=True)

    async def _ensure_sso():
        if "/sign-in" not in (page.url or ""):
            try:
                await page.goto(XMIAOM_SIGNIN_URL, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
                await asyncio.sleep(1.0)
            except Exception:
                pass
        await check_terms(page)
        await asyncio.sleep(0.3)
        sso_status = await try_linuxdo_sso(page, origin_host=XMIAOM_HOST, browser=browser)
        return sso_status

    async def _logout_site() -> str:
        """Log this site out, from the site's own origin. Returns ok/not_on_site/failed.

        相对路径 fetch 必须落在 ai.xmiaom.com 上。未登录被直送 connect.linux.do、
        或初始 goto 落在 Cloudflare 挑战页时, 页面可能停在别的源, 此时注销会打到
        错误的 origin 并静默失效, 后面仍拿旧会话去签到就会复现 no_button。
        注销后无法用 API 复核(gemai 式 New-Api-User 头缺失时 /api/user/self 对
        有效会话也回 401), 真正的验证是随后的 OAuth 往返 + 页面能渲染仪表盘。
        P0: 只调站内 /api/user/logout, 绝不清 9222 其它域 Cookie/localStorage。
        """
        if not await _xmiaom_on_site(page):
            try:
                await page.goto(XMIAOM_ORIGIN + "/", wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            except Exception:
                pass
            if not await _xmiaom_on_site(page):
                print("  xmiaom: logout skipped, page not on site origin", flush=True)
                return "not_on_site"
        try:
            ok = await page.evaluate(
                """async () => {
                    try {
                        const r = await fetch('/api/user/logout');
                        return !!r.ok;
                    } catch (e) { return false; }
                }"""
            )
        except Exception as e:
            print(f"  xmiaom: logout call failed: {type(e).__name__}", flush=True)
            return "failed"
        if not ok:
            print("  xmiaom: logout returned non-OK", flush=True)
            return "failed"
        return "ok"

    async def _force_fresh_login() -> tuple[str, str]:
        """Mint a new same-day session before checking in. Returns (sso_status, logout_state).

        2026-10-27 起站点规则: /api/user/daily-reward 只接受当天创建的会话。
        过期会话即使页面仍显示登录态, 点击后也会被服务端静默拒绝(无请求/无确认),
        表现为 30s 后 no_confirm 或直接 no_button。因此每次先做本站 logout,
        再走 LinuxDO SSO 重新登录。logout 失败不阻断: OAuth 往返本身会签发新
        会话, 但失败状态会进日志和失败 detail, 便于事后定位。
        SSO 偶发 TIMEOUT(授权页点了「允许」但没回跳): 窗口内重试一次。
        """
        print("  xmiaom: forcing fresh same-day login...", flush=True)
        started = time.monotonic()
        logout_state = await _logout_site()
        await asyncio.sleep(0.5)
        sso_status = await _ensure_sso()
        if (
            sso_status != "OK"
            and sso_status == "TIMEOUT"
            and time.monotonic() - started < XMIAOM_SSO_RETRY_WINDOW_S
        ):
            print("  xmiaom: SSO TIMEOUT, retrying once...", flush=True)
            await asyncio.sleep(XMIAOM_SSO_RETRY_DELAY_S)
            sso_status = await _ensure_sso()
        print(f"  xmiaom: fresh login state logout={logout_state} sso={sso_status}", flush=True)
        return sso_status, logout_state

    # 1. 访问 /dashboard/overview
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    # 2. 每次签到前强制重新登录(站点只认当天会话), 再回到签到页
    fresh_status, logout_state = await _force_fresh_login()
    if fresh_status != "OK":
        return fail_result(
            "auth_failed",
            detail=f"fresh login: sso={fresh_status} logout={logout_state}",
            adapter=kind,
        )
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
        await wait_text_ready(page, 30, adapter.ready_rounds)
    except Exception:
        pass

    cur_url = await page_url(page)
    cur_text = await page_text(page, 600)

    # 3. 兜底: 刷新会话后仍落在登录页/登出态, 再走一次 SSO
    if is_auth_page_url(cur_url) or looks_logged_out(cur_text):
        print("  xmiaom: still unauthenticated after fresh login, retrying SSO...", flush=True)
        sso_res = await _ensure_sso()
        if sso_res != "OK":
            return fail_result("auth_failed", detail=f"SSO: {sso_res}", adapter=kind)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            await wait_text_ready(page, 30, adapter.ready_rounds)
        except Exception:
            pass

    # 3.5 等签到卡片挂载: SPA 外壳先到(body 已有导航文本), 卡片常晚 2-10s。
    # 只靠 wait_text_ready 会在卡片出现前就扫描, 误报 no_button。
    await wait_for_any_visible(
        page,
        ['button:has-text("立即签到")', 'button:has-text("已签到")'],
        XMIAOM_CARD_WAIT_S,
        trusted_sign=True,
    )

    # 4. 检查是否今日已签 (幂等性判断)
    done_btn = page.locator('button:has-text("已签到"), button[data-disabled]:has-text("签到")').first
    if await done_btn.count() > 0 and await done_btn.is_visible(timeout=1000):
        btn_txt = (await done_btn.inner_text()).strip()
        if "已签到" in btn_txt:
            print(f"  xmiaom: already checked in ({btn_txt})", flush=True)
            return confirmed_done_result("已签到", adapter=kind)

    already_sig = await already_done(
        page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
    )
    if already_sig:
        print(f"  xmiaom: already checked in ({already_sig})", flush=True)
        return confirmed_done_result(already_sig, adapter=kind)

    # 5. 查找立即签到 CTA
    cta_btn = page.locator('button:has-text("立即签到")').first
    if await cta_btn.count() == 0 or not await cta_btn.is_visible(timeout=3000):
        text_now = await page_text(page, 500)
        if "已签到" in text_now:
            return confirmed_done_result("已签到", adapter=kind)
        return fail_result("no_button", detail="button:has-text('立即签到') not found", adapter=kind)

    action = ActionEvidence(
        kind="dom_click",
        target='button:has-text("立即签到")',
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )

    # 6. 点击立即签到
    print("  xmiaom: clicking 立即签到...", flush=True)
    try:
        await cta_btn.click(timeout=3000)
    except Exception as click_err:
        print(f"  xmiaom click fallback force: {click_err}", flush=True)
        await cta_btn.click(timeout=3000, force=True)

    await asyncio.sleep(1.0)
    await handle_post_click_dialogs_if_needed(page)

    # 7. 轮询签到确认及当日前置会话异常 (checkin_login_required)
    for _ in range(12):
        await asyncio.sleep(0.8)
        text_poll = await page_text(page, 900)

        # 7.1 检查当日前置会话校验失败 (checkin_login_required)
        if "签到需要当天登录的会话" in text_poll or "checkin_login_required" in text_poll:
            print("  xmiaom: stale session detected (checkin_login_required), re-authenticating...", flush=True)
            await _logout_site()
            sso_res = await _ensure_sso()
            if sso_res != "OK":
                return fail_result("auth_failed", detail=f"SSO refresh: {sso_res}", adapter=kind, action=action)
            try:
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                await wait_text_ready(page, 30, adapter.ready_rounds)
            except Exception:
                pass
            cta_btn2 = page.locator('button:has-text("立即签到")').first
            if await cta_btn2.count() > 0 and await cta_btn2.is_visible(timeout=3000):
                await cta_btn2.click(timeout=3000)
                await asyncio.sleep(1.0)
                await handle_post_click_dialogs_if_needed(page)

        # 7.2 检查成功标志
        if is_valid_checkin_confirm(text_poll):
            sig = confirm_signal(text_poll) or "签到成功"
            print(f"  xmiaom confirm: {sig}", flush=True)
            return ok_result(
                "OK", adapter=kind, detail=sig, action=action,
                confirmation=dom_confirmation(sig),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )

        done_btn2 = page.locator('button:has-text("已签到"), button[data-disabled]:has-text("签到")').first
        if await done_btn2.count() > 0 and await done_btn2.is_visible(timeout=500):
            print("  xmiaom confirm: button turned to 已签到", flush=True)
            return ok_result(
                "OK", adapter=kind, detail="已签到", action=action,
                confirmation=dom_confirmation("已签到"),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )

    # 兜底再次判断
    already_final = await already_done(
        page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
    )
    if already_final:
        return confirmed_done_result(already_final, adapter=kind, action=action)

    text_final = await page_text(page, 900)
    if "签到成功" in text_final or "已获得" in text_final:
        return ok_result(
            "OK", adapter=kind, detail="签到成功", action=action,
            confirmation=dom_confirmation("签到成功"),
            pre_state="PENDING", post_state="DONE",
            transition="PENDING_TO_DONE", attribution="runner",
        )

    return fail_result("no_confirm", detail=text_final[:100], adapter=kind, action=action)


def extract_captcha_token(raw_text: str) -> str:
    """Extract 4-6 character alphanumeric captcha token from vision LLM text.

    Prefers standalone 4-6 character tokens (handling backticks/quotes and chatty explanations).
    """
    if not raw_text:
        return ""
    stripped = raw_text.strip()

    # 1. Direct match or wrapped in quotes/backticks
    m_direct = re.fullmatch(r"[`\"'\s]*([A-Za-z0-9]{4,6})[`\"'\s]*", stripped)
    if m_direct:
        return m_direct.group(1)

    # 2. Markdown fenced block
    m_fence = re.search(r"```(?:\w+)?\s*([A-Za-z0-9]{4,6})\s*```", stripped)
    if m_fence:
        return m_fence.group(1)

    # 3. Explicit prefix like "code is: 2WB2S", "captcha is 5AHA9", "Answer: 2GML5"
    m_prefix = re.search(
        r"(?:captcha(?:\s+code)?|verification(?:\s+code)?|code|answer|result)\s*(?:is|:|=)\s*[`\"']?([A-Za-z0-9]{4,6})[`\"']?",
        stripped,
        re.I,
    )
    if m_prefix:
        return m_prefix.group(1)

    # 4. Mixed alphanumeric token (contains at least one digit)
    mixed_tokens = re.findall(r"\b(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{4,6}\b", stripped)
    if mixed_tokens:
        return mixed_tokens[0]

    # 5. Any 4-6 char token excluding common English words
    tokens = re.findall(r"\b[A-Za-z0-9]{4,6}\b", stripped)
    stop_words = {
        "image", "shown", "there", "characters", "exact", "output", "empty",
        "words", "which", "about", "above", "below", "code", "text", "here",
        "captcha", "answer", "result", "please", "thanks", "thank", "hello",
        "helps", "hope", "this", "that", "with", "from", "your",
    }
    candidate_tokens = [t for t in tokens if t.lower() not in stop_words]
    if candidate_tokens:
        return candidate_tokens[0]

    # Fallback: clean all non-alphanumeric chars if short
    cleaned = re.sub(r"[^a-zA-Z0-9]", "", stripped)
    if 4 <= len(cleaned) <= 6:
        return cleaned
    return cleaned[:6] if cleaned else ""


def _vision_models() -> list[str]:
    """Resolve the ordered vision-model chain (primary first, then fallbacks).

    Why a chain: single upstream degrades without warning — 2026-11-14/15/16
    连续三天 jianzhile 3/3 全败，日志显示每次 gemini-3.8-flash 首选超时、
    fallback (sensenova/grok) 识别准确率只有 ~1/3。2026-11-16 换主模型为
    `glm-5.3-flash`（同网关，验证码场景准确率更高），兜底 `deepseek-v4-flash`。
    2026-10-29 曾实证 glm-5.3-flash 多模态路由偶发挂 60s+，故保留调用级
    16s deadline——卡死时及时切到兜底而不是拖死站点预算。
    """
    primary = os.getenv("DAILY_CHECKIN_VISION_MODEL", "glm-5.3-flash").strip()
    fallback_raw = os.getenv(
        "DAILY_CHECKIN_VISION_FALLBACK_MODELS",
        "deepseek-v4-flash",
    )
    chain: list[str] = []
    for m in [primary, *fallback_raw.split(",")]:
        m = m.strip()
        if m and m not in chain:
            chain.append(m)
    return chain or ["glm-5.3-flash"]


def _vision_call_deadline() -> float:
    """Wall-clock budget for ONE captcha recognition (whole model chain).

    Must stay well under the site budget: jianzhile 有 3 次弹窗重试, 站点默认 60s
    (SITE_TIMEOUT_S), 若单次识别能用满 60s, 3 次重试就永远跑不完 —— 2026-10-29
    改用 3 模型链后首跑 69.3s 失败正是这个原因。健康响应实测 ADD: 3.5-6.9s,
    故默认 16s 足够容纳「一个模型卡死 + 下一个正常返回」。
    """
    try:
        return max(3.0, float(os.getenv("DAILY_CHECKIN_VISION_CALL_DEADLINE", "16")))
    except Exception:
        return 16.0


def solve_captcha_with_vision(image_bytes: bytes, timeout: float = 10.0) -> str:
    """Use system-level vision LLM (glm-5.3-flash via new-api) to solve alphanumeric CAPTCHA.

    Notes & Configuration:
    - Host: configurable via DAILY_CHECKIN_VISION_API_BASE or system_config
    - Key: configurable via DAILY_CHECKIN_VISION_API_KEY or system_config('vision_api_key')
    - Model: glm-5.3-flash (configurable via DAILY_CHECKIN_VISION_MODEL)
    - Fallbacks: configurable via DAILY_CHECKIN_VISION_FALLBACK_MODELS
    - Total budget: DAILY_CHECKIN_VISION_CALL_DEADLINE (default 16s) bounds the whole
      chain so the caller's own captcha retry loop still fits inside the site timeout.
    - Cloudflare 1010 block: requires browser-like User-Agent.
    - max_tokens >= 1024 to prevent empty answers on reasoning models.
    - SSL: explicit cafile handling for macOS/Linux environments.
    """
    if not image_bytes:
        return ""

    api_base = os.getenv("DAILY_CHECKIN_VISION_API_BASE", "http://10.144.144.32:3000/v1").rstrip("/")
    if api_base.endswith("/chat/completions"):
        endpoint = api_base
    else:
        endpoint = f"{api_base}/chat/completions"

    api_key = os.getenv("DAILY_CHECKIN_VISION_API_KEY", "").strip()
    if not api_key:
        try:
            from checkin_core.store import SystemStore
            api_key = SystemStore().get_config("vision_api_key", "").strip()
        except Exception:
            api_key = ""
    if not api_key:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()

    if not api_key:
        print("  [vision captcha] error: DAILY_CHECKIN_VISION_API_KEY not configured", flush=True)
        return ""

    img_b64 = base64.b64encode(image_bytes).decode("ascii")

    ctx = ssl.create_default_context()
    for ca in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.exists(ca):
            try:
                ctx.load_verify_locations(ca)
                break
            except Exception:
                pass

    deadline = time.monotonic() + _vision_call_deadline()
    for model in _vision_models():
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            print("  [vision captcha] call deadline reached, giving up", flush=True)
            break
        # Per-model timeout never exceeds what's left of the whole-call budget.
        model_timeout = max(1.0, min(timeout, remaining))
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "This is an alphanumeric CAPTCHA image. Output ONLY the exact characters shown in the image, without any explanations, spaces, or formatting.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{img_b64}",
                            },
                        },
                    ],
                }
            ],
            "max_tokens": 1024,
            "temperature": 0.1,
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            },
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=model_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                raw = data["choices"][0]["message"].get("content", "").strip()
                token = extract_captcha_token(raw)
                if token:
                    return token
                print(f"  [vision captcha] {model}: empty/unparsable answer {raw[:40]!r}, trying next", flush=True)
        except Exception as e:
            print(f"  [vision captcha] {model} error: {e}", flush=True)
    return ""


def is_jianzhile_site(site_url: str) -> bool:
    """简直了 (jianzhile.vip) 专属站判定."""
    u = (site_url or "").lower()
    return "jianzhile.vip" in u


def is_jianzhile_name(name: str) -> bool:
    """简直了名称判定."""
    n = (name or "").lower()
    return "简直了" in n or "jianzhile" in n


async def _refresh_and_wait_new_captcha(modal, last_img_src: str) -> None:
    """点击「刷新验证码」并轮询至 img.src 发生实质变化，根除盲目 sleep 的竞态条件."""
    refresh_btn = modal.locator('button:has-text("刷新验证码")').first
    if await refresh_btn.count() > 0 and await refresh_btn.is_visible(timeout=1000):
        try:
            await refresh_btn.click()
        except Exception:
            pass
        img_loc = modal.locator("img").first
        for _ in range(30):
            await asyncio.sleep(0.1)
            try:
                new_src = await img_loc.get_attribute("src") or ""
                if new_src and new_src != last_img_src:
                    return
            except Exception:
                pass
        await asyncio.sleep(0.5)


async def jianzhile_checkin(page, adapter: SiteAdapter, browser=None) -> CheckinResult:
    """简直了 (jianzhile.vip/console/personal) 专属签到流程.

    业务与架构特征:
    1. 签到入口位于控制台个人中心: /console/personal
    2. 主 CTA 按钮: button:has-text("立即签到")
    3. 已签到态: button:has-text("已签到") (处于 disabled 状态) 或页面文本包含「已签到」/「今日已签到」
    4. 安全验证弹窗 (base64Captcha 字母数字验证码):
       点击立即签到后，前端弹出 Semi Design Modal (包含「安全验证」和验证码图片)。
       调用 vision LLM (glm-5.3-flash) 识别验证码图片，自动填入输入框并提交。
       支持在识别有误时点击「刷新验证码」自动重试 (最多 3 次)。
    """
    kind = adapter.kind or "jianzhile"
    site_url = adapter.url or "https://jianzhile.vip/console/personal"

    print(f"  jianzhile flow: {adapter.name} ({site_url})", flush=True)

    # 1. 访问 /console/personal
    try:
        await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        pass
    await bypass_chrome_interstitial_if_needed(page)
    await wait_text_ready(page, 30, adapter.ready_rounds)

    cur_url = await page_url(page)
    cur_text = await page_text(page, 600)

    # 2. 检查未登录态 (落到 /login 或页面出现登录特征)
    if is_auth_page_url(cur_url) or looks_logged_out(cur_text):
        print("  jianzhile: unauthenticated, attempting LinuxDO SSO...", flush=True)
        sso_res = await try_linuxdo_sso(page, origin_host="jianzhile.vip", browser=browser)
        if sso_res not in ("OK", "ALREADY"):
            return fail_result("auth_failed", detail=f"SSO: {sso_res}", adapter=kind)
        try:
            await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
            await wait_text_ready(page, 30, adapter.ready_rounds)
        except Exception:
            pass

    # 3. 检查是否今日已签 (幂等性判断)
    done_btn = page.locator('button:has-text("已签到"), button[data-disabled]:has-text("签到")').first
    if await done_btn.count() > 0 and await done_btn.is_visible(timeout=1000):
        btn_txt = (await done_btn.inner_text()).strip()
        if "已签到" in btn_txt:
            print(f"  jianzhile: already checked in ({btn_txt})", flush=True)
            return confirmed_done_result("已签到", adapter=kind)

    already_sig = await already_done(
        page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
    )
    if already_sig:
        print(f"  jianzhile: already checked in ({already_sig})", flush=True)
        return confirmed_done_result(already_sig, adapter=kind)

    # 4. 查找立即签到 CTA
    cta_btn = page.locator('button:has-text("立即签到")').first
    if await cta_btn.count() == 0 or not await cta_btn.is_visible(timeout=3000):
        text_now = await page_text(page, 500)
        if "已签到" in text_now:
            return confirmed_done_result("已签到", adapter=kind)
        return fail_result("no_button", detail="button:has-text('立即签到') not found", adapter=kind)

    action = ActionEvidence(
        kind="dom_click",
        target='button:has-text("立即签到")',
        attempted_at=datetime.now().isoformat(timespec="seconds"),
    )

    # 5. 点击立即签到
    print("  jianzhile: clicking 立即签到...", flush=True)
    try:
        await cta_btn.click(timeout=3000)
    except Exception as click_err:
        print(f"  jianzhile click fallback force: {click_err}", flush=True)
        await cta_btn.click(timeout=3000, force=True)

    await asyncio.sleep(1.2)

    # 6. 处理验证码弹窗 (最多重试 3 次)
    max_captcha_attempts = 3
    for attempt in range(max_captcha_attempts):
        modal = page.locator('.semi-modal, [role="dialog"], [role="alertdialog"]').first
        if await modal.count() == 0 or not await modal.is_visible(timeout=1500):
            # 没有弹窗，可能是免验证直接成功
            break

        modal_text = await modal.inner_text()
        if "安全验证" not in modal_text and "验证码" not in modal_text:
            break

        print(f"  jianzhile: captcha modal detected (attempt {attempt + 1}/{max_captcha_attempts})", flush=True)

        # 获取验证码图片
        img_loc = modal.locator("img").first
        if await img_loc.count() == 0 or not await img_loc.is_visible(timeout=2000):
            print("  jianzhile: captcha img not visible", flush=True)
            break

        img_src = await img_loc.get_attribute("src") or ""
        raw_bytes: bytes | None = None
        if "base64," in img_src:
            try:
                b64_part = img_src.split("base64,", 1)[1]
                raw_bytes = base64.b64decode(b64_part)
            except Exception as e:
                print(f"  jianzhile: b64 decode err: {e}", flush=True)

        if not raw_bytes:
            try:
                raw_bytes = await img_loc.screenshot()
            except Exception as e:
                print(f"  jianzhile: img screenshot err: {e}", flush=True)

        if not raw_bytes:
            print("  jianzhile: failed to get captcha image bytes", flush=True)
            break

        # 调用视觉模型识别
        code = await asyncio.to_thread(solve_captcha_with_vision, raw_bytes)
        print(f"  jianzhile: vision recognized captcha = '{code}'", flush=True)

        if not code:
            # 刷新验证码重试 (消除竞态: 等待 img.src 变更)
            await _refresh_and_wait_new_captcha(modal, img_src)
            continue

        # 填入验证码
        input_loc = modal.locator('input[placeholder*="验证码"], input').first
        if await input_loc.count() > 0:
            await input_loc.fill(code)
            await asyncio.sleep(0.3)

        # 点击确认提交
        submit_btn = modal.locator('button:has-text("确认")').first
        if await submit_btn.count() > 0:
            await submit_btn.click()

        # 等待提交响应
        await asyncio.sleep(1.5)

        # 检查是否依然弹窗且提示错误
        text_after = await page_text(page, 900)
        if any(err_msg in text_after for err_msg in ("验证码错误", "验证码不正确", "验证码失效")):
            print(f"  jianzhile: captcha incorrect on attempt {attempt + 1}, refreshing...", flush=True)
            await _refresh_and_wait_new_captcha(modal, img_src)
            continue
        else:
            # 弹窗关闭或成功
            break

    # 7. 轮询签到确认
    for _ in range(12):
        await asyncio.sleep(0.8)
        text_poll = await page_text(page, 900)

        # 检查成功标志
        if is_valid_checkin_confirm(text_poll):
            sig = confirm_signal(text_poll) or "签到成功"
            print(f"  jianzhile confirm: {sig}", flush=True)
            return ok_result(
                "OK", adapter=kind, detail=sig, action=action,
                confirmation=dom_confirmation(sig),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )

        done_btn2 = page.locator('button:has-text("已签到"), button[data-disabled]:has-text("签到")').first
        if await done_btn2.count() > 0 and await done_btn2.is_visible(timeout=500):
            print("  jianzhile confirm: button turned to 已签到", flush=True)
            return ok_result(
                "OK", adapter=kind, detail="已签到", action=action,
                confirmation=dom_confirmation("已签到"),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )

    # 兜底再次判断
    already_final = await already_done(
        page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
    )
    if already_final:
        return confirmed_done_result(already_final, adapter=kind, action=action)

    text_final = await page_text(page, 900)
    if "签到成功" in text_final or "已获得" in text_final:
        return ok_result(
            "OK", adapter=kind, detail="签到成功", action=action,
            confirmation=dom_confirmation("签到成功"),
            pre_state="PENDING", post_state="DONE",
            transition="PENDING_TO_DONE", attribution="runner",
        )

    return fail_result("no_confirm", detail=text_final[:100], adapter=kind, action=action)


def is_glados_site(site_url: str) -> bool:
    """glados.rocks 专属站判定."""
    u = (site_url or "").lower()
    return "glados.rocks" in u or "glados.network" in u or "glados.space" in u


def is_glados_name(name: str) -> bool:
    """glados 站点名称判定."""
    return "glados" in (name or "").lower()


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


# ===================== pmcat (PM-Plan plan.pmcat.top 滑块验证签到) =====================
# 2026-11-01 接入(前端 bundle + 真实会话实证)。站点是自研 SPA(hash 路由),不是
# New API/L 站框架:
#   1. GET /api/me → checkin.checked_in_today / checkin.can_checkin / streak;
#   2. 点「今日签到」→ GET /api/captcha/challenge 出滑块题
#      {id,w,h,slider_w,slider_h,target_y,image(背景),slider(拼图块)};缺口在背景上
#      渲染成一块平坦暗区,拼图块是整块 50x80 不透明切片,**不含** target_x;
#   3. POST /api/captcha/verify {id,x,track} → 一次性 token(服务端校验 x 与缺口对齐,
#      并拒绝 bot 轨迹:过快/直线会被 reason=bot_behavior 打回);
#   4. POST /api/checkin {captcha_token} → 落账。
# 写操作需要 CSRF 头 `X-PMPlan-CSRF: 1`(前端 api() 对非 GET 一律加,服务端只校验存在性)。
# 登录态 = LINUX DO Connect OAuth 的 pmplan_session Cookie(30 天,httpOnly,同 9222 profile),
# 过期后走站点自己的 /v1/oauth/login 重授权(见 _pmcat_ensure_sso):共享 profile 里
# connect.linux.do 的会话通常仍在,自动点「允许」即可自愈;linux.do 也掉登录才返回 auth_required。
# 缺口求法:在背景上滑一个 slider_w 宽窗口,取带内行/列隔点亮度均值最小的位置(缺口是暗块)。
# 选择器常量定义在文件顶部(PMCAT_* 与 NEWAPI_* 同处),因为内置兜底表在 import 期求值。


def is_pmcat_site(site_url: str) -> bool:
    """plan.pmcat.top 专属站判定.

    只认 plan 子域:dygyz.pmcat.top / pap.pmcat.top 是同家族但完全不同的站
    (dygyz 的 is_dygyz_site 用宽匹配 "pmcat.top"),宽匹配会把它们误路由进
    pmcat_checkin。裸域 pmcat.top 同样不认 —— 站点只在 plan 子域提供签到。
    """
    u = (site_url or "").lower()
    host = u.split("://", 1)[-1].split("/", 1)[0].split("#", 1)[0]
    return host == "plan.pmcat.top"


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


# ===================== yunzhi (云智手机 云机空间权益 纯 RPC 签到) =====================
# 2026-10-01 接入(抓包逆向实证)。业务流程:
#   1. 入口 https://yunzhi.play.cn/ai/?channel_code=00000042 登录后每日弹「今日登录福利」,
#      POST /api/content/home-popups/{popupId}/claim 领取 2 天云机空间权益卡;
#   2. POST /api/benefit/user/benefit {benefitConfigId:"158"} 返回 userItems(待开通卡)
#      与 cloudDevices(云机列表,status=2 运行中);
#   3. POST /api/benefit/claim {userItemId, resourceId:运行中云机} → claimId;
#   4. 轮询 POST /api/benefit/claim/status {claimId} 至 status=1(成功)/2(失败)。
# 鉴权与签名(与前端 bundle 逐字节核对通过):
#   - Authorization: JWT,持久化于 yunzhi.play.cn localStorage["cloud_phone_token"]
#     并镜像 Cookie CG_CLINET_USER_TOKEN_YUN(domain=.play.cn);
#   - 头签名 sign = HMAC-SHA256("METHOD\n/yunzhi+path\nparams\nbody\nheaders\n",
#     "8822FF81B6623e6f338d6F2A7F49DA83"),headers 规范化排除 Qu 表且键小写排序;
#   - 体签名 sign = MD5(除 sign 外参数按 key 升序 "k=v" & 拼接 + 盐
#     "7f9e2d08c1b5a3709e4f6d2a8c0e1b3f")。
# 网络:直连 urllib 会被边缘 WAF 503(content/* 路由),必须经 9222 页面内 fetch。
# ALREADY 判据(2026-10-01 实测已领态):init popups=[] 且 benefit userItems=[]。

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


def is_yunzhi_site(site_url: str) -> bool:
    """云智手机(yunzhi.play.cn / yunzhi.new-gm.cn / act.new-gm.cn)站判定."""
    u = (site_url or "").lower()
    return "yunzhi.play.cn" in u or "yunzhi.new-gm.cn" in u or "act.new-gm.cn" in u


def is_yunzhi_name(name: str) -> bool:
    """yunzhi 站点名称判定."""
    n = (name or "").lower()
    return "yunzhi" in n or "云智" in n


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
    if body_params:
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
    if code not in (0, 200):
        msg = str(data.get("message") or f"code={code}")
        return data, f"{what}: {msg}"
    return data.get("data") or {}, ""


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
                detail=f"{adapter.name} 未登录: 9222 profile 无 cloud_phone_token 且无本地凭据文件 (请在浏览器登录或配置 credentials)",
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


# ===================== ilovecat (靴貓公益站 每日摸猫 + 猫咪占卜 专属流程) =====================
def is_ilovecat_site(site_url: str) -> bool:
    """靴貓公益站 (api.ilovecat520.me) 专属站判定."""
    u = (site_url or "").lower()
    return "ilovecat520.me" in u or "ilovecat" in u


def is_ilovecat_name(name: str) -> bool:
    """ilovecat 站点名称判定."""
    n = (name or "").lower()
    return "靴貓" in n or "ilovecat" in n or "摸猫" in n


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


def is_fengwind_site(site_url: str) -> bool:
    """api-welfalre.fengwind.com 专属站判定."""
    u = (site_url or "").lower()
    return "fengwind" in u or "api-welfalre" in u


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


def is_lucky_flip_site(site_url: str) -> bool:
    """lucky0625 福利小站:签到成功后再翻一张四叶草卡片."""
    u = (site_url or "").lower()
    return "lucky0625" in u or "fuli.lucky0625" in u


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


# Probe for a populated, *visible* Cloudflare Turnstile token.
_TURNSTILE_TOKEN_PROBE = """() => {
  const ins = [...document.querySelectorAll('[name="cf-turnstile-response"]')];
  if (!ins.length) return 'none';
  for (const el of ins) {
    const box = el.closest('.turnstile-box, .cf-turnstile') || el.parentElement;
    const r = box ? box.getBoundingClientRect() : {width: 0, height: 0};
    const laid_out = !box || box.offsetParent !== null || r.width > 0 || r.height > 0;
    if (el.value && laid_out) return 'ready';
  }
  return 'pending';
}"""


async def wait_turnstile_token(page, max_s: float = TURNSTILE_TOKEN_WAIT_S) -> bool:
    """Wait for a Cloudflare Turnstile token to populate before clicking a CTA.

    Some check-in pages (verydio's BadAppleAPI) gate the check-in fetch on a
    turnstile token — the widget fills its hidden ``[name=cf-turnstile-response]``
    input a few seconds after the page loads, and clicking the CTA before that
    is rejected with 请先完成人机验证 (no_confirm). If the page has a turnstile
    input in a visible box, poll up to ``max_s`` for a non-empty token.
    Returns True when safe to click (token ready, or no turnstile on the page),
    False if a turnstile exists but no token appeared in time."""
    try:
        state = await page.evaluate(_TURNSTILE_TOKEN_PROBE)
    except Exception:
        return True  # can't introspect → don't block the click
    if state != "pending":
        return True  # 'none' (no widget) and 'ready' are both safe to click
    started = time.monotonic()
    while time.monotonic() - started < max_s:
        await asyncio.sleep(POLL_TURNSTILE_S)
        try:
            state = await page.evaluate(_TURNSTILE_TOKEN_PROBE)
        except Exception:
            state = "pending"
        if state == "ready":
            print(f"  turnstile token ready after {time.monotonic()-started:.1f}s", flush=True)
            return True
    print(f"  turnstile token still empty after {max_s:.0f}s — clicking anyway", flush=True)
    return False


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
    ...document.querySelectorAll('[data-slot="dialog-content"], [role="dialog"], dialog, .snowapi-dialog-content, div[class*="dialog-content"], div[class*="modal-content"], div[class*="modal-dialog"], div.ant-modal, div.ant-modal-content, div.el-dialog, div.semi-modal, div.n-modal'),
    // 2. 现代全屏固定遮罩层与居中公告容器 (Tailwind / Vue / React / Nuxt fixed overlays，如 fluxion welfare, 404api)
    ...document.querySelectorAll('div.fixed.inset-0, div.fixed.top-0.left-0, div[class*="fixed"][class*="inset-0"]'),
    // 3. 浮动置顶公告卡片与通告框 (如 404api 站点公告/通告浮窗)
    ...document.querySelectorAll('div.fixed[class*="z-"], div[class*="fixed"][class*="top-"], div[class*="fixed"][class*="inset-x-"]')
  ];
  const dialogs = [...new Set(candidates)];
  let closed = 0;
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
             (!/全部已读|我知道了|我已阅读|我已知悉|关闭|Close|Got it|确定|OK|我已确认|已确认/i.test(t) && /立即签到|开始转动|去签到/.test(t));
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
    if (/安全验证|人机验证|验证码|Turnstile|hCaptcha|reCAPTCHA/i.test(text) ||
        d.querySelector('[name="cf-turnstile-response"], iframe[src*="challenge"], iframe[src*="turnstile"], iframe[src*="hcaptcha"], iframe[src*="recaptcha"]')) {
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
        return ['我已确认','已确认','全部已读','我知道了','知道了','我已知悉','知悉','已读','标记已读','关闭','Close','Got it','确定','OK'].some(
          k => t.includes(k) || aria.toLowerCase().includes(k.toLowerCase())
        );
      });
    }
    if (!btn) {
      btn = d.querySelector('button.absolute.top-2.right-2, button.absolute.top-3.right-3, button.absolute.top-4.right-4, button[class*="close"], button.close');
    }

    const hasExplicitDismiss = /全部已读|我知道了|我已阅读|我已知悉|关闭|Close|我已确认|已确认/i.test(text) || (btn && /关闭|close|dismiss|确认|知道了/i.test((btn.getAttribute('aria-label')||'') + ' ' + (btn.getAttribute('title')||'') + ' ' + (btn.innerText||'')));

    // 仅在具备真实关闭控件且符合公告特征或显式弹窗槽位时执行关闭
    if (btn && (looksAnnouncement || hasExplicitDismiss || (d.getAttribute('data-slot') === 'dialog-content') || (btn.getAttribute('data-slot') === 'dialog-close'))) {
      if (!d.getAttribute('data-dismissed')) {
        if (btn.disabled) {
          btn.removeAttribute('disabled');
        }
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
        if "hiyo.top" in url_str:
            # 公告弹窗(AnnouncementPopup,div.fixed.inset-0.z-[120])有未读 popup
            # 公告时盖住「立即签到」,其「标记已读」按钮不在通用 dismiss 选择器内,
            # 点击被遮罩拦截 → FAIL:no_confirm(2026-11-08 实证)。点掉后顺带标记已读。
            total_closed += await _hiyo_dismiss_announcement(page)
    except Exception:
        pass

    try:
        raw = await page.evaluate(_DIALOG_DISMISS_JS)
        count = int(raw) if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.isdigit()) else 0
        total_closed += count
    except Exception as dismiss_err:
        print(f"  ! dialog dismiss skipped: {dismiss_err}", flush=True)
        return total_closed
    if total_closed:
        stage_desc = f" [{stage}]" if stage else ""
        print(f"  dismissed {total_closed} obstruction dialog(s){stage_desc}", flush=True)
        await asyncio.sleep(0.5)
    return total_closed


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
        if not success and re.search(r"今日已签到|已签到|今天已经签到|already.*check|already signed|已签", text, re.I):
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
    # Announcement dialogs (cngov 系统公告) open over the page and swallow the
    # CTA click, so the check-in POST never fires. Close them before clicking.
    await dismiss_obstructing_dialogs(page, stage="pre_click")
    # Fengwind: 签到前先勾选额度有效期(2天)
    await maybe_select_fengwind_validity(page, site_url)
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
    for _ in range(10):
        if not captcha_recovery_attempted and await captcha_blocking(page):
            captcha_recovery_attempted = True
            print("  captcha appeared after click → wait for human/auto clear", flush=True)
            cap = await wait_out_captcha(page, min(CAPTCHA_WAIT_S, 40.0))
            if cap == "INTERACTIVE":
                return fail_result(
                    "interactive",
                    detail="captcha blocks check-in after click",
                    adapter=kind, action=action,
                )
        text2 = await page_text(page, 900)
        if is_valid_checkin_confirm(text2):
            sig = confirm_signal(text2)
            if not sig:
                await asyncio.sleep(0.8)
                continue
            print(f"  confirm: {sig}", flush=True)
            # lucky0625:签到成功后必须再翻第一片四叶草才算完成。
            flip = await lucky_flip_if_needed(page, site_url)
            if flip is not None:
                return flip
            summary_line = confirm_signal_line(text2, sig)
            return ok_result(
                "OK", adapter=kind, detail=sig, action=action,
                confirmation=dom_confirmation(reward_context_summary(text2, summary_line)),
                pre_state="PENDING", post_state="DONE",
                transition="PENDING_TO_DONE", attribution="runner",
            )
        already_sig = await already_done(
            page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
        )
        if already_sig:
            print(f"  confirm(already): {already_sig}", flush=True)
            return await _postclick_enriched_done_result(
                page, already_sig, kind=kind, action=action
            )
        await asyncio.sleep(0.8)

    text3 = await page_text(page, 900)
    if captcha_recovery_attempted and await captcha_blocking(page):
        return fail_result(
            "interactive",
            detail="captcha still blocks check-in after recovery",
            adapter=kind, action=action,
        )
    post_block = classify_page_block(text3, await page_url(page))
    if post_block:
        reason, detail = post_block
        return fail_result(reason, detail=detail, adapter=kind, action=action)

    # Slow/overlaid flips: the CTA may have committed server-side while the
    # client re-render lagged or an overlay hid the done-card (ciallo 2026-08-16:
    # checkin recorded, 已签到+今天+$X card sits at body offset >900, confirm
    # absent in the 13s window). One bounded reload + rescan of the SAME strict
    # text/DOM done-state gate gives the site's rendered truth a second chance.
    # Never accepts bare click/navigation as success — done-state evidence only.
    # SPA status fetch race (deadlion 2026-10-06): after goto(commit) the shell
    # renders the default 立即签到 CTA while the async check-in status request
    # has yet to flip it to 今日已签到 — a single sample races ahead of the
    # server truth. Poll the done-state gate a few bounded rounds before
    # conceding; still evidence-only, never bare click/navigation.
    try:
        await page.goto(site_url, wait_until="commit", timeout=min(GOTO_TIMEOUT_MS, 15000))
        await wait_text_ready(page, 40, 12)
        for _ in range(4):
            text_r = await page_text(page, 2000)
            if is_valid_checkin_confirm(text_r):
                sig = confirm_signal(text_r)
                print(f"  confirm(after reload): {sig}", flush=True)
                summary_line = confirm_signal_line(text_r, sig)
                return ok_result(
                    "OK", adapter=kind, detail=sig, action=action,
                    confirmation=dom_confirmation(reward_context_summary(text_r, summary_line)),
                    pre_state="PENDING", post_state="DONE",
                    transition="PENDING_TO_DONE", attribution="runner",
                )
            already_r = await already_done(
                page, adapter.already_selectors, trusted_already=adapter.trusted_already_selectors
            )
            if already_r:
                print(f"  confirm(already after reload): {already_r}", flush=True)
                return await _postclick_enriched_done_result(
                    page, already_r, kind=kind, action=action
                )
            await asyncio.sleep(1.5)
    except Exception as reload_err:
        print(f"  ! reload confirm skipped: {reload_err}", flush=True)

    # The reload still shows a live sign CTA: the first click may have been
    # swallowed by a transient overlay / a button that was mid-transition
    # (wisart's el-button under force click), or the backend was briefly slow.
    # Try once more against the same strict done-state gate — never on a bare
    # click, and only while the page still advertises the CTA (an already-done
    # page would have returned above via already_done).
    if attempt < 1:
        btn2, used2 = await wait_for_any_visible(
            page, adapter.sign_selectors, 8.0,
            allow_generic_sign_cta=True,
            trusted_sign=adapter.trusted_sign_selectors,
        )
        if isinstance(used2, str) and used2.startswith("DONE:"):
            detail = used2[5:] or "done-cta"
            print(f"  confirm(retry scan): {detail}", flush=True)
            return confirmed_done_result(detail, adapter=kind, action=action)
        if btn2 is not None:
            print(f"  retry CTA click: {used2}", flush=True)
            action2 = ActionEvidence(
                kind="native_click" if adapter.use_native_click else "dom_click",
                target=str(used2 or "dom-cta-retry")[:160],
                attempted_at=datetime.now().isoformat(timespec="seconds"),
            )
            return await _click_cta_and_confirm(
                page, btn2, used2, adapter, action2, attempt=attempt + 1,
            )

    return fail_result(
        "no_confirm", detail=text3[:100], adapter=kind, action=action,
    )


def is_pipiwangcom_site(site_url: str) -> bool:
    """皮皮智绘 img.pipiwangcom.com 专属站判定。"""
    return "pipiwangcom.com" in (site_url or "").lower()


def is_leileihog_site(site_url: str) -> bool:
    """一梦五千年 fapi.leileihog.top 专属站判定。

    用户 2026-11-07 明确要求:本站登录只用用户名/密码,禁止 LinuxDO SSO。
    凡是命中本站的 SSO 路径都要让位给账密登录。
    """
    return "leileihog.top" in (site_url or "").lower()


async def _pipiwangcom_console_ready(page) -> bool:
    """签到按钮只在登录后的控制台可见;落地页里同名节点是隐藏的。"""
    try:
        btn, _ = await first_visible(page, ['button:has-text("签到")'], timeout_each=700)
    except Exception:
        return False
    return btn is not None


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


async def _pipiwangcom_login(page) -> str:
    """皮皮智绘 2026-10-25 改版后的登录入口。

    改版后未登录页是 SPA 落地页,登录入口是遮罩层里的 <button>(无 href),
    通用 LinuxDO CTA 扫描看不到它,会话过期时只能报 no_button。流程:
    落地页「进入控制台」→ 遮罩层「Linux.do 登录」→ connect.linux.do 授权。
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
            'button:has-text("进入控制台")',
            'button.btn-ghost:has-text("登录")',
        ):
            try:
                await page.click(sel, timeout=1200)
                break
            except Exception:
                continue
        else:
            return "NO_BUTTON"
        await asyncio.sleep(0.8)
    try:
        await page.click('button.btn-linux:has-text("Linux.do")', timeout=4000)
    except Exception:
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
        initial_text = await page_text(page, 900)
        initial_block = classify_page_block(initial_text, await page_url(page))
        initial_auth_gate = kind == "newapi_profile" and is_auth_gated_empty(initial_text)
        if initial_block and not initial_auth_gate:
            reason, detail = initial_block
            return fail_result(reason, detail=detail, adapter=kind)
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
        if sso_status in ("CLOUDFLARE", "TIMEOUT", "UPSTREAM_UNAVAILABLE") or (
            sso_status and str(sso_status).startswith("FAIL")
        ):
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

        text = await page_text(page, 600)
        page_block = classify_page_block(text, await page_url(page))
        auth_gate_pending = (
            kind == "newapi_profile"
            and sso_status != "OK"
            and is_auth_gated_empty(text)
        )
        if page_block and not auth_gate_pending:
            reason, detail = page_block
            return fail_result(reason, detail=detail, adapter=kind)
        if looks_logged_out(text) and not cta_preferred:
            sso_status = await maybe_sso_if_needed(
                page, force=True, browser=browser, allow_linuxdo=not sso_disabled
            )
            if sso_status == "OK":
                await asyncio.sleep(2.5)
                await page.goto(site_url, wait_until="commit", timeout=GOTO_TIMEOUT_MS)
                await wait_text_ready(page, 40, 12)
                await dismiss_obstructing_dialogs(page, stage="post_sso")
            elif sso_status in ("CLOUDFLARE", "TIMEOUT", "UPSTREAM_UNAVAILABLE") or (
                sso_status and str(sso_status).startswith("FAIL")
            ):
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
            if signin_status == "OK":
                status_text = await page_text(page, 120)
                print(f"  sign-in via API: {adapter.signin_api}", flush=True)
                return signin_api_result(adapter, status_text)
            if signin_status == "ALREADY":
                # success:false but the body explicitly confirmed today's check-in
                # was already claimed (hcnsec "今日已签到") — a real done-state.
                already_sig = "signin api already signed today"
                print(f"  sign-in via API already done: {adapter.signin_api}", flush=True)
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
            page, already_selectors, trusted_already=adapter.trusted_already_selectors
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
                    page, already_selectors, trusted_already=adapter.trusted_already_selectors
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
                    page, already_selectors, trusted_already=adapter.trusted_already_selectors
                )
                if already_sig:
                    print(f"  already after captcha wait: {already_sig}", flush=True)
                    return confirmed_done_result(already_sig, adapter=kind)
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
                        btn, used = await wait_for_any_visible(
                            page, sign_selectors, SIGN_WAIT_S,
                            allow_generic_sign_cta=True,
                            trusted_sign=adapter.trusted_sign_selectors,
                        )
                        if isinstance(used, str) and used.startswith("DONE:"):
                            detail = used[5:] or "done-cta"
                            print(f"  done via sign scan after auth-gate SSO: {detail}", flush=True)
                            return confirmed_done_result(detail, adapter=kind)
                        if btn is not None:
                            # Reuse the exact main-path click+captcha+confirm
                            # semantics — never a thinner inline copy.
                            action = ActionEvidence(
                                kind="native_click" if adapter.use_native_click else "dom_click",
                                target=str(used or "dom-cta")[:160],
                                attempted_at=datetime.now().isoformat(timespec="seconds"),
                            )
                            return await _click_cta_and_confirm(page, btn, used, adapter, action)
                        # SSO OK but no CTA after re-goto: if still showing a
                        # login surface it's genuinely auth; else the site has
                        # no check-in feature (fall through to no_button).
                        preview = await page_text(page, 240)
                        if looks_logged_out(preview):
                            return fail_result("auth_required",
                                               detail=sso_fail_msg(sso_retry or "unknown"),
                                               adapter=kind)
                        post_auth_text = await page_text(page, 1200)
                        post_auth_block = classify_page_block(
                            post_auth_text, await page_url(page)
                        )
                        if post_auth_block:
                            reason, detail = post_auth_block
                            return fail_result(reason, detail=detail, adapter=kind)
                        missing_feature = classify_missing_checkin_feature(
                            post_auth_text, await page_url(page), kind,
                            adapter.feature_unavailable_reason,
                        )
                        if missing_feature:
                            reason, detail = missing_feature
                            return fail_result(reason, detail=detail, adapter=kind)
                        return fail_result("no_button", detail=preview[:80], adapter=kind)
                    # sso_retry != "OK": dispatch every real status from
                    # maybe_sso_if_needed/try_linuxdo_sso
                    # ({OK, NO_BUTTON, CLOUDFLARE, TIMEOUT, FAIL:*, None}).
                    if sso_retry == "CLOUDFLARE":
                        return fail_result("cloudflare", adapter=kind)
                    if sso_retry == "TIMEOUT":
                        return fail_result("timeout",
                                           detail="sso authorize callback did not land",
                                           adapter=kind)
                    if sso_retry == "UPSTREAM_UNAVAILABLE":
                        return result_from_sso_failure(sso_retry, kind)
                    if sso_retry and str(sso_retry).startswith("FAIL"):
                        return fail_result("auth_required",
                                           detail=sso_fail_msg(sso_retry),
                                           adapter=kind)
                    # NO_BUTTON / None: no LinuxDO CTA surfaced.  Escalate to
                    # auth_required only when the page genuinely shows a login
                    # surface; otherwise it's a dead/no-SSO page → keep the
                    # accurate no_button instead of misreporting auth_required.
                    if looks_logged_out(await page_text(page, 240)):
                        return fail_result("auth_required",
                                           detail=sso_fail_msg(sso_retry or "no sso cta"),
                                           adapter=kind)
                    recovered_text = await page_text(page, 1200)
                    recovered_block = classify_page_block(
                        recovered_text, await page_url(page)
                    )
                    if recovered_block:
                        reason, detail = recovered_block
                        return fail_result(reason, detail=detail, adapter=kind)
                # Only classify after the auth-gate recovery above; otherwise
                # a guest SPA shell could be mistaken for a disabled feature.
                final_text = await page_text(page, 2000)
                final_block = classify_page_block(
                    final_text, await page_url(page)
                )
                if final_block:
                    reason, detail = final_block
                    return fail_result(reason, detail=detail, adapter=kind)
                missing_feature = classify_missing_checkin_feature(
                    final_text, await page_url(page), kind,
                    adapter.feature_unavailable_reason,
                )
                if missing_feature:
                    reason, detail = missing_feature
                    return fail_result(reason, detail=detail, adapter=kind)
                return fail_result("no_button", detail=preview[:80], adapter=kind)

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


# ---------------------------------------------------------------------------
# Account Balance & Quota Extraction (RFC-043)
# ---------------------------------------------------------------------------

def _extract_reward_from_text(text: str) -> str:
    """Extract check-in reward/gain text (e.g. '+BTC 0.84', '+$0.50', '罐头+49.71', '+1 积分')."""
    if not text:
        return ""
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
            const successDay = document.querySelector('.checkin-day:has(.tag.success), .checkin-day .tag.success');
            const dayContainer = successDay ? (successDay.closest('.checkin-day') || successDay.parentElement) : null;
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


async def checkin_on_page(
    page,
    adapter: SiteAdapter,
    browser=None,
) -> CheckinResult:
    """Resolve an ordered provider while preserving legacy behavior in Phase A."""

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


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

def _resolve_default_tasks_dir() -> Path:
    env_dir = (os.environ.get("DAILY_CHECKIN_TASKS_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    try:
        from checkin_core.store import obsidian_vault_root
        return Path(obsidian_vault_root()) / "Note" / "Task" / "daily"
    except Exception:
        return Path.home() / "Documents" / "daily-checkin" / "tasks"


DEFAULT_TASKS_DIR = str(_resolve_default_tasks_dir())


def default_task_file_path(day: str | None = None) -> str:
    day = day or datetime.now().strftime("%Y-%m-%d")
    env_dir = (os.environ.get("DAILY_CHECKIN_TASKS_DIR") or "").strip()
    if env_dir:
        return str(Path(env_dir) / f"{day} 每日任务.md")
    try:
        from checkin_core.store import obsidian_daily_task_path
        return str(obsidian_daily_task_path(day))
    except Exception:
        return str(Path(DEFAULT_TASKS_DIR) / f"{day} 每日任务.md")


def _reset_daily_task_content(
    content: str, day: str, excluded_sites: set[str] | None = None
) -> str:
    """
    Build a fresh daily note from a previous day's file:
    - drop lines belonging to tombstoned/excluded sites
    - open all remaining #task #日常 checkboxes
    - strip #auto-fail / trailing ✅ dates
    - refresh 雅思学习 date line
    """
    out_lines: list[str] = []
    excluded = set(excluded_sites or ())
    for line in content.splitlines(keepends=True):
        raw = line.rstrip("\n\r")
        nl = "\n" if line.endswith("\n") else ""
        if re.match(r"^\s*-\s*\[[ xX]\]\s*", raw) and "#task" in raw and "#日常" in raw:
            if excluded:
                m_link = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", raw) or re.search(r"#日常[^\n]*\[([^\]]+)\]", raw) or re.search(r"#task[^\n]*\[([^\]]+)\]", raw)
                if m_link and m_link.group(1).strip() in excluded:
                    continue
            # force open checkbox
            raw = re.sub(r"^(\s*-\s*)\[[ xX]\]", r"\1[ ]", raw, count=1)
            # drop auto-fail tags
            raw = re.sub(r"\s+#auto-fail:\S+", "", raw)
            # drop completion emoji+date suffixes
            raw = re.sub(r"\s+✅\s*\d{4}-\d{2}-\d{2}\b", "", raw)
            # 雅思学习 date stamp
            if "雅思" in raw:
                if re.search(r"雅思学习\s+\d{4}-\d{2}-\d{2}", raw):
                    raw = re.sub(
                        r"(雅思学习)\s+\d{4}-\d{2}-\d{2}",
                        rf"\1 {day}",
                        raw,
                    )
                else:
                    raw = re.sub(r"(雅思学习)\s*$", rf"\1 {day}", raw)
            out_lines.append(raw.rstrip() + nl)
        else:
            out_lines.append(line if line.endswith("\n") or not nl else line + nl)
    text = "".join(out_lines)
    if not text.endswith("\n"):
        text += "\n"
    return text


def find_seed_daily_task(tasks_dir: str | Path, before_day: str) -> Path | None:
    """Most recent `{YYYY-MM-DD} 每日任务.md` strictly before before_day."""
    d = Path(tasks_dir)
    if not d.is_dir():
        return None
    best: Path | None = None
    best_day = ""
    for pth in d.glob("* 每日任务.md"):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+每日任务\.md$", pth.name)
        if not m:
            continue
        day = m.group(1)
        if day < before_day and day > best_day:
            best_day = day
            best = pth
    return best


def ensure_daily_task_file(
    path: str, day: str | None = None, excluded_sites: set[str] | None = None
) -> tuple[str, bool]:
    """
    Return (content, created).
    If path missing: seed from latest previous daily note (reset checkboxes, filter deleted sites).
    Never invent an empty catalog — no seed → raise FileNotFoundError.
    """
    target = Path(path)
    day = day or datetime.now().strftime("%Y-%m-%d")
    if target.is_file():
        return target.read_text(encoding="utf-8"), False

    if excluded_sites is None:
        try:
            from checkin_core.store import store_from_env
            excluded_sites = store_from_env().get_deleted_site_names()
        except Exception:
            excluded_sites = set()

    seed = find_seed_daily_task(target.parent, day)
    if seed is None:
        # also try Archive sibling
        archive = target.parent.parent / "Archive"
        seed = find_seed_daily_task(archive, day) if archive.is_dir() else None
    if seed is None:
        raise FileNotFoundError(
            f"no seed daily task to create {target.name} under {target.parent}"
        )

    raw = seed.read_text(encoding="utf-8")
    content = _reset_daily_task_content(raw, day, excluded_sites=excluded_sites)
    target.parent.mkdir(parents=True, exist_ok=True)
    persist_task_file(str(target), content)
    print(f"Created daily task from seed {seed.name} → {target.name}", flush=True)
    return content, True


def parse_open_tasks(tasks_content: str) -> list[tuple[str, str]]:
    out = []
    for line in tasks_content.splitlines():
        if not re.match(r"^\s*-\s*\[\s\]\s*", line):
            continue
        if "#task" not in line or "#日常" not in line:
            continue
        m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip()))
            continue
        m2 = re.search(r"\[([^\]]+)\]", line)
        if m2:
            out.append((m2.group(1).strip(), ""))
    return out


def parse_all_daily_tasks(tasks_content: str) -> list[tuple[str, str, bool]]:
    """Parse all Obsidian daily check-in rows for bidirectional import."""
    out: list[tuple[str, str, bool]] = []
    for line in tasks_content.splitlines():
        mbox = re.match(r"^\s*-\s*\[([ xX])\]\s*", line)
        if not mbox or "#task" not in line or "#日常" not in line:
            continue
        link = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if not link:
            continue
        name, url = link.group(1).strip(), link.group(2).strip()
        if name and not name.startswith("雅思"):
            out.append((name, url, mbox.group(1).lower() == "x"))
    return out


# --- Account+password credential reading (纯账密站登录用) ---------------------
# Credential doc format (one block per site):
#     百倍（sub.100xlabs.space）
#     your_qq_email@example.com
#     your_id_number
# Lines starting with #/> are comments; （…） lines are inline notes that void the
# current group; ___ / --- are placeholders. Site-name lines look like "百倍（…）" —
# the part before the parenthesis is the runner site name. Secrets live only here
# (vault, iCloud, not in git) and in runtime memory — never in reason/detail/evidence/log.
_ACCOUNTS_CACHE: dict[str, tuple[str, str]] | None = None


def _materialize_icloud(path: Path) -> None:
    """Force-download an iCloud placeholder if the real file is absent but a
    `.icloud` stub exists. brctl only exists on macOS; on other hosts iCloud
    placeholders never occur, so this is a strict no-op. brctl blocks until the
    download completes; any error is swallowed so the caller's read_text can
    still trigger macOS auto-fetch."""
    if sys.platform != "darwin":
        return
    stub = path.parent / (path.name + ".icloud")
    if path.is_file() or not stub.is_file():
        return
    try:
        import subprocess
        # brctl blocks until the download finishes; the 120s timeout is a bounded
        # anti-hang backstop so a stalled iCloud cannot hold the batch. This runs
        # only once per uncached credential file at startup, and on timeout the
        # exception is swallowed — read_text below still triggers macOS auto-fetch.
        subprocess.run(["brctl", "download", str(path)], check=True, timeout=120)
    except Exception:
        pass


def read_accounts_file() -> str:
    """Read the credential doc as UTF-8 text. Materializes an iCloud placeholder first,
    and falls back/merges staging accounts.md if present so CLI/cron runs share creds."""
    content = ""
    if ACCOUNTS_FILE.is_file():
        try:
            _materialize_icloud(ACCOUNTS_FILE)
            content = ACCOUNTS_FILE.read_text(encoding="utf-8")
        except Exception:
            pass
    # Staging fallback / merge
    staging_file = Path.home() / "daily-checkin-staging" / "data" / "accounts.md"
    if staging_file.is_file() and staging_file.resolve() != ACCOUNTS_FILE.resolve():
        try:
            staging_content = staging_file.read_text(encoding="utf-8")
            content = f"{content}\n\n{staging_content}" if content else staging_content
        except Exception:
            pass
    if not content and ACCOUNTS_FILE.is_file():
        return ACCOUNTS_FILE.read_text(encoding="utf-8")
    return content


def parse_accounts_doc(content: str) -> dict[str, tuple[str, str]]:
    """Parse the credential markdown into {site_name: (account, password)}.

    Rules:
    - skip blank lines, headings (#), blockquote notes (>), placeholders (___ / ---);
    - a line starting with （ or ( is an inline note that voids the current group;
    - a site-name line is "name（url）" or "name(url)" → name is the part before the paren;
    - the first two non-skipped lines after a site-name are account, then password;
    - a group with fewer than two real values is dropped.
    """
    accounts: dict[str, tuple[str, str]] = {}
    current: str | None = None
    vals: list[str] = []

    def _skip(s: str) -> bool:
        if not s:
            return True
        if s.startswith((">", "#", "!")) or s.startswith("<!--"):
            return True
        if re.fullmatch(r"[-_]{2,}", s):  # --- / ___ placeholders
            return True
        return False

    for raw in content.splitlines():
        s = raw.strip()
        if _skip(s):
            continue
        if s.startswith("（") or s.startswith("("):
            # inline note (e.g. "（2026-08-21 已删除）") → void the in-progress group
            current, vals = None, []
            continue
        m = re.match(r"([^（(]+?)\s*[（(]", s)
        if m:  # site-name line
            if current is not None and len(vals) >= 2:
                accounts[current] = (vals[0], vals[1])
            current, vals = m.group(1).strip(), []
            continue
        if current is not None:  # account / password value line
            vals.append(s)

    if current is not None and len(vals) >= 2:
        accounts[current] = (vals[0], vals[1])
    return accounts


def get_account_credential(site_name: str) -> tuple[str, str] | None:
    """Return (account, password) for site_name, or None if not registered.
    Reads + parses the doc once per process (module-level cache)."""
    global _ACCOUNTS_CACHE
    if _ACCOUNTS_CACHE is None:
        try:
            _ACCOUNTS_CACHE = parse_accounts_doc(read_accounts_file())
        except (FileNotFoundError, OSError) as exc:
            # credential doc unavailable → password-login disabled, never crash the batch
            print(f"  accounts file unavailable; password-login disabled: {exc}", flush=True)
            _ACCOUNTS_CACHE = {}
    res = _ACCOUNTS_CACHE.get(site_name)
    if not res:
        if site_name == "0api":
            res = _ACCOUNTS_CACHE.get("sub2api")
        elif site_name == "sub2api":
            res = _ACCOUNTS_CACHE.get("0api")
    return res


def mark_task_done(tasks_content: str, name: str) -> tuple[str, bool]:
    """
    Flip open checkbox to [x] for this site name.
    Returns (new_content, changed).
    """
    if re.search(
        rf"(?m)^\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\]",
        tasks_content,
    ):
        return tasks_content, False

    patterns = [
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\]\([^)]*\).*)",
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\].*)",
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常[^\n]*\[{re.escape(name)}\].*)",
    ]
    for pat in patterns:
        new, n = re.subn(pat, r"\1[x]\2", tasks_content, count=1)
        if n:
            new = clear_auto_fail(new, name)
            # also strip auto-fail if still present on the marked line
            new = re.sub(
                rf"(?m)^(\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\].*?)(\s+#auto-fail:\S+)",
                r"\1",
                new,
            )
            return new, True
    return tasks_content, False


def mark_task_failed(tasks_content: str, name: str, reason: str) -> tuple[str, bool]:
    """
    Annotate open task line with auto-fail note (keep checkbox open for manual fix).
    Format: ... #auto-fail:reason
    """
    reason = re.sub(r"\s+", "_", (reason or "fail").strip())[:60]
    reason = re.sub(r"[^\w\-.:]", "", reason) or "fail"
    lines = tasks_content.splitlines(keepends=True)
    changed = False
    out = []
    pat = re.compile(
        rf"^(\s*-\s*\[\s\]\s*#task\s*#日常\s*\[{re.escape(name)}\](?:\([^)]*\))?.*?)(?:\s+#auto-fail:[^\n]*)?(\s*)$"
    )
    for line in lines:
        m = pat.match(line.rstrip("\n\r"))
        if m and not changed:
            nl = "\n" if line.endswith("\n") else ""
            out.append(f"{m.group(1).rstrip()} #auto-fail:{reason}{nl}")
            changed = True
        else:
            out.append(line)
    return "".join(out), changed


def persist_task_file(path: str, content: str) -> None:
    """Atomic write (tmp + replace) for iCloud/Obsidian safety."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def load_task_file(path: str) -> str:
    """Read latest task file from disk (prefer live Obsidian edits over stale memory)."""
    return Path(path).read_text(encoding="utf-8")


def validate_task_projection_sink(
    path: str, content: str, target_names: list[str]
) -> str | None:
    """Validate the durable task sink before any browser side effect.

    The check deliberately uses the same task parser/line contract as the
    projection functions.  A writable file without matching rows is not a
    usable sink for the selected run.
    """
    target = Path(path)
    probe = target.with_name(target.name + ".projection-preflight.tmp")
    try:
        if not target.is_file():
            return f"task_file_missing:{path}"
        if not target.parent.is_dir():
            return f"task_file_parent_missing:{target.parent}"
        # Validate the exact file that will be re-read later, not only the
        # in-memory copy loaded during startup.
        live = target.read_text(encoding="utf-8")
        if live != content:
            content = live
        # Atomic replacement needs a writable parent.  Use an exclusive,
        # immediately removed probe so no task content is modified.  Only
        # unlink the probe we actually created — a pre-existing probe is a
        # real collision and must surface as an error, not be cleaned here.
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.close(fd)
        finally:
            try:
                probe.unlink()
            except OSError:
                pass
    except FileExistsError:
        return f"task_projection_preflight_collision:{probe}"
    except (OSError, UnicodeError) as exc:
        return f"task_projection_unavailable:{type(exc).__name__}"

    if target_names:
        # 投影行可能已被勾选(该站已完成/手动确认),这仍是一行可用投影:
        # 重跑时 apply_task_success 只需清除 #auto-fail,不必再翻 checkbox。
        # 只认「未勾选」行会让 --only 重跑已完成站(含 Web 面板单站重跑)恒被判
        # task_projection_missing 而拒绝运行(2026-10-29 nailao 实测)。
        rows = {name for name, _url, _done in parse_all_daily_tasks(content)}
        missing = [name for name in target_names if name not in rows]
        if missing:
            return f"task_projection_missing:{missing[0]}"
    return None


def apply_task_success(path: str, name: str) -> tuple[str, bool]:
    """Re-read file, mark done, strip #auto-fail, persist if dirty.

    Returns (content, changed). ``changed`` is True when checkbox flipped
    OR leftover #auto-fail was cleared (already-[x] path must still write).
    """
    content = load_task_file(path)
    content, flipped = mark_task_done(content, name)
    cleaned = clear_auto_fail(content, name)
    dirty = flipped or (cleaned != content)
    if dirty:
        persist_task_file(path, cleaned)
    return cleaned, dirty


def apply_task_failure(path: str, name: str, reason: str) -> tuple[str, bool]:
    """Re-read file, annotate #auto-fail, persist. Returns (content, changed)."""
    content = load_task_file(path)
    content, changed = mark_task_failed(content, name, reason)
    if changed:
        persist_task_file(path, content)
    return content, changed


def exit_code_from_results(results: list[CheckinResult], *, hard_error: int | None = None) -> int:
    """
    Process exit codes for cron:
      0 = all OK/ALREADY (or nothing to do — caller decides)
      1 = at least one FAIL among results
      2 = hard infra error (no seed / CDP connect / etc.)
    """
    if hard_error is not None:
        return int(hard_error)
    if any(r.status == "FAIL" for r in results):
        return 1
    return 0


def finalize_batch_status(
    results: list[CheckinResult], hard_error: tuple[int, str] | None = None,
) -> tuple[int, str]:
    """A hard infrastructure failure always outranks prior successful items."""
    if hard_error is not None:
        return int(hard_error[0]), str(hard_error[1])
    return exit_code_from_results(results), "done"


def parse_auto_fail_tasks(tasks_content: str) -> list[tuple[str, str]]:
    """Open tasks that already carry #auto-fail:… (for --retry-auto-fail)."""
    out = []
    for line in tasks_content.splitlines():
        if not re.match(r"^\s*-\s*\[\s\]\s*", line):
            continue
        if "#task" not in line or "#日常" not in line:
            continue
        if "#auto-fail:" not in line:
            continue
        m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip()))
            continue
        m2 = re.search(r"\[([^\]]+)\]", line)
        if m2:
            out.append((m2.group(1).strip(), ""))
    return out


def is_manual_row(r: dict[str, Any]) -> bool:
    """判定任务行是否属于人工签到 (checkin_mode='manual' 权威优先，未设定模式时兜底兼容 tags 包含 manual)."""
    mode = (r.get("checkin_mode") or "").strip().lower()
    if mode == "manual":
        return True
    if mode == "auto":
        return False
    tags = r.get("tags") or ""
    tags_set = {t.strip().lower() for t in tags.split(",") if t.strip()}
    return "manual" in tags_set


def select_retry_auto_fail_rows(
    system_rows: list[dict[str, Any]], tasks_content: str,
) -> list[dict[str, Any]]:
    """Select enabled failed-retry candidates from the current unchecked note."""
    tagged = {name for name, _ in parse_auto_fail_tasks(tasks_content)}
    return [
        row for row in system_rows
        if row.get("enabled", 1) and row.get("name") in tagged
    ]


def select_db_failed_rows(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """SQLite-authoritative fallback for --retry-auto-fail when the Obsidian
    projection is unavailable: today's rows that actually failed (with a
    non-empty last_reason), so a prior silent no-op can't strand them."""
    return [
        r for r in tasks
        if r.get("status") == "failed" and (r.get("last_reason") or "").strip()
    ]


def resolved_target_site_names(
    run_scope: str, pending: list[SiteAdapter],
) -> list[str]:
    """Return the actual resolved site set for targeted-run audit state."""
    return [adapter.name for adapter in pending] if run_scope == "targeted" else []


def filter_unhealthy_rows(rows: list[dict[str, Any]], *, force: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Suppress durable deterministic failures for unfiltered runs."""
    if force:
        return rows, []
    runnable: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for row in rows:
        if row.get("site_health_status") == "suppressed":
            suppressed.append(row)
        else:
            runnable.append(row)
    return runnable, suppressed


def record_site_health_best_effort(store, name: str, result: CheckinResult) -> bool:
    """Persist auxiliary health metadata without changing business semantics."""
    try:
        store.record_site_health(name, result.status, result.reason)
        return True
    except Exception as exc:
        print(
            f"  ! site health update failed [{name}]: {type(exc).__name__}",
            flush=True,
        )
        return False


def clear_auto_fail(tasks_content: str, name: str) -> str:
    """Remove #auto-fail:… tag after success."""
    return re.sub(
        rf"(?m)^(\s*-\s*\[[ xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\](?:\([^)]*\))?.*?)(\s+#auto-fail:\S+)",
        r"\1",
        tasks_content,
    )


def _site_host(url: str) -> str:
    """Lower-cased hostname of a URL, or '' when it has none (defensive parse)."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        return (urlparse(raw).hostname or "").lower()
    except ValueError:
        return ""


def resolve_derivative_base_name(name: str) -> str | None:
    """Extract candidate base site name for multi-account / multi-node derivatives.

    Matches patterns like:
      - site-2, site-3, site-10 (numeric account suffixes)
      - site-win, site_win, site-mac, site-windows, site-darwin (node-pinned suffixes)
      - site-linuxdo, site-email, site-oauth, site-pwd (auth channel suffixes)
    """
    m = re.search(
        r"^(.*?)(?:[-_#](?:[0-9]+|win|mac|windows|darwin|linux|linuxdo|email|oauth|pwd|acc\d*|user\d*))$",
        str(name or "").strip(),
        re.IGNORECASE,
    )
    if m:
        base = m.group(1).strip()
        if base and base != name:
            return base
    return None


def resolve_site(name: str, url_from_note: str) -> SiteAdapter | None:
    """Prefer note URL for navigation; catalog supplies kind + selectors."""
    for a in SITE_ADAPTERS:
        if a.name == name:
            url = a.url if a.prefer_catalog_url else (url_from_note or "").strip() or a.url
            if url != a.url and not a.prefer_catalog_url:
                # 任务行/note URL 与 yaml catalog 不一致:实际导航用 note URL。
                # zerocat 2026-10-27 改版实证:只改 yaml 不改任务行,晨批仍按旧
                # URL 静默跑偏——显式告警让这类漂移在晨批日志里可见。
                print(
                    f"  ! site URL mismatch {name}: note/task={url} vs yaml={a.url}"
                    f" (using {url}; sync task row + DB upsert_site, or the yaml entry)",
                    flush=True,
                )
            if url != a.url or url_from_note:
                # replace() 而不是逐字段拷贝: 后者每次给 SiteAdapter 加字段都会
                # 悄悄丢一个(xmiaom 的 site_timeout_s 就曾因此退回批次默认值)。
                return replace(a, url=url)
            return a

    # 多账号/多节点衍生条目自动继承基础站点适配配置:
    # 例如 hiyo-2 / hiyo-win 自动继承 hiyo; apikey.casa-2 / apikey.casa-win 自动继承 apikey.casa
    base_name = resolve_derivative_base_name(name)
    if base_name:
        base_adapter = next((a for a in SITE_ADAPTERS if a.name == base_name), None)
        if not base_adapter:
            base_adapter = next((a for a in _BUILTIN_SITE_ADAPTERS if a.name == base_name), None)
        if base_adapter:
            # 名字只是线索，域名才是证据: 一个叫 foo-2 的独立站点若指向别的
            # 主机，套用 foo 的选择器会把签到打到错误的页面上。任务行/note 有
            # URL 且主机不同时，放弃继承，交回下面的 URL 启发式判定。
            note_host = _site_host(url_from_note)
            base_host = _site_host(base_adapter.url)
            if note_host and base_host and note_host != base_host:
                print(
                    f"  ! {name} looks like a derivative of {base_name} but its URL points at "
                    f"{note_host}, not {base_host}; not inheriting {base_name}'s selectors",
                    flush=True,
                )
                base_adapter = None
        if base_adapter:
            url = base_adapter.url if base_adapter.prefer_catalog_url else ((url_from_note or "").strip() or base_adapter.url)
            if url != base_adapter.url and not base_adapter.prefer_catalog_url:
                print(
                    f"  ! site URL mismatch {name} (inherited from {base_name}): note/task={url} vs yaml={base_adapter.url}"
                    f" (using {url}; sync task row + DB upsert_site, or the yaml entry)",
                    flush=True,
                )
            return replace(base_adapter, name=name, url=url)
    if url_from_note:
        if is_bohe_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="bohe",
                sign_selectors=['button:has-text("开始转动")', 'button:has-text("转动")', "text=开始转动"],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_arkengine_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="arkengine",
                sign_selectors=['button:has-text("立即签到")'],
                already_selectors=['text=今日已签到', 'text=已签到'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_agentrouter_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="agentrouter",
                sign_selectors=['button:has-text("签到")', 'button:has-text("今日签到")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_tabitoken_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="tabitoken",
                # 登录即签到,无签到按钮/文字;留默认选择器仅兜底,流程不依赖。
                sign_selectors=['button:has-text("签到")', 'button:has-text("今日签到")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_justwoker_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="justwoker",
                # 登录即签,无签到按钮/文字;留默认选择器仅兜底,流程不依赖。
                sign_selectors=['button:has-text("使用 GitHub 继续")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_gorouter_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="gorouter",
                # 登录即签,无签到按钮/文字;留默认选择器仅兜底,流程不依赖。
                sign_selectors=['button:has-text("使用 GitHub 继续")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_mzlone_site(url_from_note):
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="mzlone",
                # GitHub 登录 + 正常签到两步;登录后 /profile 有真「立即签到」区。
                sign_selectors=['button:has-text("立即签到")', 'button:has-text("每日签到")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签',
                                   'text=已签到'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_ultrarouter_site(url_from_note):
            # ultrarouter.org(New API 克隆):双账号(GitHub + Linux Do OAuth)登录 + 签到两步。
            # GitHub→your_github,LinuxDo→yourhandle;客户若仅 note URL 也落 ultrarouter kind。
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="ultrarouter",
                # 双账号登录卡按 GitHub/Linux Do 真实 CTA;签到区 /profile 有「立即签到」。
                sign_selectors=['button:has-text("立即签到")', 'button:has-text("签到领取奖励")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_nexa_site(url_from_note):
            # nexavlinks.com(New API 聚合站)。客户若仅 note URL 也落 nexa kind →
            # 按任务名进入单账号流程(linuxdo/email),名字不明确时默认 LinuxDO。
            return SiteAdapter(
                name=name,
                url=url_from_note,
                kind="nexa",
                sign_selectors=['button:has-text("立即签到")'],
                already_selectors=['text=今日已签到', 'text=签到成功', 'text=今日已签'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
            )
        if is_sub2api_site(url_from_note) or is_sub2api_name(name):
            # sub2api.0api.me(Sub2API 站):纯账密登录,签到位于 /custom/activity 的 iframe 中。
            return SiteAdapter(
                name=name,
                url="https://sub2api.0api.me/custom/activity",
                kind="sub2api",
                sign_selectors=['#checkin', 'button:has-text("立即签到")'],
                already_selectors=['#checkin-badge:has-text("今日已签")', 'text=今日已签到', 'text=今天已经签到过了', 'text=签到成功'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=True,
                login_url="https://sub2api.0api.me/login",
            )
        if is_chatflows_site(url_from_note) or is_chatflows_name(name):
            # chatflowsai(ai.chatflowsai.com, Sub2API 产品系)2026-11-24:iframe
            # 内嵌 /checkin/ 签到页,泛化 sub2api_checkin 参数化通道。
            return SiteAdapter(
                name=name,
                url="https://ai.chatflowsai.com/custom/daily-checkin",
                kind="sub2api",
                sign_selectors=['#btn', 'button:has-text("签到领取")'],
                already_selectors=['text=已领取', 'text=本轮已签到', 'text=今天已经签到过了', 'text=签到成功'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=True,
                iframe_url_hint="/checkin/",
                iframe_btn_id="btn",
            )
        if is_liuguang_site(url_from_note) or is_liuguang_name(name):
            # liuguang.ai(流光集) 2026-11-25: 自研滑块验证码签到,
            # liuguang_checkin 走 challenge → slide → checkin 三段式 API。
            return SiteAdapter(
                name=name,
                url="https://liuguang.ai/chat?view=assets",
                kind="liuguang",
                sign_selectors=['button:has-text("签到领取")'],
                already_selectors=['text=今日已签到', 'text=签到成功'],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                login_url="https://liuguang.ai/login",
            )
        if is_dygyz_site(url_from_note) or is_dygyz_name(name):
            # dygyz.pmcat.top(PM订阅公益站):LinuxDo 登录,签到位于 /dashboard 的「每日签到」卡片。
            return SiteAdapter(
                name=name,
                url="https://dygyz.pmcat.top/dashboard",
                kind="browser",
                sign_selectors=[
                    'button:has-text("立即签到领流量")',
                    'button:has-text("立即签到")',
                    'form[action="/checkin"] button',
                ],
                already_selectors=[
                    '.checkin-done',
                    '.flash-ok',
                    'text=今日已签',
                    'text=今日已签到',
                    'text=今天已经签到过了',
                    'text=签到成功',
                ],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=True,
                login_url="https://dygyz.pmcat.top/login",
            )
        if is_xmiaom_site(url_from_note) or is_xmiaom_name(name):
            # 咕嘎咕嘎生图站 (ai.xmiaom.com):LinuxDO SSO 登录,签到位于 /dashboard/overview.
            return SiteAdapter(
                name=name,
                url="https://ai.xmiaom.com/dashboard/overview",
                kind="xmiaom",
                sign_selectors=['button:has-text("立即签到")'],
                already_selectors=[
                    'button:has-text("已签到")',
                    'text=今日已签到',
                    'text="今日已签到"',
                    'text=已签到',
                    'text="已签到"',
                    'text=签到成功',
                ],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=True,
                login_url="https://ai.xmiaom.com/sign-in",
                site_timeout_s=150.0,
            )
        if is_jianzhile_site(url_from_note) or is_jianzhile_name(name):
            # 简直了 (jianzhile.vip): 带图形验证码的新型个人中心签到
            return SiteAdapter(
                name=name,
                url="https://jianzhile.vip/console/personal",
                kind="jianzhile",
                sign_selectors=['button:has-text("立即签到")'],
                already_selectors=[
                    'button:has-text("已签到")',
                    'text=今日已签到',
                    'text="今日已签到"',
                    'text=已签到',
                    'text="已签到"',
                    'text=签到成功',
                ],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=True,
                login_url="https://jianzhile.vip/login",
            )
        if is_ilovecat_site(url_from_note) or is_ilovecat_name(name):
            # 靴貓公益站 (api.ilovecat520.me): 支持 /dashboard/overview 与 /playground 入口.
            cat_url = (url_from_note or "").strip() or "https://api.ilovecat520.me/dashboard/overview"
            return SiteAdapter(
                name=name,
                url=cat_url,
                kind="ilovecat",
                sign_selectors=[
                    "button.cat-pet__cat",
                    "button.cat-fortune__drum",
                ],
                already_selectors=[
                    "text=明天再来摸摸吧",
                    "text=今天已经抽过了，明天再来抽一支吧。",
                ],
                trusted_sign_selectors=True,
                trusted_already_selectors=True,
                prefer_catalog_url=False,
                login_url="https://api.ilovecat520.me/login",
            )
        if is_huaweicloud_site(url_from_note) or is_huaweicloud_name(name):
            # 华为云开发者成长中心 (developer.huaweicloud.com/grow).
            match = next((a for a in _BUILTIN_SITE_ADAPTERS if a.name == "huaweicloud"), None)
            if match:
                return match
            return _B(
                name,
                "https://developer.huaweicloud.com/grow",
                signs=[
                    'button:has-text("立即签到")',
                    '.user-message-view-userValue-item button:has-text("立即签到")',
                    '.user-message-view-userValue-item button',
                ],
                already=[
                    '.user-message-view-userValue-item-button:has-text("已签到")',
                    '.user-message-view-userValue-item-button',
                    'text=今日已签到',
                    'text=签到成功',
                ],
                prefer_catalog_url=True,
                login_url="https://developer.huaweicloud.com/grow",
            )
        if "99442200.xyz" in (url_from_note or "").lower() or name.lower() in ("si", "furry", "furry api"):
            return _N(name, "https://si.99442200.xyz/profile", prefer_catalog_url=True)
        if "yuheng.site" in (url_from_note or "").lower() or name.lower() in ("yuheng", "玉衡", "玉衡中转"):
            return _N(name, "https://yuheng.site/profile", prefer_catalog_url=True)
        if "leileihog.top" in (url_from_note or "").lower() or name.lower() in ("leileihog", "一梦五千年"):
            match = next((a for a in SITE_ADAPTERS if a.name == "leileihog"), None)
            if not match:
                match = next((a for a in _BUILTIN_SITE_ADAPTERS if a.name == "leileihog"), None)
            if match:
                if match.name == name:
                    return match
                return replace(match, name=name)
        u = (url_from_note or "").lower()
        if any(x in u for x in ("/profile", "/console/personal", "/check-in", "/checkin")):
            return _N(name, url_from_note)
        return _B(name, url_from_note)
    return None


# Field allowlist for the JSONL history log. Explicit allowlist (not asdict)
# so a future evidence field carrying a token/secret can never land on disk.
# Nested evidence goes through evidence_dict (type-guarded, rejects arbitrary).
_LOG_SCALAR_FIELDS = (
    "status", "reason", "detail", "site", "adapter", "marked",
    "provider", "stage", "pre_state", "post_state", "transition", "attribution",
    "business_status", "business_reason", "projection_status", "projection_reason",
)
_LOG_MAX_FIELD_LEN = 240


def _log_trim(v: str) -> str:
    s = str(v or "")
    return s[:_LOG_MAX_FIELD_LEN]


def append_checkin_log(result: CheckinResult, day: str | None = None) -> None:
    """Append one JSON line (Metapi-style history, no DB)."""
    day = day or datetime.now().strftime("%Y-%m-%d")
    log_dir = CHECKIN_LOG_DIR
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"{day}.jsonl"
        payload: dict[str, Any] = {
            name: _log_trim(getattr(result, name, ""))
            for name in _LOG_SCALAR_FIELDS
        }
        payload["latency_ms"] = int(getattr(result, "latency_ms", 0) or 0)
        payload["action"] = evidence_dict(result.action)
        payload["confirmation"] = evidence_dict(result.confirmation)
        payload["identity"] = evidence_dict(result.identity)
        payload["balance"] = evidence_dict(result.balance)
        payload["ts"] = datetime.now().isoformat(timespec="seconds")
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"  ! log write failed: {e}", flush=True)


def write_last_run_status(
    *,
    exit_code: int,
    cdp: dict | None,
    results: list[CheckinResult] | None,
    reason: str = "",
    source: str = "cli",
    mode: str = "business",
    scope: str = "full",
    target_sites: list[str] | None = None,
    update_business_run: bool = True,
) -> None:
    """Atomically record every attempt and, when applicable, the business run."""
    ok = sum(1 for r in (results or []) if r.status == "OK")
    already = sum(1 for r in (results or []) if r.status == "ALREADY")
    fail = sum(1 for r in (results or []) if r.status == "FAIL")
    attribution_counts: dict[str, int] = {}
    evidence_counts: dict[str, int] = {}
    failure_counts: dict[str, int] = {}
    projection_failure_counts: dict[str, int] = {}
    for result in results or []:
        key = result.attribution or "legacy_unknown"
        attribution_counts[key] = attribution_counts.get(key, 0) + 1
    for result in results or []:
        if result.confirmation is not None:
            key = result.confirmation.kind
            evidence_counts[key] = evidence_counts.get(key, 0) + 1
        if result.status == "FAIL":
            key = result.reason or "unknown"
            failure_counts[key] = failure_counts.get(key, 0) + 1
        if result.projection_status == "failed":
            key = (result.projection_reason or "projection_failed").split(":")[0]
            projection_failure_counts[key] = projection_failure_counts.get(key, 0) + 1
    payload = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "exit": int(exit_code),
        "reason": reason or ("ok" if exit_code == 0 else "fail"),
        "source": source,
        "mode": mode,
        "scope": scope,
        "target_sites": sorted(target_sites or []),
        "cdp": {
            "http": (cdp or {}).get("http"),
            "headless": (cdp or {}).get("headless"),
            "pid": (cdp or {}).get("pid"),
            "port": (cdp or {}).get("port"),
        },
        "ok": ok,
        "already": already,
        "fail": fail,
        "total": ok + already + fail,
        "fail_sites": [r.site for r in (results or []) if r.status == "FAIL"],
        "evidence_counts": evidence_counts,
        "attribution_counts": attribution_counts,
        "failure_counts": failure_counts,
        "projection_failure_counts": projection_failure_counts,
    }
    try:
        LAST_ATTEMPT_STATUS.parent.mkdir(parents=True, exist_ok=True)
        targets = [LAST_ATTEMPT_STATUS]
        if update_business_run:
            targets.append(LAST_RUN_STATUS)
        for target in targets:
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
                tmp.replace(target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    except Exception as e:
        print(f"  ! last-run status write failed: {e}", flush=True)


def classify_run_scope(args, only: set[str]) -> tuple[str, list[str]]:
    """Only an unfiltered default-task batch may replace the full-run summary."""
    targeted = bool(only or args.retry_auto_fail or args.task_file)
    return ("targeted" if targeted else "full"), sorted(only)


def should_update_business_run(scope: str, source: str) -> bool:
    """Only cron/CLI full batches are the authoritative full-run summary.

    A web-triggered "run all" is a full batch in shape, but it is a manual
    maintenance/firefight action: it must not overwrite the daily cron full
    summary in last-run.json (the UI already tracks jobs + runs in SQLite and
    last-attempt.json is always updated). Returns False for any web source so a
    manual web rerun can never mask the scheduled batch result.
    """
    return scope == "full" and source != "web"


def parse_cli_args(argv: list[str] | None = None):
    import argparse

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
        type=float,
        default=SITE_TIMEOUT_S,
        help=f"Per-site wall-clock timeout in seconds (default {SITE_TIMEOUT_S:g}). "
        "A stuck site fails with reason=timeout and the batch continues.",
    )
    ap.add_argument(
        "--batch-timeout",
        type=float,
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
        repo_sh = Path(__file__).resolve().parent / "scripts" / "daily-checkin-cdp.sh"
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


def warn_if_task_file_resurrected(
    task_file_path: str, today_str: str, prior_task_count: int, created: bool
) -> None:
    """Loud warning when a vanished daily task file was re-seeded mid-day.

    A fresh seed is normal on first materialize (no DB rows yet). But if the
    DB already had task rows for today, the file existed earlier and was
    deleted out-of-band — iCloud sync rollback did exactly that to
    2026-11-13: the vanished file left dangling obsidian_path links and the
    re-seed silently restored a stale snapshot. Check-in behavior itself
    stays seed-driven and safe; this only surfaces the loss to the operator.
    """
    if not created or prior_task_count <= 0:
        return
    print(
        f"  !! daily task file vanished and was re-seeded: {task_file_path}"
        f" ({prior_task_count} DB task rows for {today_str} already existed)."
        " If this day already ran, reconcile the file against the"
        " panel/DB (checkboxes, URLs, rewards) — the fresh seed"
        " may have resurrected stale rows.",
        flush=True,
    )


async def run(argv: list[str] | None = None) -> int:
    """Run check-in batch. Returns process exit code (0/1/2)."""
    args = parse_cli_args(argv)
    if getattr(args, "doctor", False):
        return run_doctor()
    run_started = time.monotonic()
    source = getattr(args, "source", "cli")
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    run_scope, target_sites = classify_run_scope(args, only)
    today_str = datetime.now().strftime("%Y-%m-%d")
    task_file_path = args.task_file or default_task_file_path(today_str)
    store = store_from_env()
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
            prior_task_count = len(store.tasks(today_str))
        except Exception:
            prior_task_count = 0
        warn_if_task_file_resurrected(task_file_path, today_str, prior_task_count, created)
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
    run_id = store.create_run(today_str, source, endpoint)
    hard_error: tuple[int, str] | None = None
    site_timeout = float(getattr(args, "site_timeout", SITE_TIMEOUT_S) or 0) or SITE_TIMEOUT_S
    batch_timeout = float(getattr(args, "batch_timeout", BATCH_TIMEOUT_S) or 0) or BATCH_TIMEOUT_S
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
            def abort_remaining(start_index: int, detail: str) -> None:
                for aborted in pending[start_index:]:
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
                    except Exception as abort_store_err:
                        print(
                            f"  ! abort store write failed [{aborted.name}]: {abort_store_err}",
                            flush=True,
                        )
                    append_checkin_log(aborted_result, today_str)
                    results.append(aborted_result)

            for adapter_index, adapter in enumerate(pending):
                remaining = batch_deadline - time.monotonic()
                if remaining <= BATCH_CLEANUP_RESERVE_S:
                    hard_error = (2, f"batch_timeout:{batch_timeout:.0f}s")
                    abort_remaining(adapter_index, hard_error[1])
                    break
                # 站点可在 yaml 里申请更长的 wall clock (0 = 用批次默认值):
                # xmiaom 每次签到都要 logout+SSO, 失败重试一次需要两轮 SSO 预算。
                site_budget = float(getattr(adapter, "site_timeout_s", 0) or 0) or site_timeout
                effective_site_timeout = min(
                    site_budget, max(1.0, remaining - BATCH_CLEANUP_RESERVE_S)
                )
                name = adapter.name
                print(f"Running {name} [{adapter.kind}]...", flush=True)
                tab_id = None
                # Reconnect if Chrome/WS dropped mid-batch (never launch a new browser).
                try:
                    browser, reconn = await ensure_connected(p, browser, endpoint)
                    if reconn:
                        print("  reconnected CDP mid-batch", flush=True)
                except Exception as e:
                    print(f"  ! CDP reconnect failed: {e} — aborting remaining sites", flush=True)
                    hard_error = (2, f"cdp_lost:{e}"[:120])
                    abort_remaining(adapter_index, hard_error[1])
                    break
                pre_page_ids = page_ids(browser)
                result = fail_result("not_started", site=name, adapter=adapter.kind)
                t0 = time.monotonic()
                try:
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
                            result = await asyncio.wait_for(
                                checkin_on_page(page, adapter, browser=browser),
                                timeout=effective_site_timeout,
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
                            store.set_task_result(today_str, name, "pending", only_if_not_done=True)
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
                        continue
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
                    except Exception as db_err:
                        print(f"  ! set_task_result crash failed [{name}]: {db_err}", flush=True)
                    try:
                        store.add_run_item(run_id, result)
                    except Exception as audit_err:
                        print(f"  ! add_run_item failed (crash) [{name}]: {audit_err}", flush=True)
                    results.append(result)
                finally:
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
        finally:
            await safe_disconnect(browser)

    print("Done writing task file", flush=True)
    print_run_summary(results)
    ec, final_reason = finalize_batch_status(results, hard_error)
    store.finish_run(run_id, ec, final_reason)
    write_last_run_status(
        exit_code=ec, cdp=endpoint, results=results,
        reason=final_reason, source=source, scope=run_scope,
        target_sites=target_sites,
        update_business_run=should_update_business_run(run_scope, source),
    )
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


if __name__ == "__main__":
    import sys

    lock_handle = acquire_run_lock()
    if lock_handle is None:
        print("Another daily-checkin batch is already running", flush=True)
        raise SystemExit(4)
    try:
        raise SystemExit(asyncio.run(run(sys.argv[1:])))
    finally:
        release_run_lock(lock_handle)
