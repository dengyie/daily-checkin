"""slidex slider_cdp 薄客户端(2026-12-15)— 「访问验证」滑块墙解锁能力接入。

用户指令:不自研拖动轨迹,直接接自建 slidex 打码站的 slider_cdp 类型
(与 z.ai 注册链 ~/.zfind/slider_remote.py 同一成熟链路,见知识库
[[slidex 打码站部署与运维]])。链路:

  本机 Chrome CDP(127.0.0.1:9222,仅回环) → 进程内 TCP 中继绑 mesh IP
  (10.144.144.100:19224,站端 SLIDEX_CDP_ALLOWED_ENDPOINTS 白名单已登记
  该端点给 checkin runner) → slidex 站 slider_cdp 附着模式连入,附着到
  URL 含 attachUrlMatch 的既有标签页,用站端人类轨迹池拖动求解。

安全边界(沿用 0.14.3 契约):附着页不归站端(_cdp_owned_page=False),
solve 结束只断连接,绝不关调用方页面/杀浏览器;不注 cookie。早退时关
中继 = 掐断站端 CDP 附着(站端无取消端点,这是唯一客户端止损)。

配置(env,缺省读 ~/.zfind/.env-captcha,同 zfind 惯例):
  SLIDER_CDP_ENABLED   0=显式关闭(缺省:配了 CAPTCHA_RUN_KEY 即启用)
  SLIDER_CDP_BASE      打码站 base(逗号分隔按序主→备);缺省沿用
                       CAPTCHA_RUN_BASE,再缺省 mesh-huawei + tencent-lh
  CAPTCHA_RUN_KEY      Bearer key(与 cf_solver 同一把;绝不打印)
  SLIDER_CDP_MESH_IP   本机 EasyTier IP(缺省 10.144.144.100)
  SLIDER_CDP_RELAY_PORT 中继端口(缺省 19224,站端白名单登记值)

任何失败(未配 key / mesh 不通 / 站点不可达 / 求解失败 / 页面未佐证)
一律返回 False,调用方落回原 gate 流程——签到永不断。
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request

LOCAL_CDP_PORT = 9222                # 日常签到 Chrome 的 CDP(仅回环)
DEFAULT_MESH_IP = "10.144.144.100"   # 本机 utun0(EasyTier)
DEFAULT_RELAY_PORT = 19224           # 站端白名单给 checkin runner 的端点
DEFAULT_BASES = ("http://10.144.144.9:8077", "http://10.144.144.1:8077")
SOLVE_TIMEOUT_S = 180.0              # 客户端封顶:站端硬预算 170s,客户端必须
                                     # > 170(否则站端还在拖、客户端先掐 socket
                                     # →RuntimeError);对齐 zfind slider_remote。
                                     # 引擎单站墙钟已由 sites.yaml 提到 480s
                                     # (agentrouter 最坏两轮求解 190+190s)。
CLAIM_GRACE_S = 8.0                  # 站点声明 code==0 后等页面佐证的窗口
                                     # (code==0 只是声明不是判决,防空壳成功)

_RELAY_SERVER = None
_RELAY_CONNS: set = set()


def _load_env_file() -> None:
    """读 ~/.zfind/.env-captcha(setdefault,真 env 优先),拿到 key/base。"""
    path = os.path.expanduser("~/.zfind/.env-captcha")
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


_load_env_file()


def enabled() -> bool:
    raw = os.environ.get("SLIDER_CDP_ENABLED", "").strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    return bool(os.environ.get("CAPTCHA_RUN_KEY", "").strip())


def _bases() -> list[str]:
    raw = (
        os.environ.get("SLIDER_CDP_BASE", "").strip()
        or os.environ.get("CAPTCHA_RUN_BASE", "").strip()
    )
    if not raw:
        return list(DEFAULT_BASES)
    return [b.strip().rstrip("/") for b in raw.split(",") if b.strip()]


def _mesh_ip() -> str:
    return os.environ.get("SLIDER_CDP_MESH_IP", "").strip() or DEFAULT_MESH_IP


def _relay_port() -> int:
    try:
        return int(os.environ.get("SLIDER_CDP_RELAY_PORT", "").strip() or DEFAULT_RELAY_PORT)
    except ValueError:
        return DEFAULT_RELAY_PORT


def _api_key() -> str:
    return os.environ.get("CAPTCHA_RUN_KEY", "").strip()


async def _ensure_relay() -> None:
    """mesh 侧 RELAY_PORT → 回环 9222 的 TCP 转发(幂等;退出/早退即收)。"""
    global _RELAY_SERVER
    if _RELAY_SERVER is not None:
        return

    async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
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

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _RELAY_CONNS.add(writer)
        try:
            up_r, up_w = await asyncio.open_connection("127.0.0.1", LOCAL_CDP_PORT)
        except Exception:
            writer.close()
            _RELAY_CONNS.discard(writer)
            return
        try:
            await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))
        finally:
            _RELAY_CONNS.discard(writer)

    _RELAY_SERVER = await asyncio.start_server(_handle, _mesh_ip(), _relay_port())


async def close_relay() -> None:
    """关中继并斩断已建连接:站端会话失去 CDP 附着,无法再 re-arm/drag。"""
    global _RELAY_SERVER
    srv, _RELAY_SERVER = _RELAY_SERVER, None
    if srv is not None:
        srv.close()
    for w in list(_RELAY_CONNS):
        try:
            w.close()
        except Exception:
            pass
    _RELAY_CONNS.clear()


def get_cdp_ws() -> str:
    """GET /json/version 取 browser ws 真实端点,host 改写成 mesh 中继地址。

    路径必须保留 Chrome 的真实 /devtools/browser/<uuid>(站端白名单按前缀
    匹配;Chrome 只认真实 uuid,别名会 404)。
    """
    req = urllib.request.Request(f"http://127.0.0.1:{LOCAL_CDP_PORT}/json/version")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=5) as r:
        info = json.loads(r.read())
    ws = info.get("webSocketDebuggerUrl") or ""
    if not ws:
        raise RuntimeError("no webSocketDebuggerUrl from CDP")
    return ws.replace(f"127.0.0.1:{LOCAL_CDP_PORT}", f"{_mesh_ip()}:{_relay_port()}", 1)


def _http_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    """同步 POST;非 2xx 也返回 (status, body),传输层异常才抛。key 绝不打印。"""
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_api_key()}",
            "User-Agent": "daily-checkin-slider-cdp/0.1",
        },
    )
    # 打码站在 mesh 网段,必须直连(系统代理/Clash 会吃掉 10.144.144.x)。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status), _as_dict(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), _as_dict(exc.read())
        except Exception:
            return int(exc.code), {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"station unreachable ({type(exc).__name__})") from exc


def _as_dict(raw: bytes) -> dict:
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


# 页面态快照 JS(判定成功的页面侧真源;与 slider_remote._pass_state 同口径,
# 补 embed 模式窗体 id 与 agentrouter 全页墙标题「访问验证」)。
_PASS_STATE_JS = """() => {
    const ids = ['aliyunCaptcha-window-popup', 'aliyunCaptcha-window-float',
                 'aliyunCaptcha-window-embed'];
    const w = ids.map(i => document.getElementById(i)).find(Boolean);
    const k = document.getElementById('aliyunCaptcha-sliding-slider');
    const vis = e => { if (!e) return false; const r = e.getBoundingClientRect();
        const cs = getComputedStyle(e);
        return r.width > 10 && r.height > 10 && cs.display !== 'none'
               && cs.visibility !== 'hidden'; };
    const texts = [...document.querySelectorAll('div,span,p,h1')]
        .map(e => (e.textContent || '').trim().toLowerCase())
        .filter(t => t && t.length <= 60);
    const has = arr => texts.some(t => arr.some(m => t.includes(m)));
    const challenge = has([
        'please complete security verification',
        'please drag the slider',
        'click to start verification',
        '请完成安全验证', '请拖动滑块', '请按住滑块', '点击开始验证',
        '验证失败', 'verification failed',
        '验证超时', '请关闭后重试', '请点击重试',
    ]);
    const wall = has(['访问验证']);
    const passed = has(['验证通过', '验证成功', 'verification success', 'verified']);
    return {visible: vis(w) || vis(k),
            gone: (!w || !vis(w)) && (!k || !vis(k)),
            challenge, wall, passed};
}"""


async def page_pass_state(page) -> dict:
    try:
        state = await page.evaluate(_PASS_STATE_JS)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _state_pass(state: dict) -> bool:
    """页面态 → 是否通过:见到成功文案,或挑战 UI 已收起且无任何挑战/墙文案。"""
    if not state:
        return False
    if state.get("passed"):
        return True
    return bool(state.get("gone")) and not state.get("challenge") and not state.get("wall")


async def _wait_page_pass(page, timeout_s: float, poll: float = 0.5) -> bool:
    import time as _time
    deadline = _time.monotonic() + timeout_s
    while _time.monotonic() < deadline:
        if _state_pass(await page_pass_state(page)):
            return True
        await asyncio.sleep(poll)
    return False


async def _confirm_claim(page, grace_s: float) -> bool:
    """站点声明 code==0 后的页面佐证窗口;见到失败文案立即判负。"""
    import time as _time
    deadline = _time.monotonic() + grace_s
    while _time.monotonic() < deadline:
        state = await page_pass_state(page)
        if _state_pass(state):
            return True
        if state.get("challenge") and not state.get("passed"):
            # 挑战文案仍在(含「验证失败」)→ 不认,继续下一 base
            return False
        await asyncio.sleep(0.5)
    return False


async def solve_slider_cdp(page, url_match: str, timeout_s: float = SOLVE_TIMEOUT_S) -> bool:
    """滑块求解入口:提交 slider_cdp 附着求解,页面态佐证才算数。

    Returns: True=页面佐证通过;False=任何失败(调用方落回原流程)。
    """
    if not enabled():
        return False
    try:
        await _ensure_relay()
        ws = get_cdp_ws()
    except Exception as e:
        print(f"  slider-cdp: endpoint unavailable: {e}", flush=True)
        try:
            await close_relay()
        except Exception:
            pass
        return False

    payload = {
        "type": "slider_cdp",
        "cdpEndpoint": ws,
        "attachUrlMatch": url_match,
        "callerId": "checkin-runner",
    }
    poller = asyncio.create_task(_wait_page_pass(page, timeout_s + 20))
    result = False
    stations: list = []

    async def _abort_pending() -> None:
        orphan = False
        for t in stations:
            if not t.done():
                t.cancel()
                orphan = True
        if orphan:
            await close_relay()

    try:
        for base in _bases():
            station = asyncio.create_task(asyncio.wait_for(
                asyncio.to_thread(_http_json, f"{base}/v1/solve", payload, timeout_s),
                timeout=timeout_s + 10))
            stations.append(station)
            # 站点求解与页面态竞速:谁先出结果用谁,页面通过立即终止站点调用
            await asyncio.wait([station, poller], return_when=asyncio.FIRST_COMPLETED)
            claimed = False
            if station.done():
                try:
                    status, resp = station.result()
                    claimed = status == 200 and resp.get("code") == 0
                    print(f"  slider-cdp: {base} -> http={status} code={resp.get('code')} claim={claimed}",
                          flush=True)
                except Exception as e:
                    print(f"  slider-cdp: {base} error: {type(e).__name__}", flush=True)
            if poller.done() and poller.result():
                # 页面先过立即认(页面态是唯一真源;不等站代码——to_thread 不可
                # 取消,等它只会白挂秒数)。abort 掐中继断站端附着。
                await _abort_pending()
                result = True
                break
            if claimed:
                # code==0 必须页面佐证——空壳成功(0.13.x)返回的正是 code:0
                if await _confirm_claim(page, CLAIM_GRACE_S):
                    result = True
                    break
                print("  slider-cdp: 声明 code=0 但页面未佐证 → 不认,继续下一 base",
                      flush=True)
        else:
            # 两站都失败:给页面态一个短宽限(站端可能刚拖完、页面态稍后才收起)
            if not poller.done():
                try:
                    await asyncio.wait_for(asyncio.shield(poller), timeout=10)
                except Exception:
                    pass
            if poller.done() and poller.result():
                await _abort_pending()
                result = True
    finally:
        poller.cancel()
        # 断站端 CDP 附着(幂等;下次 solve 重建)。正常结束也关:中继只在求解期暴露。
        try:
            await close_relay()
        except Exception:
            pass
    return result
