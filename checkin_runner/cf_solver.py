"""Cloudflare / Turnstile 求解器——经自建打码站转调白鸽（pigeonw）。

链路：runner → 打码站（主 mesh-huawei → 热备 tencent-lh）→ 白鸽 → token / cf_clearance。
白鸽 key 只在打码站服务端（``SLIDEX_PIGEONW_KEY``）；runner 只持有打码站 key
（``CAPTCHA_RUN_KEY``，与 liuguang 滑块通道同一把），不需要知道白鸽 key。

协议：打码站 captcha.run 兼容同步接口 ``POST /v1/solve`` + ``{code,msg,data}`` 信封
（与 ``adapters/slider_captcha.py`` 的 liuguang 客户端同款）。主 → 备只在传输层
故障转移：401 / 参数 4xx / 业务失败（code != 0）不转移——同 key 同上游，换站不会更好。

同出口铁律：turnstile token 与 cf_clearance 绑定**解题出口 IP**（+ UA）。runner 的
9222 Chrome 走本机 Clash 出口，白鸽默认从它自己的节点出口解题：

* turnstile：``CF_SOLVER_PROXY`` 配了就带上（与浏览器同出口的上游代理串），否则
  节点默认出口解题——对 siteverify 带 remoteip 的站点（New API 即是）可能被判无效；
* cf_clearance：不配 proxy 直接跳过（白鸽文档：不传 proxy 时 Cookie 绑定在打码
  节点自身出口，本机无法使用）。

被动优先 + 配额保护：白鸽成功即计费，所以先给本机 widget 一个自愈窗口
（``CF_SOLVER_PASSIVE_WAIT_S``）才调白鸽；买 token 之前先验「页面有入口能接收」；
每页每轮最多解 2 次；每轮调用数有上限（``CF_SOLVER_MAX_CALLS``）；连续 N 次 token 被
站点拒收即熔断本轮（系统性出口不匹配，再解只是白烧额度）。

自铸（2027-01-02，``CF_SELF_MINT_ENABLED``，排在被动之后、付费站之前）：在签到浏览器里
另开一个标签页，用 ``page.route`` 在站点域名的 URL 上伪造一个只含
``<div class="cf-turnstile" data-sitekey=…>`` 的合成页（不请求站点），等控件渲染后点
checkbox、从隐藏 input 读 token，关掉标签页，再经同一套回填脚本喂给应用。同 profile /
同 Cookie / 同 Clash 规则出口 → 天然满足 siteverify 的 ``remoteip`` 绑定，不花钱、不需要
打码站 key 与 ``CF_SOLVER_PROXY``。为什么放 runner 而不是打码站：站端拉起的自动化浏览器
（patchright Chromium 的 headless / 新 headless / 有头）在同一出口下全部在「Verifying…」里
空转复位，只有用户自己的真实 Chrome 一次点击即过（同出口 A/B 实测）。铸币标签页由一条
**独立的 patchright 连接**打开（``_mint_browser``）：原生 playwright 会话附着会给每个 page /
frame 发 ``Runtime.enable``，Turnstile 探测到就不渲染 widget（必过测试 key 下 40s 不渲染 vs
patchright 15s 出 token）；而 runner 的站点页仍走原生 playwright——patchright 1.66 在 Chrome 158
上的 evaluate / init script 落在隔离世界，整体切换会让挂钩与依赖页面全局的适配器静默失效。
自铸有自己的熔断（连续 N 次无 token）与每轮上限；无 token / 没装 patchright / 抛错都只是
「这一步没成」，接着走付费站，绝不把一次签到变成异常。

页面接线（Turnstile）：New API 系前端用显式渲染——点签到后弹窗里
``window.turnstile.render(el, {sitekey, callback})``，token 只经 ``callback`` 进应用
状态，DOM 上拿不到 sitekey。故把 ``window.turnstile`` 的 render / getResponse /
reset / remove 换成记录 / 注入包装（``TURNSTILE_HOOK_JS``：init script + 当前文档各装
一次，幂等）记录每个 widget 的 sitekey / action / cData / callback；求出 token 后喂回
应用——应用取 token 的三种写法（callback、隐藏 input、轮询 getResponse）都覆盖——
应用自己发带 token 的请求，既有「只认业务确认」的判定链路一字不改。包装必须在官方
api.js 建好对象**之后**做——预先定义 ``window.turnstile`` 会让 api.js 不暴露 API、
整页 widget 失效。

接入点（全部「被动路径失败后才介入」，求解器关闭时行为与接入前一致）：

* turnstile token：``dom_helpers.wait_turnstile_token``（点击前的被动 widget）、
  ``confirm.wait_out_captcha``（点击后弹窗，New API 主场景）、自建流程
  ``spin_and_web.cross_checkin``（脚本自带 getResponse 轮询失败后）与
  ``spin_and_web.darkforger_checkin``（弹窗提交按钮卡住时）；
* cf_clearance：``sso.wait_out_cloudflare`` 与两个 SSO 点击穿越循环（经
  ``sso._sso_cf_clearance``，需 ``CF_SOLVER_PROXY``）；
* 生命周期：``engine.run`` 开头 ``reset_run_state``（每轮重置计数 / 熔断），
  ``engine.print_run_summary`` 收尾打印本轮白鸽的账；
* 裁决：喂入后只在拿到业务确认时记「站点接受」——「验证码不再挡路」不算（后端拒收时
  前端可能直接关弹窗报错）；站点流程收尾 ``settle_from_result``（``checkin_on_page``）
  按这一站的最终结果定，非成功即拒收。

点击后的验证弹窗（New API 系）：前端先发不带 token 的请求、被拒后才弹「安全验证」，
**此时才懒加载** api.js 渲染控件——不挡签到按钮，文案里也没有「人机验证」，
``captcha_blocking`` 认不出来。故点击后另认「页面在等一枚 Turnstile token」
（``awaiting_token``）：控件没渲染出来不算试过，等它渲染完（上限
``CF_SOLVER_RENDER_WAIT_S``）再交给打码站；等渲染与求解的时间不占站点超时
（``charged_seconds``，engine 的站点 wall clock 按它顺延）。**这条路只在配了同出口
``CF_SOLVER_PROXY`` 时启用**（``lazy_modal_enabled``）：New API 的 siteverify 带
``remoteip``，token 绑定客户端 IP，节点默认出口解出来的必被拒——不配就不买。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import urllib.error
import urllib.request
import weakref
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from checkin_runner import config as _cfg

__all__ = [
    "CFSolverError",
    "SolverOutcome",
    "arm_turnstile_hook",
    "awaiting_token",
    "charged_seconds",
    "detail_suffix",
    "note_cta_click",
    "enabled",
    "active",
    "self_mint_available",
    "self_mint_enabled",
    "self_mint_shutdown",
    "has_pending_verdict",
    "lazy_modal_enabled",
    "notes_for",
    "release_page_overrides",
    "reset_run_state",
    "run_stats",
    "solve",
    "solve_page_cf_clearance",
    "solve_page_turnstile",
    "settle_if_pending",
    "settle_from_result",
    "turnstile_re_rendered_after",
]

# 每页每轮最多求解次数（点击前的被动 widget + 点击后弹窗各算一次）。
MAX_ATTEMPTS_PER_PAGE = 2

# 控件还没渲染出来时的跳过备注——调用方据此判断「没发起购买，不算试过」。
NO_WIDGET_DETAIL = "no turnstile widget/sitekey on page"

# 页面 URL 里的 hash / 查询串不参与 siteverify 的 hostname 判定，去掉更稳。
_STATUS_SITEKEY_JS = r"""async () => {
  try {
    const r = await fetch('/api/status', { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    if (!r.ok) return '';
    const j = await r.json();
    const d = (j && j.data) ? j.data : j;
    return (d && d.turnstile_check && d.turnstile_site_key) ? String(d.turnstile_site_key) : '';
  } catch (e) { return ''; }
}"""

# 必须是 IIFE：add_init_script 把脚本当原始语句执行（箭头函数字符串只会创建一个
# 从未被调用的函数），page.evaluate 则直接求值得到 'installed' / 'already'。
#
# 后置包装，绝不预先在 window 上定义 turnstile：官方 api.js 见到 window 上已有该属性
# 就不暴露 API，window.turnstile 始终是 undefined、整页 widget 失效（2026-12-13 用官方
# 测试 sitekey 1x00000000000000000000AA 实测）。所以只在 api.js 建好对象之后，把它的
# 方法换成记录 / 注入包装（普通赋值，对象身份不变），时机有三层：
#   ① 应用动态插入 api.js（New API 等 React 应用的写法）——插入那一刻就给该 <script>
#      挂 capture 阶段 load 监听；目标上的 capture 监听先于应用的 onload 回调，保证
#      赶在应用首次 render 之前；
#   ② 页面 HTML 里静态写的 <script>——DOMContentLoaded（capture）时包装；
#   ③ 低频轮询兜底：脚本在监听挂上之前就执行完、或 api.js 之后又把方法换掉。
# 包四个方法，全是透传：render 记录 widget（sitekey / action / cData / callback /
# widget id）；getResponse 让喂进去的 token 对「轮询 getResponse 取 token」的应用可见
# （应用取 token 共三种写法：callback、隐藏 input、getResponse）；reset / remove 清掉
# 喂进去的 token（应用重置 widget 后旧 token 不能再被读到）。
# （脚本识别用 includes 而非正则字面量：URL 里的 / 会提前结束正则。）
# 改这段 JS 后必跑 scripts/verify_turnstile_hook.py（官方真库复验，单测桩证明不了兼容性）。
TURNSTILE_API_MARK = "challenges.cloudflare.com/turnstile"
TURNSTILE_HOOK_JS = r"""(() => {
  if (window.__cfSolverHook && window.__cfSolverHook.installed) return 'already';
  if (typeof WeakMap !== 'function' || typeof WeakSet !== 'function') return 'unsupported';
  const reg = window.__cfSolverHook = { installed: true, seq: 0, widgets: [], byId: {}, apiSeen: 0 };
  const wrapState = new WeakMap();
  const seenScripts = new WeakSet();
  // 应用把方法解构出来单独调用时 this 是 window / undefined：还原成 api 对象。
  const receiver = (obj, self) => (self === undefined || self === window ? obj : self);
  const injectedAlive = (w) => !!w.injected && !(w.el && typeof w.el === 'object' && w.el.isConnected === false);
  const makeWrapper = (obj, name, real) => {
    if (name === 'render') return function () {
      const el = arguments[0];
      const opts = arguments[1];
      const rec = { seq: ++reg.seq, el, sitekey: '', action: '', cdata: '', callback: null,
                    widgetId: null, injected: '', t: Date.now() };
      try {
        if (opts && typeof opts === 'object') {
          rec.sitekey = String(opts.sitekey || '');
          rec.action = String(opts.action || '');
          rec.cdata = String(opts.cData || opts.cdata || '');
          if (typeof opts.callback === 'function') rec.callback = opts.callback;
        }
      } catch (e) {}
      reg.widgets.push(rec);
      const id = real.apply(receiver(obj, this), arguments);
      if (typeof id === 'string' && id) { rec.widgetId = id; reg.byId[id] = rec; }
      return id;
    };
    if (name === 'getResponse') return function () {
      const id = arguments[0];
      let rec = null;
      if (id !== undefined && id !== null) rec = reg.byId[id] || null;
      else {
        const live = reg.widgets.filter(injectedAlive);
        rec = live.length ? live[live.length - 1] : null;
      }
      if (rec && injectedAlive(rec)) return rec.injected;
      return real.apply(receiver(obj, this), arguments);
    };
    // reset / remove：清掉该 widget（不传 id = 全部）喂进去的 token，再原样转给官方实现。
    return function () {
      const id = arguments[0];
      for (const w of reg.widgets) {
        if (id === undefined || id === null || w.widgetId === id) w.injected = '';
      }
      return real.apply(receiver(obj, this), arguments);
    };
  };
  const wrapApi = (obj) => {
    if (!obj || (typeof obj !== 'object' && typeof obj !== 'function')) return false;
    const state = wrapState.get(obj) || {};
    for (const name of ['render', 'getResponse', 'reset', 'remove']) {
      const real = obj[name];
      if (typeof real !== 'function' || state[name] === real) continue;
      const wrapped = makeWrapper(obj, name, real);
      try { obj[name] = wrapped; } catch (e) { continue; }
      if (obj[name] !== wrapped) continue;
      state[name] = wrapped;
    }
    wrapState.set(obj, state);
    return !!state.render;
  };
  const armScript = (node) => {
    if (!node || node.nodeType !== 1) return;
    if (String(node.tagName).toLowerCase() !== 'script') {
      if (typeof node.querySelectorAll === 'function') node.querySelectorAll('script').forEach(armScript);
      return;
    }
    // 同一个标签会被多次扫到（初始扫描 / 插入记录 / src 赋值）：只挂一次监听。
    if (seenScripts.has(node)) return;
    if (!String(node.src || '').includes('%s')) return;
    seenScripts.add(node);
    reg.apiSeen += 1;
    node.addEventListener('load', () => wrapApi(window.turnstile), true);
  };
  // 安装时 api.js 可能已经落地（arm 晚于首次导航）：立即包一次。
  wrapApi(window.turnstile);
  try {
    const start = () => {
      try { document.querySelectorAll('script').forEach(armScript); } catch (e) {}
      new MutationObserver((muts) => {
        for (const m of muts) {
          if (m.type === 'attributes') armScript(m.target);
          else for (const n of m.addedNodes) armScript(n);
        }
      }).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['src'] });
    };
    start();
  } catch (e) {}
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('script').forEach(armScript);
    wrapApi(window.turnstile);
  }, true);
  setInterval(() => wrapApi(window.turnstile), 200);
  return 'installed';
})()""" % TURNSTILE_API_MARK

# el 可能是元素、容器 id 字符串，甚至 null（Turnstile 都接受）：只有「确定已从 DOM
# 摘除」才算失效；非元素的可见性一律按 false 处理，但仍可作为回填兜底目标。
_TURNSTILE_VISIBILITY_JS = """const gone = (el) => !!el && typeof el === 'object' && el.isConnected === false;
  const visible = (el) => {
    if (!el || typeof el !== 'object' || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };"""

TURNSTILE_STATE_JS = """() => {
  %s
  const reg = window.__cfSolverHook;
  if (!reg || !reg.installed) return { hooked: false, widgets: [], apiSeen: 0 };
  const widgets = [];
  for (const w of reg.widgets) {
    if (gone(w.el)) continue;
    let hasToken = false;
    try {
      const root = typeof w.el === 'string' ? document.querySelector(w.el) : w.el;
      const inp = root && typeof root.querySelector === 'function'
        ? root.querySelector('[name="cf-turnstile-response"]') : null;
      if (inp && inp.value) hasToken = true;
      if (!hasToken && window.turnstile && typeof window.turnstile.getResponse === 'function' && w.widgetId) {
        if (window.turnstile.getResponse(w.widgetId)) hasToken = true;
      }
    } catch (e) {}
    widgets.push({ seq: w.seq, sitekey: w.sitekey, action: w.action, cdata: w.cdata,
                   hasCallback: typeof w.callback === 'function', visible: visible(w.el),
                   hasToken });
  }
  // apiSeen：页面上是否出现过 api.js 脚本标签（排查「挂钩装了但没记录到 widget」）。
  return { hooked: true, widgets, apiSeen: reg.apiSeen || 0 };
}""" % _TURNSTILE_VISIBILITY_JS

# 隐式渲染兜底：sitekey 在容器的 data-sitekey 上。只认 Turnstile 的 key 形态
# （0x/1x/2x/3x 开头）或 .cf-turnstile 容器——reCAPTCHA（6L…）/hCaptcha 的 key 不走此通道。
TURNSTILE_DOM_PROBE_JS = r"""() => {
  let sitekey = '', action = '', cdata = '';
  for (const c of document.querySelectorAll('[data-sitekey]')) {
    const key = String(c.getAttribute('data-sitekey') || '');
    if (!key || !(/^[0-9]x/.test(key) || c.classList.contains('cf-turnstile'))) continue;
    sitekey = key;
    action = String(c.getAttribute('data-action') || '');
    cdata = String(c.getAttribute('data-cdata') || '');
    break;
  }
  return { sitekey, action, cdata,
           traces: document.querySelectorAll('[name="cf-turnstile-response"]').length };
}"""

# 买 token 之前先确认页面有入口能把它送进应用：隐式渲染靠隐藏 input / data-callback。
TURNSTILE_RECEIVER_JS = r"""() => ({
  inputs: document.querySelectorAll('[name="cf-turnstile-response"]').length,
  dataCallback: Array.from(document.querySelectorAll('[data-callback]'))
    .some((c) => typeof window[String(c.getAttribute('data-callback') || '')] === 'function'),
})"""

# 回调优先（显式渲染）；隐藏 input + data-callback 全局函数兜底（隐式渲染）；喂进去的
# token 同时记在 widget 上，轮询 getResponse() 的应用也读得到。
# via：callback / data-callback / input / getResponse / none——none 表示 token 没送进页面。
# 参数是 token（字符串）或 [token, seq]：给了 seq 就只喂那个 widget（sitekey 是它的）。
TURNSTILE_DELIVER_JS = r"""async (arg) => {
  %s
  const token = Array.isArray(arg) ? arg[0] : arg;
  const want = Array.isArray(arg) ? arg[1] : 0;
  const reg = window.__cfSolverHook;
  let via = 'none', seq = null, inputs = 0, injected = false;
  if (reg) {
    const alive = reg.widgets.filter((w) => !gone(w.el));
    const withCb = alive.filter((w) => typeof w.callback === 'function');
    // 没给 seq：最新可见的带回调 widget → 最新带回调 → 最新存活。
    const host = want
      ? (alive.filter((w) => w.seq === want)[0] || null)
      : (withCb.filter((w) => visible(w.el)).slice(-1)[0] || withCb.slice(-1)[0] || alive.slice(-1)[0] || null);
    // 先记再调回调（回调抛错也不影响 getResponse 可见）；其余 widget 的旧 token 清掉。
    for (const w of reg.widgets) w.injected = '';
    if (host) {
      seq = host.seq;
      host.injected = token;
      injected = true;
      if (typeof host.callback === 'function') {
        try { host.callback(token); via = 'callback'; } catch (e) {}
      }
    }
  }
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  for (const el of document.querySelectorAll('[name="cf-turnstile-response"]')) {
    try {
      setter.call(el, token);
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      inputs += 1;
    } catch (e) {}
  }
  for (const c of document.querySelectorAll('[data-callback]')) {
    const fn = window[String(c.getAttribute('data-callback') || '')];
    if (typeof fn !== 'function') continue;
    try { fn(token); if (via === 'none') via = 'data-callback'; } catch (e) {}
  }
  if (via === 'none' && inputs) via = 'input';
  // 没回调也没隐藏 input 的 widget：token 记在它身上，轮询 getResponse 的应用读得到。
  if (via === 'none' && injected) via = 'getResponse';
  return { via, seq };
}""" % _TURNSTILE_VISIBILITY_JS

# api.js 正在加载：脚本标签已插入页面、window.turnstile 还没就位。控件要等脚本加载完
# 才会 render（New API 系签到弹窗里的写法），Cloudflare 慢时这个状态会持续好几秒。
TURNSTILE_LOADING_JS = r"""() => ({
  api: !!document.querySelector('script[src*="challenges.cloudflare.com/turnstile"]'),
  hasApi: typeof window.turnstile !== 'undefined',
})"""


class CFSolverError(RuntimeError):
    """求解失败。``kind``：config / network（打码站不可达）/ 打码站返回的失败 kind。"""

    def __init__(
        self, message: str, *, kind: str = "network", retryable: bool = True,
        detail: str = "", code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.detail = detail
        self.code = code


@dataclass
class SolverOutcome:
    """一次求解尝试的结果：``status`` = solved / skipped / failed。"""

    status: str
    kind: str
    detail: str = ""
    elapsed_s: float = 0.0
    retryable: bool = False
    # 喂入的 widget 序号（显式渲染）：站点拒收后前端会重挂 widget，seq 更大。
    seq: int | None = None
    via: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "solved"

    @property
    def widget_missing(self) -> bool:
        """控件还没渲染出来：没发起购买，不计入每页次数，调用方可以等它渲染后再来。"""
        return self.status == "skipped" and self.detail == NO_WIDGET_DETAIL


@dataclass
class _PageState:
    attempts: int = 0
    clearance_attempts: int = 0
    pending_verdict: bool = False
    last_seq: int | None = None
    # 最近一次点击业务按钮时挂钩已记录的 widget 序号：之后才渲染的是这次点击触发的验证
    click_seq: int = 0
    # 花在打码站上的 wall clock（等控件渲染 + 求解），含进行中的一段；见 charged_seconds
    solver_s: float = 0.0
    solver_since: float | None = None
    solver_depth: int = 0


@dataclass
class _RunState:
    calls: int = 0
    solved: int = 0
    rejects: int = 0
    consecutive_rejects: int = 0
    consecutive_station_failures: int = 0
    breaker_reason: str = ""
    # 熔断是「站点拒收」打开的：这类对自铸同样生效（同一条链喂 token）；付费站超时 /
    # 不可达打开的熔断只挡付费站，自铸照常——白鸽宕机时自铸正是要顶上。
    reject_breaker: bool = False
    # 自铸（同浏览器合成页）：次数 / 成功 / 连续无 token / 自铸自己的熔断原因。
    self_calls: int = 0
    self_ok: int = 0
    consecutive_self_failures: int = 0
    self_breaker_reason: str = ""


_STATION_FAILURE_BREAKER = 2
_STATION_BREAKER_KINDS = frozenset(
    {
        "pigeonw_timeout",
        "turnstile_backup_timeout",
        "pigeonw_not_configured",
        "turnstile_backup_not_configured",
        "network",
        "timeout",
        "station_unreachable",
        "empty_payload",
    }
)
_STATION_HTTP_BREAKER_KINDS = frozenset(
    {"pigeonw_http_error", "turnstile_backup_http_error"}
)
_STATION_HTTP_BREAKER_CODES = ("HTTP_502", "HTTP_503", "HTTP_504", "HTTP_402", "HTTP_403")


def _is_station_breaker_failure(exc_kind: str, detail: str = "") -> bool:
    if exc_kind in _STATION_BREAKER_KINDS:
        return True
    if exc_kind in _STATION_HTTP_BREAKER_KINDS:
        d_upper = (detail or "").upper()
        return any(code in d_upper for code in _STATION_HTTP_BREAKER_CODES)
    return False


def _record_station_failure(exc_kind: str, detail: str = "") -> None:
    if not _is_station_breaker_failure(exc_kind, detail):
        return
    _RUN.consecutive_station_failures += 1
    if _RUN.consecutive_station_failures >= _STATION_FAILURE_BREAKER and not _RUN.breaker_reason:
        _RUN.breaker_reason = (
            f"{_RUN.consecutive_station_failures} consecutive solver timeouts/unreachable ({exc_kind})"
        )
        print(f"  cf-solver: breaker open — {_RUN.breaker_reason}", flush=True)


_RUN = _RunState()
_PAGES: "weakref.WeakKeyDictionary[Any, _PageState]" = weakref.WeakKeyDictionary()
_NOTES: "weakref.WeakKeyDictionary[Any, list[str]]" = weakref.WeakKeyDictionary()
_OVERRIDES: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()
_ARMED: "weakref.WeakSet" = weakref.WeakSet()


def reset_run_state() -> None:
    """每轮批次开始时清空计数 / 熔断 / 页面备注（测试也用它隔离用例）。"""
    global _RUN
    _RUN = _RunState()
    _PAGES.clear()
    _NOTES.clear()
    _OVERRIDES.clear()
    _ARMED.clear()


def run_stats() -> dict[str, int | str]:
    return {
        "calls": _RUN.calls, "solved": _RUN.solved, "rejects": _RUN.rejects,
        "breaker_reason": _RUN.breaker_reason,
        "self_calls": _RUN.self_calls, "self_ok": _RUN.self_ok,
        "self_breaker_reason": _RUN.self_breaker_reason,
    }


def enabled() -> bool:
    """付费站通道是否启用：开关打开且配了打码站 key。"""
    return bool(_cfg.CF_SOLVER_ENABLED and _api_key())


def self_mint_enabled() -> bool:
    """自铸是否启用：只看开关，不需要打码站 key / 同出口代理（在签到浏览器自己里解）。"""
    return bool(_cfg.CF_SOLVER_ENABLED and _cfg.CF_SELF_MINT_ENABLED)


def active() -> bool:
    """求解链路是否启用（自铸或付费站任一可用）：挂钩 / 页面在等 token 的识别按它开。"""
    return enabled() or self_mint_enabled()


def _api_key() -> str:
    return os.environ.get("CAPTCHA_RUN_KEY", "").strip()


def _page_state(page) -> _PageState:
    try:
        state = _PAGES.get(page)
    except TypeError:  # 不可弱引用的 page（裸 object() 的测试替身等）：用一次性临时状态
        return _PageState()
    if state is None:
        state = _PageState()
        try:
            _PAGES[page] = state
        except TypeError:  # 同上：查得到但存不进的情况，也退化为本函数内临时状态
            pass
    return state


def _note(page, text: str) -> None:
    try:
        _NOTES.setdefault(page, []).append(text)
    except TypeError:
        pass
    print(f"  cf-solver: {text}", flush=True)


def notes_for(page) -> list[str]:
    try:
        return list(_NOTES.get(page, []))
    except TypeError:
        return []


# 挂钩已记录的 render 次数：点击业务按钮前记一次，之后才渲染的 widget 才是这次点击触发的。
_HOOK_SEQ_JS = "() => (window.__cfSolverHook && window.__cfSolverHook.seq) || 0"


async def note_cta_click(page) -> None:
    """记下点击业务按钮这一刻的 widget 序号基线（须在点击之前调用）。"""
    if not active():
        return
    seq = await _eval(page, _HOOK_SEQ_JS)
    try:
        if isinstance(seq, (int, float)):
            _page_state(page).click_seq = int(seq)
    except Exception:
        pass


def lazy_modal_enabled() -> bool:
    """点击后才懒加载的验证弹窗要不要交给求解链路。

    这类弹窗目前只见于 New API 系，而 New API 的 siteverify 带 ``remoteip``——token 绑定
    客户端 IP，从别的出口解出来必被拒（2026-12-14 anytoken 实弹：链路全通、站点拒收）。
    付费站只在配了同出口 ``CF_SOLVER_PROXY`` 时才走这条路，免得每轮白烧额度；自铸在签到
    浏览器自己里解、出口天然一致，不需要代理。
    """
    if self_mint_enabled():
        return True
    return enabled() and bool(_cfg.CF_SOLVER_PROXY)


async def awaiting_token(page, *, after_click: bool = False) -> str:
    """页面正在等一枚 Turnstile token 才能继续签到。

    ``widget``：控件已渲染且有回调可投喂（``after_click`` 时只认这次点击之后才渲染的——
    页面自带的常驻 widget 不算在等验证）；``loading``：api.js 已插入但还没加载完，控件
    尚未渲染；空串：不是这两种状态。
    """
    if not active():
        return ""
    state = await _eval(page, TURNSTILE_STATE_JS)
    if isinstance(state, dict):
        try:
            floor = _page_state(page).click_seq if after_click else 0
        except Exception:
            floor = 0
        for w in reversed(state.get("widgets") or []):
            if not isinstance(w, dict) or not w.get("sitekey"):
                continue
            if int(w.get("seq") or 0) <= floor:
                break
            # Widget stays mounted on inline Turnstile pages (loxo/ajimage) after passing;
            # once a token is present it is no longer awaiting verification.
            if w.get("hasToken"):
                return ""
            if w.get("hasCallback"):
                return "widget"
    loading = await _eval(page, TURNSTILE_LOADING_JS)
    if isinstance(loading, dict) and loading.get("api") and not loading.get("hasApi"):
        return "loading"
    return ""


def _charge_begin(page) -> None:
    """开始一段打码站时间（等控件渲染 / 求解）。进行中的这段也计入，站点超时实时看得到。"""
    try:
        state = _page_state(page)
    except Exception:
        return
    state.solver_depth += 1
    if state.solver_depth == 1:
        state.solver_since = time.monotonic()


def _charge_end(page) -> None:
    try:
        state = _page_state(page)
    except Exception:
        return
    if state.solver_depth <= 0:
        return
    state.solver_depth -= 1
    if state.solver_depth == 0 and state.solver_since is not None:
        state.solver_s += max(0.0, time.monotonic() - state.solver_since)
        state.solver_since = None


def charged_seconds(page) -> float:
    """本页花在打码站上的 wall clock（等控件渲染 + 求解，含进行中的一段）。

    engine 的站点超时按它顺延：慢 Cloudflare 的日子控件十几秒后才渲染、再交给打码站
    求解十几秒，固定的站点预算会把一次就要成功的签到掐断（求解还在跑，额度照扣）。
    """
    try:
        state = _page_state(page)
    except Exception:
        return 0.0
    total = state.solver_s
    if state.solver_since is not None:
        total += max(0.0, time.monotonic() - state.solver_since)
    return total


def detail_suffix(page) -> str:
    """挂到结果 detail 尾部的求解备注（面板/投影里一眼看出是白鸽救回来的）。"""
    notes = notes_for(page)
    return f" [cf-solver: {'; '.join(notes)}]" if notes else ""


# ── 打码站客户端 ────────────────────────────────────────────────────────────


def _http_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    """同步 POST；非 2xx 也返回 (status, body)，传输层异常才抛 CFSolverError。"""
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_api_key()}",
            "User-Agent": "daily-checkin-cf-solver/0.1",
        },
    )
    # 打码站在 mesh 网段，必须直连（系统代理 / Clash 7897 会把 10.144.144.x 也吃掉）。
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
        raise CFSolverError(
            f"station unreachable ({type(exc).__name__})", kind="network", detail=str(exc)[:200]
        ) from exc


def _as_dict(raw: bytes) -> dict:
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _solve_sync(
    kind: str,
    url: str,
    *,
    sitekey: str = "",
    action: str = "",
    cdata: str = "",
    proxy: str = "",
    timeout_s: float,
) -> dict:
    """主 → 备故障转移的同步求解；成功返回打码站 ``data``（附加 ``_base``）。"""
    if not _api_key():
        raise CFSolverError(
            "CAPTCHA_RUN_KEY not set (station key)", kind="config", retryable=False
        )
    payload: dict[str, Any] = {"type": kind, "url": url}
    if sitekey:
        payload["sitekey"] = sitekey
    if action:
        payload["action"] = action
    if cdata:
        payload["cdata"] = cdata
    if proxy:
        payload["proxy"] = proxy
    # 调用方预算透传：runner 等多久，打码站就只等多久——否则这里已经放弃回退被动
    # 等待，站里还在轮询，白鸽事后解出照样计费。
    payload["timeout"] = max(1, int(timeout_s))
    last: CFSolverError | None = None
    for base in _cfg.CF_SOLVER_BASES:
        try:
            status, body = _http_json(f"{base}/v1/solve", payload, timeout_s + 10.0)
        except CFSolverError as exc:
            last = exc
            print(f"  cf-solver: {base} unreachable, trying next station ({exc})", flush=True)
            continue
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        code = body.get("code")
        if status == 200 and code == 0:
            return {**data, "_base": base}
        kind_name = str(data.get("kind") or "")
        if not kind_name:
            kind_name = "station_unauthorized" if status == 401 else "station_error"
        error = CFSolverError(
            str(body.get("error") or body.get("msg") or f"HTTP {status}"),
            kind=kind_name,
            retryable=bool(data.get("retryable")) or status >= 500,
            code=code if isinstance(code, int) else None,
        )
        # 并发闸满 / 繁忙 / 5xx：备站是独立实例，换站有意义；其余（401、参数
        # 4xx、白鸽侧业务失败）同 key 同上游，换站不会更好，直接上抛。
        if status >= 500 or status == 429:
            last = error
            print(f"  cf-solver: {base} {error.kind}, trying next station", flush=True)
            continue
        raise error
    raise last or CFSolverError("no station configured", kind="config", retryable=False)


async def solve(
    kind: str, url: str, *, sitekey: str = "", action: str = "", cdata: str = "",
    proxy: str = "", timeout_s: float | None = None,
) -> dict:
    """在线程池里跑同步求解，不卡事件循环；外层再兜一层超时。"""
    budget = float(timeout_s if timeout_s is not None else _cfg.CF_SOLVER_TIMEOUT_S)
    return await asyncio.wait_for(
        asyncio.to_thread(_solve_sync, kind, url, sitekey=sitekey, action=action,
                          cdata=cdata, proxy=proxy, timeout_s=budget),
        timeout=budget + 15.0,
    )


def _admit(kind: str) -> str:
    """配额闸：返回跳过原因，空串 = 放行。"""
    if _RUN.breaker_reason:
        return f"breaker open ({_RUN.breaker_reason})"
    if _RUN.calls >= _cfg.CF_SOLVER_MAX_CALLS:
        return "call budget exhausted for this run"
    return ""


def _clean_url(url: str) -> str:
    parts = urlsplit(url or "")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


async def _page_url(page) -> str:
    url = getattr(page, "url", None)
    if not url:
        try:
            url = await page.evaluate("() => location.href")
        except Exception:
            url = ""
    return str(url or "")


async def _eval(page, js: str, arg=None, timeout: float = 6.0):
    try:
        return await asyncio.wait_for(page.evaluate(js, arg), timeout=timeout)
    except Exception as exc:
        print(f"  cf-solver: page evaluate failed ({type(exc).__name__})", flush=True)
        return None


async def _pick_widget(page) -> dict:
    """选求解目标：挂钩记录的最新 widget（可见优先）→ DOM data-sitekey → New API /api/status。"""
    state = await _eval(page, TURNSTILE_STATE_JS)
    if isinstance(state, dict):
        widgets = [w for w in (state.get("widgets") or []) if isinstance(w, dict) and w.get("sitekey")]
        if widgets:
            visible = [w for w in widgets if w.get("visible")]
            return dict((visible or widgets)[-1], source="hook")
    dom = await _eval(page, TURNSTILE_DOM_PROBE_JS)
    if isinstance(dom, dict) and dom.get("sitekey"):
        return {"sitekey": dom["sitekey"], "action": dom.get("action", ""),
                "cdata": dom.get("cdata", ""), "hasCallback": False, "source": "dom"}
    # 显式渲染的容器上没有 data-sitekey；页面上有 widget 痕迹（隐藏 input）且是
    # New API 系时，sitekey 在同源 /api/status 里。
    if isinstance(dom, dict) and dom.get("traces"):
        sitekey = await _eval(page, _STATUS_SITEKEY_JS)
        if isinstance(sitekey, str) and sitekey:
            return {"sitekey": sitekey, "action": "", "cdata": "", "hasCallback": False,
                    "source": "status"}
    return {}


async def _undeliverable_reason(page, widget) -> str:
    """买 token 之前的准入：页面得有入口把 token 送进应用，否则不解（空串 = 可解）。

    白鸽解出即计费。挂钩记录到的 widget 一定能喂：有回调走回调，没回调的把 token 记在
    widget 上（轮询 getResponse 的应用读得到，隐藏 input 也一并回填）。没记录到的只有
    隐式渲染的隐藏 input / data-callback 算入口。
    """
    if widget.get("source") == "hook":
        return ""
    if widget.get("source") == "status":
        # 显式渲染的 widget 在挂钩包到 render 之前就渲染了，回调没抓到；New API 系
        # 只认回调——隐藏 input 回填进不了应用状态，解了也白解。
        return ("turnstile widget was rendered before its callback could be captured "
                "(token has no way into the app)")
    receiver = await _eval(page, TURNSTILE_RECEIVER_JS)
    if isinstance(receiver, dict) and (receiver.get("inputs") or receiver.get("dataCallback")):
        return ""
    return "no turnstile callback/input on page to receive a token"


async def arm_turnstile_hook(page) -> bool:
    """装好 render 记录挂钩（幂等；init script 管之后的导航，当前文档立即包装一次）。

    每站流程开始、首次导航前调用。装得再晚也不会弄坏页面：挂钩只在官方 api.js 建好
    对象之后替换它的 render。
    """
    if not active():
        return False
    if page in _ARMED:
        return True
    try:
        # init script 管之后的每次导航 / 重载；当前文档紧接着 evaluate 再装一次。
        await asyncio.wait_for(page.add_init_script(TURNSTILE_HOOK_JS), timeout=5.0)
    except Exception as exc:
        print(f"  cf-solver: init script unavailable ({type(exc).__name__})", flush=True)
    installed = await _eval(page, TURNSTILE_HOOK_JS)
    if installed in ("installed", "already"):
        try:
            _ARMED.add(page)
        except TypeError:
            pass
        return True
    return False


# ── 自铸：在签到浏览器自己里铸 Turnstile token ──────────────────────────────

# 合成页：只挂 widget，不请求站点（page.route 在站点 URL 上直接 fulfill）。Turnstile 校验
# 的是 hostname（与 sitekey 绑定），路径无所谓，所以用站点 origin 的根路径。
_SELF_MINT_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>
</head><body style="margin:40px;font-family:sans-serif">
<div class="cf-turnstile" data-sitekey="__SITEKEY__"__EXTRA__></div>
</body></html>"""

# 官方 widget 把 token 回填进隐藏 input；轮询它即可。
_SELF_MINT_TOKEN_JS = """() => {
  const el = document.querySelector('[name="cf-turnstile-response"]');
  return el ? String(el.value || '') : '';
}"""

# 挑战 iframe 的位置与尺寸：normal 尺寸 300x65，checkbox 中心约在 iframe 左上角 (22, 32)。
# 新版 Turnstile 把 iframe 挂在 .cf-turnstile 的 shadow root 里：原生 querySelectorAll 查不到，
# 必须递归进开放的 shadow root（2027-01-02 实弹：原生查法永远 []，合成页明明已加载）。
_SELF_MINT_IFRAME_JS = """() => {
  const found = [];
  const walk = (root) => {
    for (const f of root.querySelectorAll('iframe')) found.push(f);
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  for (const f of found) {
    const src = f.getAttribute('src') || '';
    if (!src.includes('challenges.cloudflare.com')) continue;
    const r = f.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return {x: r.x, y: r.y, w: r.width, h: r.height};
  }
  return null;
}"""

_SELF_MINT_NO_CONTEXT = "no browser context to mint in"
_SELF_MINT_NO_DRIVER = "patchright not installed"
_SELF_MINT_NO_TAB = "mint tab not attached"
_SELF_MINT_MAX_CLICKS = 5
_SELF_MINT_CLICK_INTERVAL_S = 6.0
# 多站并发时一次只铸一个：铸币标签页要是活动页（隐藏页的 rAF 会被 Chrome 暂停），
# 两个标签页互相抢前台只会一起卡住。等待时间同样计入 charged_seconds。
_SELF_MINT_LOCK: asyncio.Lock | None = None
# 自铸专用的 patchright 连接（进程级、惰性建立）。与 runner 自己的原生 playwright 会话彼此独立：
# 原生会话附着会给每个 page / frame 发 Runtime.enable，Turnstile 交互式挑战探测得到就不渲染；
# 2027-01-02 A/B（同一 9222、必过的强制交互测试 key）：patchright 连接 15s 出 token，原生连接
# 40s 内 widget 不渲染；同进程双连接、原生会话还开着一个站点页时 patchright 照样 8s 出 token。
# 不能反过来把 runner 整体切到 patchright：它的 evaluate / init script 在 Chrome 158 上落在
# 隔离世界，Turnstile 挂钩与依赖页面全局的适配器会静默失效（见 cdp.py 顶部注释）。
_MINT_PW = None
_MINT_BROWSER = None


def _self_mint_lock() -> asyncio.Lock:
    global _SELF_MINT_LOCK
    if _SELF_MINT_LOCK is None:
        _SELF_MINT_LOCK = asyncio.Lock()
    return _SELF_MINT_LOCK


def _patchright_factory():
    try:
        from patchright.async_api import async_playwright as _patchright_pw
    except Exception:
        return None
    return _patchright_pw


def self_mint_available() -> bool:
    """自铸是否真的能跑：patchright 装了才有（自铸专用连接靠它）。"""
    return _patchright_factory() is not None


async def _mint_browser():
    """取（或建立）自铸专用的 patchright CDP 连接；连到 runner 选中的同一个 CDP 端点。

    Chrome 重启 / 连接断开后 ``is_connected()`` 为 False → 自动重连；连接失败连同驱动一起
    重置，下一次自铸重建（驱动子进程 IPC 断掉也能自愈，不会白耗熔断计数）。返回 ``None``
    表示 patchright 没装（调用方按「不可用」处理，不计入熔断）。
    """
    global _MINT_PW, _MINT_BROWSER
    factory = _patchright_factory()
    if factory is None:
        return None
    if _MINT_BROWSER is not None:
        try:
            if _MINT_BROWSER.is_connected():
                return _MINT_BROWSER
        except Exception:
            pass
        _MINT_BROWSER = None
    from checkin_runner import cdp as _cdp  # 延迟 import：避免模块加载顺序耦合
    try:
        if _MINT_PW is None:
            # async_playwright() 返回上下文管理器，.start() 在它上面（与 PlaywrightHolder 同款用法）
            _MINT_PW = await asyncio.wait_for(factory().start(), timeout=60.0)
        # 与 cdp.safe_connect 同款：多冻结标签时 Target.setAutoAttach 握手会很慢，先唤醒
        try:
            await asyncio.to_thread(_cdp.wake_suspended_cdp_tabs, _cdp.CDP_HTTP)
        except Exception:
            pass
        _MINT_BROWSER = await asyncio.wait_for(
            _MINT_PW.chromium.connect_over_cdp(_cdp.CDP_HTTP, timeout=45000), timeout=50.0,
        )
    except Exception:
        pw, _MINT_PW = _MINT_PW, None
        _MINT_BROWSER = None
        if pw is not None:
            try:
                await asyncio.wait_for(pw.stop(), timeout=10.0)
            except Exception:
                pass
        raise
    return _MINT_BROWSER


async def self_mint_shutdown() -> None:
    """批次收尾：停掉自铸专用驱动（只断本进程的 CDP 客户端，不碰浏览器）。"""
    global _MINT_PW, _MINT_BROWSER
    browser, _MINT_BROWSER = _MINT_BROWSER, None
    pw, _MINT_PW = _MINT_PW, None
    if browser is not None:
        try:
            # connect_over_cdp 得到的 browser：close() 只断开本客户端的传输，不关用户的 Chrome
            # （Playwright 契约：attached browser 的 close = disconnect）。
            await asyncio.wait_for(browser.close(), timeout=10.0)
        except Exception:
            pass
    if pw is not None:
        try:
            await asyncio.wait_for(pw.stop(), timeout=10.0)
        except Exception:
            pass


async def _open_mint_page(browser) -> tuple[Any, str]:
    """按 CDP 生命周期契约开铸币标签页：HTTP ``/json/new`` 建 target，再按 target id 附着。

    返回 ``(page, target_id)``；``target_id`` 留给收尾按 id 关闭，``page.close()`` 失败也不会
    在用户 Chrome 里留下挂在站点域名下的孤儿页。
    """
    from checkin_runner import cdp as _cdp
    tab_id = await _cdp.silent_open_tab()
    page = await _cdp.find_temp_page(browser, tab_id)
    if page is None:
        await _close_mint_tab(tab_id)
        raise RuntimeError(_SELF_MINT_NO_TAB)
    return page, tab_id


async def _close_mint_tab(tab_id: str) -> None:
    """按 target id 关闭铸币标签页（幂等、静默：已关 / 404 都算成功）。"""
    if not tab_id:
        return
    from checkin_runner import cdp as _cdp
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_cdp.http_call, "GET", f"{_cdp.CDP_HTTP}/json/close/{tab_id}", 8.0),
            timeout=10.0,
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 404:  # 404 = page.close() 已关掉，正是常态
            print(f"  ! self-mint tab {tab_id[:8]}… close via /json/close failed (HTTP {exc.code})", flush=True)
    except Exception as exc:
        print(f"  ! self-mint tab {tab_id[:8]}… close via /json/close failed ({type(exc).__name__})", flush=True)


