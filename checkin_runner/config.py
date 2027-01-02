"""Auto-extracted Phase 1 module: checkin_runner.config."""
from __future__ import annotations

import sys
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from checkin_core.models import ActionEvidence
from checkin_core.models import ConfirmationEvidence
from checkin_core.models import IdentityEvidence
from checkin_core.models import BalanceEvidence
_HERE = Path(__file__).resolve().parents[1]
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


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


# Cloudflare / Turnstile 求解器（经自建打码站转调白鸽，见 checkin_runner.cf_solver）。
# import 期与 reload_env_knobs() 共用这一份解析，避免两处默认值漂移。
CF_SOLVER_DEFAULT_BASES = ("http://10.144.144.9:8077", "http://10.144.144.1:8077")


def _cf_solver_knobs() -> dict[str, object]:
    # 默认随打码站 key 启用：配了 CAPTCHA_RUN_KEY 即视为开启；CF_SOLVER_ENABLED=0 显式关闭。
    def _flag(name: str, default: bool) -> bool:
        raw = os.environ.get(name, "").strip().lower()
        if not raw:
            return default
        return raw not in {"0", "false", "off", "no", "disabled"}

    # 打码站 base，按序主 → 备：主 mesh-huawei、热备 tencent-lh。CF_SOLVER_BASE 逗号
    # 分隔覆盖；未配置时沿用 CAPTCHA_RUN_BASE（单站，liuguang 滑块通道同款）。
    raw_bases = (
        os.environ.get("CF_SOLVER_BASE", "").strip()
        or os.environ.get("CAPTCHA_RUN_BASE", "").strip()
        or ",".join(CF_SOLVER_DEFAULT_BASES)
    )
    return {
        "CF_SOLVER_ENABLED": _flag("CF_SOLVER_ENABLED", True),
        "CF_SOLVER_BASES": tuple(b.strip().rstrip("/") for b in raw_bases.split(",") if b.strip()),
        # 与签到浏览器同出口的上游代理串（http://user:pass@host:port / socks5h://…）。
        # 同出口铁律：token 与 cf_clearance 绑定解题出口 IP + UA——不配则白鸽从其节点
        # 默认出口解题（对 siteverify 带 remoteip 的站点可能被判无效），cf_clearance 直接跳过。
        "CF_SOLVER_PROXY": os.environ.get("CF_SOLVER_PROXY", "").strip(),
        "CF_SOLVER_TIMEOUT_S": float(os.environ.get("CF_SOLVER_TIMEOUT_S", "60")),
        # 被动优先：先给本机 widget 一个自愈窗口，仍被挡才调白鸽（成功即计费）。
        "CF_SOLVER_PASSIVE_WAIT_S": float(os.environ.get("CF_SOLVER_PASSIVE_WAIT_S", "6")),
        # 点击后弹窗里的 Turnstile 控件等多久算「加载完」：api.js 已插入但没加载完时，
        # 最多等到这个时刻才把控件交给打码站（从进入人机等待算起；这段时间不占站点超时）。
        "CF_SOLVER_RENDER_WAIT_S": float(os.environ.get("CF_SOLVER_RENDER_WAIT_S", "60")),
        # 配额保护：每轮（进程）最多调用次数；连续 N 次 token 被站点拒收即熔断本轮。
        "CF_SOLVER_MAX_CALLS": int(os.environ.get("CF_SOLVER_MAX_CALLS", "40")),
        "CF_SOLVER_REJECT_BREAKER": int(os.environ.get("CF_SOLVER_REJECT_BREAKER", "3")),
        # 自铸（2027-01-02）：在签到浏览器自己里新开标签页、于站点域名的合成页上渲染 Turnstile
        # 取 token——同 profile / 同 Cookie / 同出口，天然满足 siteverify 的 remoteip 绑定，不花钱、
        # 不需要打码站 key，也不需要 CF_SOLVER_PROXY。真实 Chrome 能过而 patchright/Camoufox 等
        # 自动化浏览器被 Turnstile 判高风险（同出口 A/B 实测），所以放在 runner 侧而非打码站。
        # CF_SELF_MINT_ENABLED=0 关闭（回到「被动 → 付费」旧链路）。
        "CF_SELF_MINT_ENABLED": _flag("CF_SELF_MINT_ENABLED", True),
        # 单次自铸预算（含合成页加载 + 控件渲染 + 点击轮询）。
        "CF_SELF_MINT_BUDGET_S": float(os.environ.get("CF_SELF_MINT_BUDGET_S", "60")),
        # 控件 iframe 出现后先等这么久再点（内部挑战脚本要初始化；太早点会被忽略；
        # 非交互 widget 往往在这段里自己出 token）。
        "CF_SELF_MINT_SETTLE_S": float(os.environ.get("CF_SELF_MINT_SETTLE_S", "6")),
        # 连续 N 次自铸无 token 即本轮停用自铸（直接走付费站，避免每站白等一个预算）。
        "CF_SELF_MINT_BREAKER": int(os.environ.get("CF_SELF_MINT_BREAKER", "3")),
        # 每轮自铸次数上限（兜底：成败交替时熔断器不会触发，用总量封顶批次的额外耗时）。
        "CF_SELF_MINT_MAX_CALLS": int(os.environ.get("CF_SELF_MINT_MAX_CALLS", "12")),
        # 自铸计划线上下发（2027-01-02）：合成页「画什么 / 在哪画 / 怎么点 / 某站要不要自铸 /
        # 自铸与付费站谁先」由打码站 GET /v1/turnstile/mint-plan 下发（打码站 0.16.24），
        # 改一处只发站端、两台 runner 不动；上面的 BUDGET / SETTLE 退为「站不可达时的内置默认」。
        # remote = 先取线上 plan（站不可达 / 401 / 5xx / 坏 JSON / 校验失败一律回落内置默认），
        # local = 强制不走线上（排查用）。取 plan 需要打码站 key；没 key 时自铸照常、只用本地默认。
        "CF_SELF_MINT_PLAN": (os.environ.get("CF_SELF_MINT_PLAN", "remote").strip().lower() or "remote"),
        # 单站取 plan 的超时（秒）：主备都慢时最多拖这么久（各自计）。
        "CF_SELF_MINT_PLAN_TIMEOUT_S": float(os.environ.get("CF_SELF_MINT_PLAN_TIMEOUT_S", "3")),
        # 自铸结果回报站端（POST /v1/turnstile/mint-report，fire-and-forget，不含 token / cookie /
        # 账号，sitekey 只传前 8 位）：站端按 host 聚合并自动熔断常败的站。需要打码站 key。
        "CF_SELF_MINT_REPORT": _flag("CF_SELF_MINT_REPORT", True),
        # 是否接受站端下发的原始 HTML（默认 0：HTML 一律由本地模板 + 白名单生成）。只有站端
        # SLIDEX_TURNSTILE_MINT_RAW_HTML=1 且这里也为 1 时 plan 里的 html 才会被 fulfill 到站点
        # origin 下——开着等于「站被攻破 = 以任意签到站身份在本机真实 Chrome 执行 JS」。
        "CF_SELF_MINT_ALLOW_RAW_HTML": _flag("CF_SELF_MINT_ALLOW_RAW_HTML", False),
        # 上报里的 runner 标识（仅记录用，站端不读）：默认 daily-checkin/<短 sha>，
        # DAILY_CHECKIN_RUNNER 覆盖（多机部署区分用）。
        "RUNNER_TAG": _runner_tag(),
    }


