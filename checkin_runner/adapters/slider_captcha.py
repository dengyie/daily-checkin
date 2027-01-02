"""Auto-extracted Phase 1 module: checkin_runner.adapters.slider_captcha."""
from __future__ import annotations

import asyncio
import base64
import socket
import os
import json
import math
import re
import ssl
import time
import urllib.request
from datetime import datetime
from urllib.parse import urlparse
from checkin_core.models import ActionEvidence

from checkin_runner import cf_solver
from checkin_runner.config import (
    CDP_HTTP,
    CF_WAIT_S,
    CheckinResult,
    GOTO_TIMEOUT_MS,
)
from checkin_runner.models import (
    SiteAdapter,
    fail_result,
    ok_result,
    pending_result,
    result_from_page_block,
)
from checkin_runner.accounts import (
    get_account_credential,
)
from checkin_runner.confirm import (
    _CHECKIN_EXHAUSTED_RE,
    _CHECKIN_NEGATION_RE,
    _enabled_sign_cta_visible,
    _neutralize_weak_checkin_noise,
    already_done,
    classify_page_block,
    confirm_signal,
    dom_confirmation,
    is_auth_page_url,
    is_cloudflare,
    is_valid_checkin_confirm,
    looks_logged_out,
    page_text,
    page_url,
    wait_for_any_visible,
    wait_text_ready,
)
from checkin_runner.balance import (
    confirmed_done_result,
)
from checkin_runner.dom_helpers import (
    handle_post_click_dialogs_if_needed,
)
from checkin_runner.sso import (
    bypass_chrome_interstitial_if_needed,
    check_terms,
    is_terminal_sso_failure,
    maybe_sso_if_needed,
    result_from_sso_failure,
    sso_fail_msg,
    try_linuxdo_sso,
    wait_out_cloudflare,
)

_LIUGUANG_SLIDE_MAX_TRIES = 4


# 2026-11-27 域名迁移 fallback: 旧域 liuguang.ai 会话已失效时自动切到新域。
# 只在本站专用通道内换 URL 重开页面, 不动 yaml/DB 里的 catalog URL(那些
# 由运维侧同步), 也不碰任何 cookie。新域 401 才真正判 auth_required。
_LIUGUANG_MIGRATED_URL = "https://llmlux.com/chat?view=assets"


_LIUGUANG_LEGACY_HOST = "liuguang.ai"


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
            provider = str(ch_body.get("provider") or "").strip().lower()
            if provider == "turnstile":
                sitekey = str(ch_body.get("siteKey") or ch_body.get("sitekey") or "").strip()
                if sitekey and cf_solver.active():
                    tok, tok_note = await cf_solver.solve_turnstile_sitekey(
                        page, site_url, sitekey, action="checkin", stage="api",
                    )
                    if tok:
                        resp = await _liuguang_api(
                            page,
                            "/api/account/checkin",
                            "POST",
                            {
                                "captcha": {
                                    "nonce": "turnstile",
                                    "ticket": tok,
                                    "randstr": "turnstile",
                                }
                            },
                        )
                        res = _liuguang_slide_result(resp)
                        await cf_solver.settle_if_pending(page, ok=res.ok)
                        return res
                    return fail_result(
                        "interactive",
                        detail=f"challenge HTTP {ch.get('_http_status')} provider=turnstile ({tok_note})",
                        adapter=kind, stage="protection",
                    )
                return fail_result(
                    "interactive",
                    detail=f"challenge HTTP {ch.get('_http_status')} provider=turnstile (requires interactive verification)",
                    adapter=kind, stage="protection",
                )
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
    """点「立即签到」铺出安全验证弹窗. 返回 ok / already / error.

    goto(wait_until=commit)+wait_text_ready 只保证外壳文本,SPA 水合期间
    「立即签到」可能未挂载或短暂 disabled,故轮询等按钮可点而非一击即判。
    """
    clicked = False
    for _ in range(30):
        clicked = await page.evaluate("""() => {
          const b = Array.from(document.querySelectorAll('button'))
            .filter((e) => e.getBoundingClientRect().width > 0 && !e.disabled)
            .find((e) => (e.innerText || '').includes('立即签到'));
          if (b) { b.click(); return true; }
          return false;
        }""")
        if clicked:
            break
        txt = await page_text(page, 500) or ""
        cleaned_txt = _neutralize_weak_checkin_noise(txt)
        if (
            ("已签到" in cleaned_txt or "已领取" in cleaned_txt)
            and "立即签到" not in cleaned_txt
            and not _CHECKIN_EXHAUSTED_RE.search(txt)
        ):
            return "already"
        await page.wait_for_timeout(400)
    if not clicked:
        return "error"
    # 前端有最长 2 秒网络检测,再渲染 React Aria 滑块(弹窗先「加载中...」)
    for _ in range(20):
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
        cur_url = await page_url(page)
        txt = await page_text(page, 600)
        if is_auth_page_url(cur_url) or looks_logged_out(txt):
            sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
            if sso_status == "OK":
                await asyncio.sleep(2.0)
                if not await _91token_ensure_ui(page, site_url, adapter):
                    return fail_result("cloudflare", adapter=kind)
                opened = await _91token_open_slider(page)
                if opened == "already":
                    return confirmed_done_result("91token 今日已签到", adapter=kind)
            elif sso_status == "CAPTCHA":
                return fail_result(
                    "interactive",
                    detail="91token login page blocked by captcha",
                    adapter=kind, stage="protection",
                )
            elif is_terminal_sso_failure(sso_status):
                return result_from_sso_failure(sso_status, kind)
            else:
                return fail_result(
                    "auth_required",
                    detail=sso_fail_msg(sso_status or "redirected to auth page"),
                    adapter=kind, stage="auth",
                )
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