def _html_escape(value: str) -> str:
    return (
        str(value).replace("&", "&amp;").replace('"', "&quot;")
        .replace("<", "&lt;").replace(">", "&gt;")
    )


def _admit_self_mint() -> str:
    """自铸准入：返回跳过原因，空串 = 放行。

    站点拒收熔断对自铸同样生效（同一条链喂 token，被拒说明问题在 token 之外）；付费站
    超时 / 不可达的熔断只挡付费站，不挡自铸。
    """
    if _RUN.self_breaker_reason:
        return f"self-mint breaker open ({_RUN.self_breaker_reason})"
    if _RUN.reject_breaker and _RUN.breaker_reason:
        return f"breaker open ({_RUN.breaker_reason})"
    if _RUN.self_calls >= _cfg.CF_SELF_MINT_MAX_CALLS:
        return "self-mint call budget exhausted for this run"
    return ""


async def _mint_eval(mint, js: str, timeout: float = 3.0):
    try:
        return await asyncio.wait_for(mint.evaluate(js), timeout=timeout)
    except Exception:
        return None


async def _mint_token(mint) -> str:
    """隐藏 input 里的 token（官方 widget 的回填处；DOM 跨世界共享，隔离世界也读得到）。"""
    try:
        value = await asyncio.wait_for(
            mint.input_value("[name=cf-turnstile-response]", timeout=500), timeout=3.0,
        )
        if value:
            return str(value)
    except Exception:
        pass
    return str(await _mint_eval(mint, _SELF_MINT_TOKEN_JS) or "")