def _runner_tag() -> str:
    """``daily-checkin/<短 sha>``；读不到 .git（打包部署 / 非 repo）就只报名字。"""
    name = os.environ.get("DAILY_CHECKIN_RUNNER", "").strip()
    if name:
        return name[:64]
    try:
        git_dir = Path(__file__).resolve().parent.parent / ".git"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            head = (git_dir / head[5:].strip()).read_text(encoding="utf-8").strip()
        return f"daily-checkin/{head[:7]}" if head else "daily-checkin"
    except Exception:
        return "daily-checkin"


globals().update(_cf_solver_knobs())


# Connect retry — a single CDP handshake hiccup must not kill the whole batch.
CONNECT_RETRIES = int(os.environ.get("CONNECT_RETRIES", "3"))


CONNECT_RETRY_BACKOFF_S = float(os.environ.get("CONNECT_RETRY_BACKOFF_S", "1.5"))


# Per-site wall clock — one stuck site (CF + SSO + waits) cannot stall the batch.
SITE_TIMEOUT_S = float(os.environ.get("SITE_TIMEOUT_S", "120"))


BATCH_TIMEOUT_S = float(os.environ.get("BATCH_TIMEOUT_S", "7200"))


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
    r"(?<!尚未)(?<!没有)(?<!还未)(?<!请先)(?<!未)今日已签到(?!上限|满|完)",
    r"(?<!尚未)(?<!没有)(?<!还未)(?<!请先)(?<!未)今日已签(?!到?\s*(?:按钮|上限|满|完))",
    # 「签到成功」仅当归为真实完成态确认:若后接「后才能/后可/随后才」等
    # 说明性/未来条件词(如 lucky0625 的「签到成功后才能翻牌」)是页面常驻
    # 指引文案,并非当日已签状态,必须排除,否则未签到也会被误判为 ALREADY。
    # 真实的完成态是「恭喜完成/独立句号结尾」或「今日+额度」结算句。
    r"(?<!未)今日签到成功(?!后|失败)",
    r"(?<!未能)(?<!尚未)(?<!没有)(?<!还未)(?<!未)(?<!不)签到成功(?![^{}]{0,6}?(?:后|之后|再|才|可|就|随即|方|便|失败))",
    r"(?<!未能)(?<!未)领取成功(?!.{0,4}?(?:后|再|才|即可|失败))",
    r"(?<!尚未)(?<!没有)(?<!未)今日已领取(?!完|上限|满|空)",
    r"(?<!尚未)(?<!没有)(?<!未)已经签到",
    r"今天的叶子已经摘过啦",
    r"already\s*checked\s*in",
    r"check[- ]?in\s*successful",
    r"(?<!not\s)(?<!n't\s)checked\s*in\s*today",
    r"(?<!尚未)(?<!未)今日签到完成",
    r"(?<!未能)(?<!未)签到完成",
)


