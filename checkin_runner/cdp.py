"""Auto-extracted Phase 1 module: checkin_runner.cdp."""
from __future__ import annotations

import sys
import asyncio
import base64
import calendar
from concurrent.futures import ThreadPoolExecutor
import socket
import contextlib
import os
import json
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import cdp_launch
if sys.platform != 'win32':
    import fcntl
else:
    fcntl = None


# 驱动保持原生 playwright。2027-01-02 试过整体切 patchright：Turnstile 自铸确实能过（原生驱动
# 下 widget 根本不渲染），但 patchright 1.66 在 Chrome 158 上的 page.evaluate / add_init_script
# 落在隔离世界——window.turnstile 等页面全局不可见、init script 不生效，Turnstile 挂钩与依赖
# 页面全局的站点适配器会静默失效。所以：站点页继续用原生，Turnstile 自铸另起一条独立的
# patchright 连接（见 cf_solver._mint_browser；同进程双连接实测互不干扰）。
from playwright.async_api import async_playwright

from checkin_runner.config import (
    CDP_CALL_TIMEOUT_S,
    CDP_HTTP,
    CLOSE_TIMEOUT_S,
    CONNECT_RETRIES,
    CONNECT_RETRY_BACKOFF_S,
    CONNECT_TIMEOUT_S,
)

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


def _pick_restore_tab_id(
    page_tabs: list[dict[str, Any]],
    visible_id: str | None,
    first_hidden_page_id: str | None,
    first_hidden_any_id: str | None,
) -> str | None:
    """Choose the tab to restore focus to after waking frozen background tabs."""
    if visible_id:
        return visible_id
    if first_hidden_page_id:
        return first_hidden_page_id
    if first_hidden_any_id:
        return first_hidden_any_id
    return page_tabs[0]["id"] if page_tabs else None


def _activate_cdp_tab(base_url: str, tid: str) -> bool:
    """Activate a single CDP target via /json/activate; returns False on HTTP/network error."""
    try:
        req = urllib.request.Request(
            f"{base_url}/json/activate/{tid}",
            headers={"User-Agent": "daily-checkin-runner"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            _ = resp.read()
        return True
    except Exception:
        return False


def wake_suspended_cdp_tabs(
    cdp_http: str,
    *,
    max_rounds: int = 12,
    max_wait_s: float = 40.0,
) -> int:
    """Wake up tabs suspended/frozen by Chrome Memory Saver.

    Precision defense:
    1. Probes all page tabs in parallel via lightweight CDP websocket Runtime.evaluate
       so multiple frozen tabs only pay a single 1.0s socket timeout per round.
    2. Captures the user's original active/visible tab once before touching focus.
    3. Identifies ONLY tabs that are genuinely frozen/timed out ('frozen').
    4. Activates frozen tabs with a brief dwell so discarded renderers actually
       begin resuming, repeats boundedly until all page tabs respond or the
       budget expires, and restores original focus once at the end (keeping
       focus off thawing tabs inside intermediate rounds avoids re-throttling).
    5. When 0 tabs are frozen on the first probe, 0 activations and 0 sleeps occur.
    """
    base_url = cdp_http.rstrip("/")
    deadline = time.monotonic() + max(0.0, float(max_wait_s))
    total_woken = 0
    rounds = max(1, int(max_rounds))
    restore_tab_id: str | None = None
    woke_any = False

    try:
        for round_idx in range(rounds):
            url = f"{base_url}/json"
            req = urllib.request.Request(url, headers={"User-Agent": "daily-checkin-runner"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                tabs = json.loads(resp.read().decode("utf-8", "replace"))
            page_tabs = [t for t in tabs if t.get("type") == "page" and "id" in t]
            if not page_tabs:
                break

            visible_id: str | None = None
            first_hidden_page_id: str | None = None
            first_hidden_any_id: str | None = None
            frozen_tab_ids: list[str] = []
            responsive_count = 0

            ws_urls = [tab.get("webSocketDebuggerUrl") for tab in page_tabs]
            if len(page_tabs) > 1:
                with ThreadPoolExecutor(max_workers=min(16, len(page_tabs))) as pool:
                    states = list(
                        pool.map(
                            lambda u: probe_tab_visibility_and_liveness(u, timeout=1.0),
                            ws_urls,
                        )
                    )
            else:
                states = [probe_tab_visibility_and_liveness(ws_urls[0], timeout=1.0)]

            for tab, state in zip(page_tabs, states):
                tid = tab["id"]
                if state == "visible":
                    if visible_id is None:
                        visible_id = tid
                    responsive_count += 1
                elif state == "hidden":
                    responsive_count += 1
                    if first_hidden_any_id is None:
                        first_hidden_any_id = tid
                    tab_url = str(tab.get("url") or "")
                    if first_hidden_page_id is None and not tab_url.startswith("chrome-extension://"):
                        first_hidden_page_id = tid
                elif state == "frozen":
                    frozen_tab_ids.append(tid)

            if restore_tab_id is None:
                restore_tab_id = _pick_restore_tab_id(
                    page_tabs, visible_id, first_hidden_page_id, first_hidden_any_id
                )

            # If probe failed across all tabs (e.g. strict firewall), fall back once
            fallback_unprobed = responsive_count == 0 and not frozen_tab_ids
            if fallback_unprobed:
                frozen_tab_ids = [t["id"] for t in page_tabs if t["id"] != restore_tab_id]

            if not frozen_tab_ids:
                break

            for tid in frozen_tab_ids:
                if _activate_cdp_tab(base_url, tid):
                    total_woken += 1
                    woke_any = True
                    if not fallback_unprobed:
                        # Discarded/frozen Windows renderers cancel thaw if focus moves away in <50ms.
                        time.sleep(0.35)

            if fallback_unprobed or round_idx + 1 >= rounds:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))

        if woke_any and restore_tab_id:
            _activate_cdp_tab(base_url, restore_tab_id)

        return total_woken
    except Exception:
        if woke_any and restore_tab_id:
            _activate_cdp_tab(base_url, restore_tab_id)
        return total_woken


async def safe_connect(p) -> Any:
    """connect_over_cdp with bounded retries. A transient handshake hiccup
    (slow page table, race with another CDP client) must not abort the batch."""
    last_err: Exception | None = None
    try:
        pre_woken = await asyncio.to_thread(wake_suspended_cdp_tabs, CDP_HTTP)
        if pre_woken > 0:
            print(f"  ! Woke up {pre_woken} Chrome background tab(s) before CDP connect", flush=True)
    except Exception:
        pass
    for attempt in range(max(1, CONNECT_RETRIES)):
        # Heavy SPA tabs under Windows memory pressure can take >15s to finish
        # Playwright's Target.setAutoAttach even after frozen tabs are woken.
        timeout_s = min(30.0, CONNECT_TIMEOUT_S) if attempt == 0 else CONNECT_TIMEOUT_S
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



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