async def _mint_iframe_box(mint) -> dict | None:
    """挑战 iframe 的元素盒。① Playwright 选择器（穿透开放 shadow DOM，实弹验证过的路径）
    → ② JS 递归 shadow root → ③ frame 树兜底（闭合 shadow root 也能拿到元素盒）。"""
    try:
        for frame_el in await asyncio.wait_for(mint.query_selector_all("iframe"), timeout=3.0):
            src = (await frame_el.get_attribute("src")) or ""
            if "challenges.cloudflare.com" not in src:
                continue
            rect = await asyncio.wait_for(frame_el.bounding_box(), timeout=3.0)
            if rect and rect.get("width", 0) > 0:
                return {"x": rect["x"], "y": rect["y"], "w": rect["width"], "h": rect["height"]}
    except Exception:
        pass
    box = await _mint_eval(mint, _SELF_MINT_IFRAME_JS)
    if isinstance(box, dict) and box.get("w"):
        return box
    try:
        for frame in mint.frames:
            if "challenges.cloudflare.com" not in str(getattr(frame, "url", "") or ""):
                continue
            element = await asyncio.wait_for(frame.frame_element(), timeout=3.0)
            rect = await asyncio.wait_for(element.bounding_box(), timeout=3.0)
            if rect and rect.get("width", 0) > 0:
                return {"x": rect["x"], "y": rect["y"], "w": rect["width"], "h": rect["height"]}
    except Exception:
        pass
    return None