# Weak tokens only valid WITH day context (handled in is_valid_checkin_confirm)
WEAK_NEED_TODAY = ("已签到", "已领取", "Checked in", "already checked")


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


AdapterKind = Literal["browser", "bohe", "newapi_profile", "arkengine", "agentrouter", "tabitoken", "justwoker", "gorouter", "mzlone", "ultrarouter", "nexa", "abnt", "relayfor", "darkforger", "pool", "sub2api", "xmiaom", "glados", "yunzhi", "ilovecat", "jianzhile", "nailao", "pmcat", "howtofix", "liuguang", "91token", "xiebanle", "receler", "switched", "mengmaai", "tianji"]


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



def reload_env_knobs() -> dict[str, object]:
    """Re-evaluate env-driven knobs and paths in place and return updated mapping."""
    global CDP_HTTP, SSO_TIMEOUT_S, CF_WAIT_S, CAPTCHA_WAIT_S, CTA_WAIT_S, SIGN_WAIT_S
    global MIN_DWELL_AFTER_SSO_CLICK_S, CONNECT_TIMEOUT_S, CDP_CALL_TIMEOUT_S
    global POLL_TURNSTILE_S, TURNSTILE_TOKEN_WAIT_S, CONNECT_RETRIES, CONNECT_RETRY_BACKOFF_S
    global SITE_TIMEOUT_S, BATCH_TIMEOUT_S, BATCH_CLEANUP_RESERVE_S
    global CHECKIN_LOG_DIR, LAST_RUN_STATUS, LAST_ATTEMPT_STATUS, RUN_LOCK_PATH
    global PROVIDER_ENGINE, ACCOUNTS_FILE
    CDP_HTTP = os.environ.get("CDP_HTTP", "").strip() or "http://127.0.0.1:9222"
    SSO_TIMEOUT_S = float(os.environ.get("SSO_TIMEOUT_S", "45"))
    CF_WAIT_S = float(os.environ.get("CF_WAIT_S", "80"))
    CAPTCHA_WAIT_S = float(os.environ.get("CAPTCHA_WAIT_S", "40"))
    CTA_WAIT_S = float(os.environ.get("CTA_WAIT_S", "8"))
    SIGN_WAIT_S = float(os.environ.get("SIGN_WAIT_S", "8"))
    MIN_DWELL_AFTER_SSO_CLICK_S = float(os.environ.get("MIN_DWELL_AFTER_SSO_CLICK_S", "4"))
    CONNECT_TIMEOUT_S = float(os.environ.get("CONNECT_TIMEOUT_S", "25.0"))
    CDP_CALL_TIMEOUT_S = float(os.environ.get("CDP_CALL_TIMEOUT_S", "5.0"))
    POLL_TURNSTILE_S = float(os.environ.get("POLL_TURNSTILE_S", "0.6"))
    TURNSTILE_TOKEN_WAIT_S = float(os.environ.get("TURNSTILE_TOKEN_WAIT_S", "12"))
    CONNECT_RETRIES = int(os.environ.get("CONNECT_RETRIES", "3"))
    CONNECT_RETRY_BACKOFF_S = float(os.environ.get("CONNECT_RETRY_BACKOFF_S", "1.5"))
    SITE_TIMEOUT_S = float(os.environ.get("SITE_TIMEOUT_S", "120"))
    BATCH_TIMEOUT_S = float(os.environ.get("BATCH_TIMEOUT_S", "7200"))
    BATCH_CLEANUP_RESERVE_S = float(os.environ.get("BATCH_CLEANUP_RESERVE_S", "30"))
    CHECKIN_LOG_DIR = Path(
        os.environ.get("DAILY_CHECKIN_LOG_DIR", str(Path.home() / ".hermes" / "checkin"))
    ).expanduser()
    LAST_RUN_STATUS = CHECKIN_LOG_DIR / "last-run.json"
    LAST_ATTEMPT_STATUS = CHECKIN_LOG_DIR / "last-attempt.json"
    RUN_LOCK_PATH = CHECKIN_LOG_DIR / "daily-checkin.lock"
    PROVIDER_ENGINE = os.environ.get("CHECKIN_PROVIDER_ENGINE", "provider").strip().lower()
    ACCOUNTS_FILE = Path(
        os.environ.get("DAILY_CHECKIN_ACCOUNTS_FILE", str(DEFAULT_ACCOUNTS_FILE))
    ).expanduser()
    cf_solver_knobs = _cf_solver_knobs()
    globals().update(cf_solver_knobs)
    return {
        k: globals()[k]
        for k in (
            "CDP_HTTP", "SSO_TIMEOUT_S", "CF_WAIT_S", "CAPTCHA_WAIT_S",
            "CTA_WAIT_S", "SIGN_WAIT_S", "MIN_DWELL_AFTER_SSO_CLICK_S",
            "CONNECT_TIMEOUT_S", "CDP_CALL_TIMEOUT_S", "POLL_TURNSTILE_S",
            "TURNSTILE_TOKEN_WAIT_S", "CONNECT_RETRIES", "CONNECT_RETRY_BACKOFF_S",
            "SITE_TIMEOUT_S", "BATCH_TIMEOUT_S", "BATCH_CLEANUP_RESERVE_S",
            "CHECKIN_LOG_DIR", "LAST_RUN_STATUS", "LAST_ATTEMPT_STATUS",
            "RUN_LOCK_PATH", "PROVIDER_ENGINE", "ACCOUNTS_FILE",
        )
    } | cf_solver_knobs


from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
