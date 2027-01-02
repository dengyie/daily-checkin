"""Auto-extracted Phase 1 module: checkin_runner.sso."""
from __future__ import annotations

import asyncio
import re
import time
import weakref
from typing import Any
from urllib.parse import urljoin
from urllib.parse import urlparse

from checkin_runner import cf_solver
from checkin_runner import config as _cfg
from checkin_runner.config import (
    ACCOUNT_FIELD_SELECTORS,
    AUTHORIZE_SELECTORS,
    CF_WAIT_S,
    CTA_WAIT_S,
    CheckinResult,
    GITHUB_AUTHORIZE_SELECTORS,
    GOTO_TIMEOUT_MS,
    LINUXDO_SELECTORS,
    LOGIN_SELECTORS,
    LOGIN_SUBMIT_SELECTORS,
    MIN_DWELL_AFTER_SSO_CLICK_S,
    OVERLAY_ZAPPER_JS,
    PASSWORD_FIELD_SELECTORS,
    SSO_POLL_S,
    SSO_TIMEOUT_S,
    TERMS_CLICK_SELECTORS,
    TURNSTILE_TOKEN_WAIT_S,
)
from checkin_runner.models import (
    fail_result,
    result_from_legacy,
)
from checkin_runner.predicates import (
    is_leileihog_site,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.cdp import (
    close_extra_pages,
    page_cdp_target_id,
    page_ids,
    register_sso_popup_tracker,
    sso_target_snapshot,
)
from checkin_runner.confirm import (
    classify_page_block,
    click_first_visible,
    fill_first_visible,
    is_auth_page_url,
    is_cloudflare,
    looks_logged_out,
    page_text,
    page_url,
    try_click_challenge_widgets,
    wait_for_any_visible,
    wait_text_ready,
)
from checkin_runner.dom_helpers import (
    wait_turnstile_token,
)

_SSO_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_sso_lock() -> asyncio.Lock:
    """Return a loop-scoped lock so concurrent browser tasks share OAuth flows safely."""
    loop = asyncio.get_running_loop()
    lock = _SSO_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _SSO_LOCKS[loop] = lock
    return lock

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


async def wait_out_cloudflare(page, max_s: float | None = None) -> str | None:
    """
    Wait for managed CF / Turnstile on real Chrome.
    Best-effort click challenge widgets; do NOT exit immediately.
    Return 'CLOUDFLARE' if still stuck, else None.

    求解链路（``cf_solver.active()``：自铸或付费站任一可用）：卡满 ``CF_SOLVER_PASSIVE_WAIT_S``
    仍在质询页时走 ``_sso_cf_clearance``——先在自铸专用标签页里真加载质询 URL 让真实 Chrome
    自己过（cf_clearance 落到共享 profile，不需要代理），再退到付费站换 cf_clearance（需
    **http/https** 的 ``CF_SOLVER_PROXY``：clearance 绑定解题出口 IP），重载后由本循环判定是否放行。
    """
    max_s = float(CF_WAIT_S) if max_s is None else float(max_s)
    started = time.monotonic()
    saw = False
    last_click = 0.0
    solve_tried = False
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
        if not solve_tried and cf_solver.active() and elapsed >= _cfg.CF_SOLVER_PASSIVE_WAIT_S:
            solve_tried = True
            await _sso_cf_clearance(page, url)
        await asyncio.sleep(1.5)
    url = await page_url(page)
    text = await page_text(page, 500)
    if is_cloudflare(url, text):
        return "CLOUDFLARE"
    return None


async def _sso_cf_clearance(page, url) -> bool:
    """卡在 CF 质询页时换 cf_clearance 并重载；返回是否已重载（随后由调用方重判）。

    先自铸（真实 Chrome 过整页质询，cf_clearance 落到共享 profile，不需要代理），再退到
    付费站（需 **http/https** 的 ``CF_SOLVER_PROXY``：clearance 绑定解题出口 IP，白鸽不支持
    socks5——12-14 给 turnstile 配的 SOCKS5 中继在这里用不上，``solve_page_cf_clearance`` 内部
    把它当作付费站不可用）。SSO 点击穿越循环（LinuxDO / GitHub）与 ``wait_out_cloudflare``
    共用这一条路径。
    """
    outcome = await cf_solver.solve_page_cf_clearance(page, url)
    if not outcome.ok:
        return False
    try:
        await page.reload(wait_until="commit", timeout=GOTO_TIMEOUT_MS)
    except Exception:
        return False
    return True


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
                    if await boxloc.count():
                        # 2026-12-29: <label> 内常嵌 <a>用户协议</a>，点 label 中心会误跳协议页
                        # 而漏勾 checkbox（minekuai #agree 实证）。优先直点 input[type=checkbox]，
                        # 仅在点击失败或自定义组件未变 checked 时回退点 label 左缘。
                        checked = False
                        try:
                            await boxloc.first.click(timeout=1200, force=True)
                            await asyncio.sleep(0.1)
                            checked = await boxloc.first.is_checked()
                        except Exception:
                            # 点击可能已在 DOM 生效后才超时抛错，先复查状态防回退点击把框反勾掉。
                            try:
                                checked = await boxloc.first.is_checked()
                            except Exception:
                                checked = False
                        if not checked:
                            await item.click(timeout=1200, force=True, position={"x": 8, "y": 8})
                    else:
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
        cur_url = await page_url(page)
        if _linuxdo_own_host(_linuxdo_page_host(cur_url)):
            print("  skip LinuxDO CTA scan (navigated onto linux.do host)", flush=True)
            return None
        if cur_url and cur_url != base_url:
            base_url, on_auth_page = await _linuxdo_page_context(page)
        loc, skipped = await _linuxdo_cta_candidate(
            page, sel, timeout_each, base_url, on_auth_page
        )
        if loc is None:
            if skipped:
                print(f"  skip LinuxDO CTA {sel} (LINUX DO chrome/dashboard link)", flush=True)
            continue
        if _linuxdo_own_host(_linuxdo_page_host(await page_url(page))):
            print("  skip LinuxDO CTA click (navigated onto linux.do host)", flush=True)
            return None
        try:
            await loc.click(timeout=3000, force=True)
            return sel
        except Exception:
            continue
    return None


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


def _is_oauth_callback_pending(url: str) -> bool:
    """True when URL is a login route or intermediate OAuth callback awaiting code exchange.

    SPA sites (e.g. New API clones such as mzlone.top/oauth/github?code=...&is)
    land on an empty callback route first while asynchronously exchanging `code`
    for session cookies. Returning OK or navigating away before that exchange
    completes leaves the session unauthenticated (mzlone 2026-12-18 FAIL:no_button).
    """
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    path = (parsed.path or "").lower().rstrip("/")
    if is_auth_page_url(url):
        return True
    if any(seg in path for seg in ("/oauth/", "/oauth2/", "/auth/callback")) or path in {
        "/oauth",
        "/callback",
    }:
        return True
    query = (parsed.query or "").lower()
    if any(tok in query for tok in ("code=", "token=", "oauth_ticket=")) and any(
        seg in path for seg in ("oauth", "callback", "login", "sign-in", "signin")
    ):
        return True
    frag = (parsed.fragment or "").lower()
    if frag:
        frag_path, _, frag_query = frag.partition("?")
        frag_path = frag_path.rstrip("/")
        if any(seg in frag_path for seg in ("/oauth/", "/oauth2/", "/auth/callback")) or frag_path in {
            "/oauth",
            "/callback",
        }:
            return True
        if any(tok in frag_query for tok in ("code=", "token=", "oauth_ticket=")) and any(
            seg in frag_path for seg in ("oauth", "callback", "login", "sign-in", "signin")
        ):
            return True
    return False


def sso_terminal_page_status(text: str, url: str) -> str | None:
    """Map deterministic OAuth-path failures without waiting for SSO timeout."""
    if is_linuxdo_authorize_url(url) and re.search(
        r"(?:你的信任等级\s*\d+\s*[，,]?\s*)?不满足该应用的要求", text or ""
    ):
        return "BUSINESS_INELIGIBLE"
    block = classify_page_block(text, url)
    if block and block[0] == "upstream_unavailable":
        return "UPSTREAM_UNAVAILABLE"
    return None


def is_terminal_sso_failure(status: object) -> bool:
    """True when an SSO helper status represents a deterministic failure."""
    return status in (
        "CLOUDFLARE",
        "TIMEOUT",
        "UPSTREAM_UNAVAILABLE",
        "BUSINESS_INELIGIBLE",
    ) or (bool(status) and str(status).startswith("FAIL"))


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
    """Serialize LinuxDO SSO so parallel workers never clobber shared OAuth popups."""
    async with _get_sso_lock():
        return await _try_linuxdo_sso_locked(
            page, origin_host=origin_host, browser=browser
        )


async def _try_linuxdo_sso_locked(page, origin_host: str = "", browser=None) -> str:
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
        if is_linuxdo_authorize_url(await page_url(page)):
            clicked = "redirected-to-authorize"
        else:
            clicked = await click_linuxdo_cta(page, timeout_each=1200)
            if not clicked and is_linuxdo_authorize_url(await page_url(page)):
                clicked = "redirected-to-authorize"
            if not clicked:
                await check_terms(page)
                await asyncio.sleep(0.4)
                if is_linuxdo_authorize_url(await page_url(page)):
                    clicked = "redirected-to-authorize"
                else:
                    clicked = await click_linuxdo_cta(page, timeout_each=1500)
                    if not clicked and is_linuxdo_authorize_url(await page_url(page)):
                        clicked = "redirected-to-authorize"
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
        cf_solve_tried = False
        reclicked = False
        closed_polls = 0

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
                if active is not page and not (hasattr(page, "is_closed") and page.is_closed()):
                    active = page
                    closed_polls = 0
                    continue
                closed_polls += 1
                if closed_polls >= 2:
                    print("  SSO root tab closed with no replacement tab", flush=True)
                    return "FAIL"
                await asyncio.sleep(1.0)
                continue
            closed_polls = 0

            lower_url = url.lower()
            elapsed = time.monotonic() - click_t0

            terminal_status = sso_terminal_page_status(text, url)
            if terminal_status:
                return terminal_status

            if is_cloudflare(url, text):
                if cloudflare_since is None:
                    cloudflare_since = time.monotonic()
                    print("  CF on OAuth path…", flush=True)
                elif (not cf_solve_tried and cf_solver.active()
                      and time.monotonic() - cloudflare_since >= _cfg.CF_SOLVER_PASSIVE_WAIT_S):
                    # 求解链路：卡满自愈窗口还在质询页 → 自铸 / 付费站换 cf_clearance 并重载，再判一遍
                    cf_solve_tried = True
                    if await _sso_cf_clearance(active, url):
                        cloudflare_since = None
                        await asyncio.sleep(2.0)
                        continue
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


async def try_github_oauth(page, timeout: float | None = None, browser=None, return_host: str = "agentrouter.org") -> str:
    """Serialize GitHub OAuth so parallel workers never clobber shared OAuth popups."""
    async with _get_sso_lock():
        return await _try_github_oauth_locked(
            page, timeout=timeout, browser=browser, return_host=return_host
        )


async def _try_github_oauth_locked(page, timeout: float | None = None, browser=None, return_host: str = "agentrouter.org") -> str:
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
    deadline = time.monotonic() + float(SSO_TIMEOUT_S if timeout is None else timeout)
    saw_authorize = False
    authorize_clicks = 0
    cloudflare_since = None
    cf_solve_tried = False
    pre_ids = page_ids(browser) if browser is not None else set()
    pre_ids.add(id(page))
    github_root_target_id = await page_cdp_target_id(page) if browser is not None else None

    async def _gh_loop() -> str:
        nonlocal saw_authorize, authorize_clicks, cloudflare_since, cf_solve_tried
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
                elif (not cf_solve_tried and cf_solver.active()
                      and time.monotonic() - cloudflare_since >= _cfg.CF_SOLVER_PASSIVE_WAIT_S):
                    # 求解链路：卡满自愈窗口还在质询页 → 自铸 / 付费站换 cf_clearance 并重载，再判一遍
                    cf_solve_tried = True
                    if await _sso_cf_clearance(cur, url):
                        cloudflare_since = None
                        await asyncio.sleep(2.0)
                        continue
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

            # 站点回跳(非未登录态、已离开 OAuth callback 换饼中转页)且走过授权页 → 视为授权完成
            if (
                saw_authorize
                and not is_github_authorize_url(lower_url)
                and not _is_oauth_callback_pending(lower_url)
                and not looks_logged_out(text)
            ):
                return "OK"

            # GitHub 已登录时授权页常一闪即回跳,SSO_POLL_S 轮询未必抓到 authorize
            # URL,saw_authorize 永不为 True → 旧逻辑超时。且 OAuth 常在新 tab 打开
            # 完成回跳(原 gate page 仍停在 /login 未登录态),只看 cur 会漏判。
            # 故遍历所有 page:任一已落回目标站点(return_host,且非 GitHub 登录表单、
            # 非 OAuth 换饼中转页、非未登录态)→ 视为授权完成回跳。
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
                            and not _is_oauth_callback_pending(tu)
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
    # 前置 tab 切换(login_prep_selectors):有的登录页默认停在验证码/扫码 tab,
    # 密码框不可见 → 探测必 NO_BUTTON,账密兜底形同虚设(minekuai 12-01/02/04/13
    # auth_required 的根因)。配置了 prep 选择器就先逐个点击,切出密码 tab 再探测。
    prep = list(getattr(adapter, "login_prep_selectors", []) or [])
    if prep:
        # 懒加载 SPA 登录页(如 minekuai Login-*.js)首次 is_visible 可能早于 chunk 渲染，
        # 短轮询至多 4s 等待前置 tab 按钮出现并点击切出密码框。
        prep_clicked = False
        prep_deadline = time.monotonic() + 4.0
        while not prep_clicked:
            for sel in prep:
                try:
                    loc = page.locator(sel).first
                    if await loc.is_visible(timeout=500):
                        await loc.click(timeout=2000)
                        await asyncio.sleep(0.8)
                        prep_clicked = True
                        break
                except Exception:
                    continue
            if prep_clicked or time.monotonic() >= prep_deadline:
                break
            try:
                cur_u = await page_url(page)
                cur_path = (urlparse(cur_u).path or "").lower() if cur_u else ""
                _authed_prefixes = (
                    "/dashboard", "/console", "/profile", "/panel",
                    "/keys", "/slot", "/wallet", "/account/profile",
                )
                on_authed_route = any(
                    cur_path == p or cur_path.startswith(p + "/")
                    for p in _authed_prefixes
                )
                if on_authed_route:
                    cur_t = await page_text(page, 400)
                    if cur_t.strip() and not looks_logged_out(cur_t):
                        break
            except Exception:
                pass
            await asyncio.sleep(0.4)
    try:
        pw_loc = page.locator("input[type='password']").first
        pw_visible = await pw_loc.is_visible(timeout=1000)
        if not pw_visible:
            pw_loc = page.locator("input[name='password']").first
            pw_visible = await pw_loc.is_visible(timeout=1000)
    except Exception:
        pw_visible = False
    if not pw_visible:
        print(f"  account login {adapter.name}: NO_BUTTON (no password input)", flush=True)
        return "NO_BUTTON"

    account, password = creds[0], creds[1]
    acct_sel = await fill(page, ACCOUNT_FIELD_SELECTORS, account)
    pw_sel = await fill(page, PASSWORD_FIELD_SELECTORS, password)
    if acct_sel is None or pw_sel is None:
        print(f"  account login {adapter.name}: FAIL (field missing)", flush=True)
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
        print(f"  account login {adapter.name}: FAIL (no submit button)", flush=True)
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
            print(f"  account login {adapter.name}: FAIL (still on auth page)", flush=True)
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
    if status == "BUSINESS_INELIGIBLE":
        return fail_result(
            "business_ineligible",
            detail="LinuxDO trust level below app requirement",
            adapter=adapter,
            stage="auth",
        )
    if status == "UPSTREAM_UNAVAILABLE":
        return fail_result(
            "upstream_unavailable",
            detail="SSO callback upstream unavailable",
            adapter=adapter,
            stage="auth",
        )
    return result_from_legacy(sso_fail_msg(status), adapter=adapter)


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



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