async def _mint_click(mint, box: dict) -> None:
    """人手味地点 checkbox（与 2027-01-02 实弹验证过的 PoC 完全一致）。

    先在空白处点一下（给页面一次 user activation），再沿 ease-out 弧线分 12 步移过去、每步
    间隔 8~30ms，停顿后按下并按住 50~120ms 再松开。零间隔的 ``mouse.click(steps=)`` 实测
    5 次都打不过（同一分钟同一站 PoC 5 次就过）——Turnstile 看的就是指针事件的时序。
    """
    x = float(box["x"]) + 22 + random.uniform(-2.0, 2.0)
    y = float(box["y"]) + 32 + random.uniform(-2.0, 2.0)
    sx = x + random.uniform(80, 160)
    sy = y + random.uniform(40, 90)
    await mint.mouse.move(sx, sy)
    await mint.mouse.down()
    await mint.mouse.up()
    steps = 12
    for i in range(1, steps + 1):
        t = i / steps
        eased = 1 - (1 - t) ** 2
        cx = sx + (x - sx) * eased + 6 * (1 - abs(2 * t - 1))
        cy = sy + (y - sy) * eased
        await mint.mouse.move(cx, cy)
        await asyncio.sleep(random.uniform(0.008, 0.03))
    await asyncio.sleep(random.uniform(0.08, 0.2))
    await mint.mouse.down()
    await asyncio.sleep(random.uniform(0.05, 0.12))
    await mint.mouse.up()