def _mulink_done_text_matched(wtext: str, *, include_today_plus: bool = False) -> bool:
    """Match mulink done copy while rejecting exhausted-pool / negated / calendar noise."""
    cleaned = _neutralize_weak_checkin_noise(wtext)
    if (
        "今日已领取" in cleaned or "今日已领" in cleaned
        or "今日已打卡" in cleaned or "今天已打卡" in cleaned
        or "今日已签到" in cleaned or "今天已签到" in cleaned
    ):
        return True
    return bool(include_today_plus and "今天 +" in cleaned)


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
    if await wait_out_cloudflare(page, CF_WAIT_S):
        return fail_result("cloudflare", adapter=kind)
    init_block = classify_page_block(await page_text(page, 900), await page_url(page))
    if init_block:
        return result_from_page_block(init_block[0], init_block[1], adapter=kind)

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
        cur_url = await page_url(page)
        blk = classify_page_block(text, cur_url)
        if blk:
            return result_from_page_block(blk[0], blk[1], adapter=kind)
        if looks_logged_out(text) or "使用 LinuxDO 继续" in text or is_auth_page_url(cur_url):
            sso_status = await maybe_sso_if_needed(page, force=True, browser=browser)
            if sso_status == "OK":
                await asyncio.sleep(2.5)
                try:
                    await page.goto(shell_url, wait_until="networkidle", timeout=GOTO_TIMEOUT_MS)
                except Exception:
                    pass
                await wait_text_ready(page, 40, max(adapter.ready_rounds or 12, 15))
                if await wait_out_cloudflare(page, CF_WAIT_S):
                    return fail_result("cloudflare", adapter=kind)
                for _ in range(6):
                    wf = await get_wallet_container()
                    if wf is not None:
                        break
                    await asyncio.sleep(1)
            elif sso_status == "CAPTCHA":
                return fail_result(
                    "interactive",
                    detail="mulink login page blocked by captcha",
                    adapter=kind,
                    stage="protection",
                )
            elif is_terminal_sso_failure(sso_status):
                return result_from_sso_failure(sso_status, kind)
            else:
                return fail_result(
                    "auth_required",
                    detail=sso_fail_msg(sso_status or "logged out"),
                    adapter=kind,
                    stage="auth",
                )
        if wf is None:
            text = await page_text(page, 700)
            cur_url = await page_url(page)
            blk = classify_page_block(text, cur_url)
            if blk:
                return result_from_page_block(blk[0], blk[1], adapter=kind)
            if looks_logged_out(text) or "使用 LinuxDO 继续" in text or is_auth_page_url(cur_url):
                return fail_result("auth_required", detail=text[:120] or "logged out", adapter=kind, stage="auth")
            return fail_result("no_wallet_frame", detail=text[:120], adapter=kind, stage="action")

    # 已领态预判:「今日已领取/今日已领」(旧措辞)、「今日已打卡/今天已打卡」
    # (2026-09-13 措辞)、「今日已签到/今天已签到」(2026-12-12 实测最新措辞:
    # 点击成功后额度池副标题与 CTA 位均变「今日已签到」×3, 日历当日翻 ✓)。
    # 注意未签页脚注只有「本月已领」,不含「今日已领」。
    wtext = await wf.evaluate("document.body ? document.body.innerText : ''")
    if _mulink_done_text_matched(wtext):
        if "已打卡" in wtext:
            detail = "text=今日已打卡"
        elif "已签到" in wtext:
            detail = "text=今日已签到"
        else:
            detail = "text=今日已领取"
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
    if _mulink_done_text_matched(wtext2, include_today_plus=True):
        if "已打卡" in wtext2:
            done_detail = "打卡成功"
        elif "已签到" in wtext2:
            done_detail = "签到成功"
        else:
            done_detail = "领取成功"
        return confirmed_done_result(
            done_detail, adapter=kind,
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


async def _xmiaom_on_site(page) -> bool:
    """当前页面是否停在站点源上 (相对路径 fetch 只在这个源上有效)."""
    try:
        return urlparse(await page_url(page) or "").hostname == XMIAOM_HOST
    except Exception:
        return False


async def _check_slider_done_or_wait_cta(page, adapter: SiteAdapter, *, site_tag: str):
    """Shared done-state & CTA locator check for xmiaom / jianzhile slider sites.

    Never lets calendar/exhausted/negated '已签到' beat an enabled '立即签到' CTA.
    Returns (terminal_result_or_none, cta_btn_or_none).
    """
    kind = adapter.kind
    done_btn = page.locator('button:has-text("已签到"), button[data-disabled]:has-text("签到")').first
    cta_enabled = await _enabled_sign_cta_visible(
        page, sign_selectors=['button:has-text("立即签到")']
    )
    if await done_btn.count() > 0 and await done_btn.is_visible(timeout=1000):
        btn_txt = (await done_btn.inner_text()).strip()
        cleaned_btn = _neutralize_weak_checkin_noise(btn_txt)
        if (
            not cta_enabled
            and not _CHECKIN_EXHAUSTED_RE.search(btn_txt)
            and not _CHECKIN_NEGATION_RE.search(btn_txt)
            and "已签到" in cleaned_btn
        ):
            print(f"  {site_tag}: already checked in ({btn_txt})", flush=True)
            return confirmed_done_result("已签到", adapter=kind), None

    already_sig = await already_done(
        page,
        adapter.already_selectors,
        trusted_already=adapter.trusted_already_selectors,
        sign_selectors=adapter.sign_selectors,
    )
    if already_sig:
        print(f"  {site_tag}: already checked in ({already_sig})", flush=True)
        return confirmed_done_result(already_sig, adapter=kind), None

    cta_btn = page.locator('button:has-text("立即签到")').first
    if await cta_btn.count() == 0 or not await cta_btn.is_visible(timeout=3000):
        text_now = await page_text(page, 500)
        cleaned_now = _neutralize_weak_checkin_noise(text_now)
        if is_valid_checkin_confirm(text_now) or (
            "已签到" in cleaned_now
            and "立即签到" not in cleaned_now
            and not _CHECKIN_EXHAUSTED_RE.search(text_now)
        ):
            return confirmed_done_result("已签到", adapter=kind), None
        return fail_result("no_button", detail="button:has-text('立即签到') not found", adapter=kind), None

    return None, cta_btn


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

    # 4-5. 检查是否今日已签 / 查找立即签到 CTA
    done_res, cta_btn = await _check_slider_done_or_wait_cta(page, adapter, site_tag="xmiaom")
    if done_res is not None:
        return done_res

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
        page,
        adapter.already_selectors,
        trusted_already=adapter.trusted_already_selectors,
        sign_selectors=adapter.sign_selectors,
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

    # 3-4. 检查是否今日已签 / 查找立即签到 CTA
    done_res, cta_btn = await _check_slider_done_or_wait_cta(page, adapter, site_tag="jianzhile")
    if done_res is not None:
        return done_res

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
        page,
        adapter.already_selectors,
        trusted_already=adapter.trusted_already_selectors,
        sign_selectors=adapter.sign_selectors,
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



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