async def _self_mint(
    page, url: str, sitekey: str, *, action: str = "", cdata: str = "",
) -> tuple[str, str]:
    """在自铸专用 patchright 连接的新标签页里、于站点域名的合成页上铸一枚 Turnstile token。

    与 ``page`` 无关（同一个浏览器、同一个 profile / 出口即可）。返回 ``(token, note)``：
    ``token`` 为空串表示没铸出来，``note`` 是原因（给面板备注用）。任何异常都吞成
    ``( "", reason )``——这一步失败只是「接着走付费站」，绝不把一次签到变成异常；标签页在
    ``finally`` 里按 target id 必关。
    """
    try:
        browser = await _mint_browser()
    except Exception as exc:
        return "", f"mint driver error ({type(exc).__name__}: {str(exc)[:80]})"
    if browser is None:
        return "", _SELF_MINT_NO_DRIVER
    contexts = getattr(browser, "contexts", None) or []
    if not contexts:
        return "", _SELF_MINT_NO_CONTEXT
    parts = urlsplit(url)
    target = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    extra = ""
    if action:
        extra += f' data-action="{_html_escape(action)}"'
    if cdata:
        extra += f' data-cdata="{_html_escape(cdata)}"'
    html = (
        _SELF_MINT_HTML.replace("__TITLE__", _html_escape(parts.netloc))
        .replace("__SITEKEY__", _html_escape(sitekey)).replace("__EXTRA__", extra)
    )
    budget = max(1.0, float(_cfg.CF_SELF_MINT_BUDGET_S))
    settle_s = max(0.0, float(_cfg.CF_SELF_MINT_SETTLE_S))
    started = time.monotonic()
    mint = None
    tab_id = ""
    try:
        mint, tab_id = await asyncio.wait_for(_open_mint_page(browser), timeout=30.0)
        await asyncio.wait_for(
            mint.route(target, lambda route: route.fulfill(
                status=200, content_type="text/html", body=html,
            )),
            timeout=10.0,
        )
        await asyncio.wait_for(mint.goto(target, wait_until="domcontentloaded"), timeout=45.0)
        try:
            # 隐藏标签页的 rAF 会被 Chrome 暂停，挑战流可能不前进。/json/new 开的标签页不一定
            # 是活动页，这里显式拉到前台；收尾由调用方把站点页拉回来。
            await asyncio.wait_for(mint.bring_to_front(), timeout=3.0)
        except Exception:
            pass
        # 先等控件 iframe 有尺寸，再 settle 这么久才点（内部挑战脚本要初始化，太早点会被忽略）；
        # settle 期间轮询 token——隐形 / 非交互 widget 往往在这段里自己出 token，不必等满。
        box = None
        while True:
            token = await _mint_token(mint)
            if token:
                return token, "invisible"
            box = await _mint_iframe_box(mint)
            if isinstance(box, dict) and box.get("w"):
                break
            if time.monotonic() - started >= budget * 0.7:
                return "", f"widget never rendered ({time.monotonic() - started:.0f}s)"
            await asyncio.sleep(0.5)
        settle_until = min(time.monotonic() + settle_s, started + budget)
        while time.monotonic() < settle_until:
            token = await _mint_token(mint)
            if token:
                return token, "invisible"
            await asyncio.sleep(0.5)
        clicks = 0
        last_click = 0.0
        while time.monotonic() - started < budget:
            token = await _mint_token(mint)
            if token:
                return token, f"{clicks} click{'s' if clicks != 1 else ''}"
            now = time.monotonic()
            if now - last_click >= _SELF_MINT_CLICK_INTERVAL_S and clicks < _SELF_MINT_MAX_CLICKS:
                box = await _mint_iframe_box(mint) or box
                if isinstance(box, dict) and box.get("w"):
                    await _mint_click(mint, box)
                    clicks += 1
                    last_click = now
            await asyncio.sleep(1.0)
        return "", f"no token in {budget:.0f}s ({clicks} clicks)"
    except asyncio.TimeoutError:
        return "", f"timed out after {time.monotonic() - started:.0f}s"
    except Exception as exc:
        return "", f"mint error ({type(exc).__name__}: {str(exc)[:80]})"
    finally:
        if mint is not None:
            try:
                await asyncio.wait_for(mint.close(), timeout=10.0)
            except Exception:
                pass
        # page.close() 之后 target 已不在，这里对 404 静默；page.close() 失败时它才是真正的清理
        await _close_mint_tab(tab_id)


async def solve_turnstile_sitekey(
    page,
    url: str,
    sitekey: str,
    *,
    action: str = "",
    cdata: str = "",
    stage: str = "api",
) -> tuple[str, str]:
    """为 API 型站点（无页面 widget，如 liuguang）求一枚 Turnstile token。

    顺序与 solve_page_turnstile 一致：自铸（免费、同浏览器）→ 付费站兜底。
    不经过 DOM 挂钩回填，直接返回 ``(token, note)``。
    """
    kind = "turnstile"
    if not active():
        return "", "disabled"
    state = _page_state(page)
    if state.attempts >= MAX_ATTEMPTS_PER_PAGE:
        return "", "already attempted on this page"
    clean_url = _clean_url(url)
    if not clean_url.startswith(("http://", "https://")):
        return "", f"url not http(s): {clean_url[:60]}"
    if not sitekey:
        return "", "missing sitekey"

    station_block = _admit(kind) if enabled() else "station disabled"
    if not self_mint_enabled():
        self_block = "self-mint disabled"
    elif not self_mint_available():
        self_block = "self-mint unavailable (patchright not installed)"
    else:
        self_block = _admit_self_mint()
    if station_block and self_block:
        skip = station_block if enabled() else self_block
        _note(page, f"skipped: {skip}")
        return "", f"skipped: {skip}"

    state.attempts += 1
    started = time.monotonic()
    token, data, source_note, err_detail, _retryable = await _acquire_turnstile_token(
        page,
        clean_url,
        sitekey,
        action=action,
        cdata=cdata,
        stage=stage,
        source_label="api",
        self_block=self_block,
    )
    if not token:
        return "", err_detail or source_note or "empty token"
    _RUN.solved += 1
    state.pending_verdict = True
    elapsed = time.monotonic() - started
    proxy = _cfg.CF_SOLVER_PROXY
    if data:
        detail = (
            f"turnstile[{stage}] solved in {elapsed:.1f}s via api "
            f"({data.get('_base', 'station')}, proxy={'yes' if proxy else 'node-default'})"
            + (f"; {source_note}" if source_note else "")
        )
    else:
        detail = f"turnstile[{stage}] solved in {elapsed:.1f}s via api ({source_note})"
    _note(page, detail)
    return token, detail


async def _acquire_turnstile_token(
    page,
    url: str,
    sitekey: str,
    *,
    action: str = "",
    cdata: str = "",
    stage: str = "post_click",
    source_label: str = "hook",
    self_block: str = "",
) -> tuple[str, dict[str, Any], str, str, bool]:
    """共享取 token 链：自铸（免费、同浏览器）→ 付费站兜底。

    返回 ``(token, station_data, source_note, err_detail, retryable)``。
    """
    kind = "turnstile"
    token = ""
    source_note = ""

    # ① 自铸：免费、同出口，排在付费站之前。
    if self_mint_enabled():
        if self_block:
            source_note = f"self-mint skipped: {self_block}"
            _note(page, f"turnstile[{stage}] {source_note}")
        else:
            _RUN.self_calls += 1
            print(
                f"  cf-solver: turnstile[{stage}] → self-mint (sitekey={sitekey[:8]}…, "
                f"host={urlsplit(url).netloc})",
                flush=True,
            )
            _charge_begin(page)
            try:
                async with _self_mint_lock():
                    token, mint_note = await _self_mint(page, url, sitekey, action=action, cdata=cdata)
                try:
                    await asyncio.wait_for(page.bring_to_front(), timeout=3.0)
                except Exception:
                    pass
            finally:
                _charge_end(page)
            if token:
                _RUN.self_ok += 1
                _RUN.consecutive_self_failures = 0
                source_note = f"self-mint, {mint_note}"
            else:
                source_note = f"self-mint failed: {mint_note}"
                if mint_note not in (_SELF_MINT_NO_CONTEXT, _SELF_MINT_NO_DRIVER):
                    _RUN.consecutive_self_failures += 1
                    if (_RUN.consecutive_self_failures >= _cfg.CF_SELF_MINT_BREAKER
                            and not _RUN.self_breaker_reason):
                        _RUN.self_breaker_reason = (
                            f"{_RUN.consecutive_self_failures} consecutive self-mint failures"
                        )
                        print(
                            f"  cf-solver: self-mint breaker open — {_RUN.self_breaker_reason}",
                            flush=True,
                        )
                _note(page, f"turnstile[{stage}] {source_note}")

    # ② 付费站（自铸没出 token 才走）。
    data: dict[str, Any] = {}
    proxy = _cfg.CF_SOLVER_PROXY
    if not token:
        if not enabled():
            return "", data, source_note, f"{source_note}; station disabled", True
        skip = _admit(kind)
        if skip:
            _note(page, f"skipped: {skip}")
            return "", data, source_note, f"{source_note}; skipped: {skip}", True
        _RUN.calls += 1
        print(
            f"  cf-solver: turnstile[{stage}] → station (sitekey={sitekey[:8]}…, "
            f"source={source_label}, proxy={'yes' if proxy else 'node-default'})",
            flush=True,
        )
        try:
            _charge_begin(page)
            try:
                data = await solve(
                    kind, url, sitekey=sitekey, action=action, cdata=cdata, proxy=proxy,
                )
            finally:
                _charge_end(page)
        except (CFSolverError, asyncio.TimeoutError) as exc:
            exc_kind = str(getattr(exc, "kind", "timeout") or "timeout")
            detail = f"turnstile[{stage}] failed: {exc_kind} {exc}"
            _note(page, detail)
            _record_station_failure(exc_kind, detail)
            return "", data, source_note, detail, bool(getattr(exc, "retryable", True))

        token = str(data.get("token") or "")
        if token:
            _RUN.consecutive_station_failures = 0
        elif not data:
            _record_station_failure("empty_payload", "turnstile returned empty payload")
    return token, data, source_note, "", True


async def solve_page_turnstile(page, *, stage: str) -> SolverOutcome:
    """给当前页面上最新的 Turnstile widget 求一个 token 并回调喂入应用。

    顺序：自铸（免费、同浏览器）→ 付费站。两步共用后面的回填与裁决记账。
    """
    kind = "turnstile"
    if not active():
        return SolverOutcome("skipped", kind, "disabled")
    state = _page_state(page)
    if state.attempts >= MAX_ATTEMPTS_PER_PAGE:
        return SolverOutcome("skipped", kind, "already attempted on this page")
    # 两条路都被闸挡住时不必探测页面（与只有付费站时的旧行为一致：熔断 / 配额用尽立即
    # 返回并留痕，别让调用方以为「还没试过」继续等控件渲染）。
    station_block = _admit(kind) if enabled() else "station disabled"
    if not self_mint_enabled():
        self_block = "self-mint disabled"
    elif not self_mint_available():
        self_block = "self-mint unavailable (patchright not installed)"
    else:
        self_block = _admit_self_mint()
    if station_block and self_block:
        skip = station_block if enabled() else self_block
        # 熔断 / 配额用尽要留痕：否则面板上只看到「白鸽没帮忙」，看不出是被闸挡了。
        _note(page, f"skipped: {skip}")
        return SolverOutcome("skipped", kind, skip)
    widget = await _pick_widget(page)
    if not widget:
        # 不记备注：wait_out_captcha 也管别的验证码，非 Turnstile 页面到这里是常态。
        return SolverOutcome("skipped", kind, NO_WIDGET_DETAIL)
    undeliverable = await _undeliverable_reason(page, widget)
    if undeliverable:
        _note(page, undeliverable)
        return SolverOutcome("skipped", kind, undeliverable)
    url = _clean_url(await _page_url(page))
    if not url.startswith(("http://", "https://")):
        return SolverOutcome("skipped", kind, f"page url not http(s): {url[:60]}")

    state.attempts += 1
    sitekey = str(widget["sitekey"])
    action = str(widget.get("action") or "")
    cdata = str(widget.get("cdata") or "")
    started = time.monotonic()
    token, data, source_note, err_detail, retryable = await _acquire_turnstile_token(
        page,
        url,
        sitekey,
        action=action,
        cdata=cdata,
        stage=stage,
        source_label=str(widget.get("source") or "hook"),
        self_block=self_block,
    )
    proxy = _cfg.CF_SOLVER_PROXY
    if not token:
        if "skipped:" in err_detail and "station disabled" not in err_detail:
            return SolverOutcome("skipped", kind, f"turnstile[{stage}] {err_detail}")
        if "station disabled" in err_detail:
            return SolverOutcome(
                "failed", kind, f"turnstile[{stage}] {err_detail}",
                elapsed_s=time.monotonic() - started, retryable=True,
            )
        if err_detail:
            return SolverOutcome("failed", kind, err_detail, retryable=retryable)

    # 只喂求解时选定的那个 widget（sitekey 是它的）；非挂钩来源没有 seq，走页面级回填。
    wanted = widget.get("seq") if isinstance(widget.get("seq"), int) else 0
    delivery = await _eval(page, TURNSTILE_DELIVER_JS, [token, wanted]) if token else None
    elapsed = time.monotonic() - started
    via = str((delivery or {}).get("via") or "none")
    if via == "none":
        # 拿到了 token 但页面没有任何入口接收（挂钩没赶上渲染且非隐式渲染）：
        # 这枚 token 用不上，不计入「已回填」，让调用方继续被动等待。
        detail = f"turnstile[{stage}] token obtained in {elapsed:.1f}s but page had no callback/input to receive it"
        _note(page, detail)
        return SolverOutcome("failed", kind, detail, elapsed_s=elapsed, retryable=True)
    _RUN.solved += 1
    state.pending_verdict = True
    seq = (delivery or {}).get("seq")
    state.last_seq = seq
    if data:
        # 付费站兜底成功：把自铸那一步的结果附在调用方日志里（备注里已有，这里是给 outcome.detail 的）
        detail = (
            f"turnstile[{stage}] solved in {elapsed:.1f}s via {via} "
            f"({data.get('_base', 'station')}, proxy={'yes' if proxy else 'node-default'})"
            + (f"; {source_note}" if source_note else "")
        )
    else:
        detail = f"turnstile[{stage}] solved in {elapsed:.1f}s via {via} ({source_note})"
    _note(page, detail)
    return SolverOutcome("solved", kind, detail, elapsed_s=elapsed, seq=seq, via=via)


def _settle(page, ok: bool) -> None:
    """回报站点对 token 的裁决：接受清零连败，拒收累计并可能触发熔断。"""
    state = _page_state(page)
    if not state.pending_verdict:
        return
    state.pending_verdict = False
    if ok:
        _RUN.consecutive_rejects = 0
        return
    _RUN.rejects += 1
    _RUN.consecutive_rejects += 1
    if _RUN.consecutive_rejects >= _cfg.CF_SOLVER_REJECT_BREAKER and not _RUN.breaker_reason:
        _RUN.breaker_reason = (
            f"{_RUN.consecutive_rejects} consecutive solved tokens rejected (or never confirmed) "
            "by sites — likely exit-IP mismatch: set CF_SOLVER_PROXY"
        )
        _RUN.reject_breaker = True
        print(f"  cf-solver: breaker open — {_RUN.breaker_reason}", flush=True)


async def settle_if_pending(page, *, ok: bool) -> None:
    _settle(page, ok)


async def settle_from_result(page, result) -> None:
    """站点流程收尾：喂过 token 而站点还没给出裁决时，拿最终结果定——成功才算接受。

    「验证码不再挡路」不等于站点接受：后端拒收时前端可能直接关弹窗报错。所以喂入
    之后只在拿到业务确认时记接受；流程以任何非成功结果收场都按拒收计（宁可多熔断，
    也不让出口不匹配的 token 一直烧额度）。放在 ``checkin_on_page`` 这一个出入口，
    通用流程和所有自建适配器一次覆盖。
    """
    if not _page_state(page).pending_verdict:
        return
    _settle(page, ok=str(getattr(result, "status", "") or "") in ("OK", "ALREADY"))


async def has_pending_verdict(page) -> bool:
    """喂过 token 且站点还没给出裁决（自定义流程拿它决定要不要复核落账）。"""
    return _page_state(page).pending_verdict


async def turnstile_re_rendered_after(page, seq) -> bool:
    """token 被站点拒收后前端会重挂 widget（如 New API 的 widgetKey+1）。"""
    if seq is None:
        return False
    state = await _eval(page, TURNSTILE_STATE_JS)
    if not isinstance(state, dict):
        return False
    try:
        delivered = int(seq)
    except (TypeError, ValueError):
        return False
    return any(
        isinstance(w, dict) and int(w.get("seq") or 0) > delivered
        for w in (state.get("widgets") or [])
    )


# ── cf_clearance（整页质询）─────────────────────────────────────────────────


async def solve_page_cf_clearance(page, url: str, *, stage: str = "interstitial") -> SolverOutcome:
    """给整页 Cloudflare 质询换 cf_clearance，写回页面所属 host 并对齐 UA。

    必须配 ``CF_SOLVER_PROXY``：clearance 绑定解题出口 IP，不配 proxy 解出来的
    Cookie 绑在白鸽节点出口上，本机浏览器用不了——直接跳过，不白等不白烧。
    """
    kind = "cf_clearance"
    if not enabled():
        return SolverOutcome("skipped", kind, "disabled")
    state = _page_state(page)
    if state.clearance_attempts >= 1:
        return SolverOutcome("skipped", kind, "already attempted on this page")
    if not _cfg.CF_SOLVER_PROXY:
        return SolverOutcome("skipped", kind, "no CF_SOLVER_PROXY (clearance is bound to the solving exit IP)")
    if _cfg.CF_SOLVER_PROXY.strip().lower().startswith("socks"):
        msg = "cf_clearance requires http/https proxy (socks unsupported)"
        _note(page, f"skipped: {msg}")
        return SolverOutcome("skipped", kind, msg)
    skip = _admit(kind)
    if skip:
        # 熔断 / 配额用尽要留痕：否则面板上只看到「白鸽没帮忙」，看不出是被闸挡了。
        _note(page, f"skipped: {skip}")
        return SolverOutcome("skipped", kind, skip)
    target = _clean_url(url or await _page_url(page))
    if not target.startswith(("http://", "https://")):
        return SolverOutcome("skipped", kind, f"page url not http(s): {target[:60]}")

    state.clearance_attempts += 1
    _RUN.calls += 1
    started = time.monotonic()
    print(f"  cf-solver: cf_clearance[{stage}] → station ({urlsplit(target).hostname})", flush=True)
    try:
        _charge_begin(page)
        try:
            data = await solve(kind, target, proxy=_cfg.CF_SOLVER_PROXY)
        finally:
            _charge_end(page)
    except (CFSolverError, asyncio.TimeoutError) as exc:
        exc_kind = str(getattr(exc, "kind", "timeout") or "timeout")
        detail = f"cf_clearance[{stage}] failed: {exc_kind} {exc}"
        _note(page, detail)
        _record_station_failure(exc_kind, detail)
        return SolverOutcome("failed", kind, detail, retryable=bool(getattr(exc, "retryable", True)))

    cookies = data.get("cookies") if isinstance(data.get("cookies"), dict) else {}
    value = str(data.get("cf_clearance") or cookies.get("cf_clearance") or "")
    user_agent = str(data.get("userAgent") or "")
    if not value:
        if not data:
            _record_station_failure("empty_payload", "cf_clearance returned empty payload")
        detail = f"cf_clearance[{stage}] station returned no cookie"
        _note(page, detail)
        return SolverOutcome("failed", kind, detail, retryable=True)
    _RUN.consecutive_station_failures = 0
    await _apply_clearance(page, target, value, user_agent)
    elapsed = time.monotonic() - started
    detail = f"cf_clearance[{stage}] solved in {elapsed:.1f}s ({data.get('_base', 'station')}, ua {'aligned' if user_agent else 'kept'})"
    _note(page, detail)
    return SolverOutcome("solved", kind, detail, elapsed_s=elapsed)


async def _apply_clearance(page, url: str, value: str, user_agent: str) -> None:
    """只给目标 host 写这一枚 cf_clearance；UA 与解题 UA 不一致时按 CDP 覆盖本标签页。"""
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    await page.context.add_cookies([{
        "name": "cf_clearance", "value": value, "url": origin,
        "secure": True, "httpOnly": True, "sameSite": "None",
    }])
    if not user_agent:
        return
    current = await _eval(page, "() => navigator.userAgent")
    if current == user_agent:
        return
    session = await page.context.new_cdp_session(page)
    await session.send("Network.setUserAgentOverride", {"userAgent": user_agent})
    try:
        _OVERRIDES[page] = session
    except TypeError:
        pass


async def release_page_overrides(page) -> None:
    """站点流程结束时解除本标签页的 UA 覆盖（CDP 会话一 detach 即恢复真实 UA）。"""
    try:
        session = _OVERRIDES.pop(page, None)
    except TypeError:
        return
    if session is None:
        return
    try:
        await asyncio.wait_for(session.detach(), timeout=5.0)
    except Exception:
        pass
