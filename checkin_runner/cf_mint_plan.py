"""自铸计划的线上契约层（mint-plan v1）：白名单校验 / 钳位 + 本地模板渲染。

纯函数：不做 I/O、不碰浏览器、不读运行态。``cf_solver`` 从打码站取回 plan 后先交给这里的
``validate_plan``，通过才拿去开铸币标签页；站不可达时用 cf_solver 的内置默认 plan（形状相同）。

信任边界（设计单 C6）：Turnstile 合成页以**签到站的 origin** 在用户真实 Chrome 里运行，能读该站
的 cookie / localStorage，线上内容不能裸信——这里就是那道闸。站端
``slidex/service/mint_plan.py`` 有同一组规则并先钳位一遍；两仓各留一份 golden vectors 互相对账
（``tests/fixtures/slidex_mint_plan_vectors.json``，字节级相同），改任意一头都要同步另一头和 vectors。

种类（``kind``）：turnstile = 页面内 widget 铸 token（合成页）；cf_clearance = 整页 Cloudflare
质询（runner 真加载质询 URL 等 cookie，不用合成页 / 模板）。
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import config as _cfg

# 契约版本：runner 只认这一个值，其余一律当「不认识」整体回落内置默认。
MINT_PLAN_VERSION = 1
MINT_KIND_TURNSTILE = "turnstile"
MINT_KIND_CF_CLEARANCE = "cf_clearance"
ORDER_SELF = "self_mint"
ORDER_STATION = "station"
MAX_HTML_BYTES = 64 * 1024

# 白名单（与站端 mint_plan.py 同一组规则）。\Z 结尾：Python 的 $ 还能吃掉一个尾随换行
# （"abc\n" 也 match），白名单字段不许带换行。
PLAN_SITEKEY_RE = re.compile(r"^[0-9A-Za-z_-]{10,64}\Z")
PLAN_ACTION_RE = re.compile(r"^[A-Za-z0-9_-]{0,64}\Z")
PLAN_PRINTABLE_RE = re.compile(r"^[\x20-\x7E]{0,241}\Z")
PLAN_LANGUAGE_RE = re.compile(r"^(auto|[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2})\Z")
PLAN_WIDGET_DEFAULTS: dict[str, Any] = {
    "size": "normal", "theme": "auto", "language": "auto", "appearance": "always",
    "execution": "render", "retry": "auto", "retryInterval": 8000,
}
PLAN_WIDGET_ENUMS: dict[str, tuple[str, ...]] = {
    "size": ("normal", "compact", "flexible"), "theme": ("light", "dark", "auto"),
    "appearance": ("always", "execute", "interaction-only"),
    "execution": ("render", "execute"), "retry": ("auto", "never"),
}
PLAN_TEMPLATES = ("implicit", "explicit")
PLAN_EXEC_RANGES: dict[str, tuple[float, float]] = {
    "budget_s": (5.0, 120.0), "settle_s": (0.0, 30.0), "click_interval_s": (2.0, 20.0),
    "max_clicks": (0.0, 8.0), "render_wait_frac": (0.3, 0.9),
}

# 本地模板 implicit：= 线上化之前的合成页（已实弹验证）。非默认 widget 项以 data-* 追加到
# __EXTRA__；默认值一个字符都不多——默认 plan 下渲染结果与旧版逐字节相同。
SELF_MINT_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>
</head><body style="margin:40px;font-family:sans-serif">
<div class="cf-turnstile" data-sitekey="__SITEKEY__"__EXTRA__></div>
</body></html>"""

SELF_MINT_HTML_EXPLICIT = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit" async></script>
</head><body style="margin:40px;font-family:sans-serif">
<div id="mint"></div>
<script>
  window.__mintToken = '';
  function __mintRender() {
    if (!window.turnstile || typeof window.turnstile.render !== 'function') {
      setTimeout(__mintRender, 50); return;
    }
    window.turnstile.render(document.getElementById('mint'), __OPTIONS__);
  }
  __mintRender();
</script>
</body></html>"""

# explicit 模板把 token 同时经 callback 写到 window.__mintToken（隐藏 input 也照常有）。
SELF_MINT_EXPLICIT_TOKEN_JS = "() => String(window.__mintToken || '')"


def _utf8_len(text: str) -> int | None:
    """UTF-8 字节数；含孤立代理项（JSON 里的 ``\\ud800``）编不出来 → None，调用方按非法处理。"""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def html_escape(value: Any) -> str:
    return (
        str(value).replace("&", "&amp;").replace('"', "&quot;")
        .replace("<", "&lt;").replace(">", "&gt;")
    )


def _fill(template: str, fields: dict[str, str]) -> str:
    """单趟占位符替换：正则一次扫描，替换文本不再扫描——插值里若混进
    ``__PLACEHOLDER__`` 字样（比如标题带了站名）也不会被二趟展开。"""
    pattern = re.compile("|".join(re.escape(k) for k in fields))
    return pattern.sub(lambda m: fields[m.group(0)], template)


def origin_root(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/", "", ""))


def same_origin(url_a: str, url_b: str) -> bool:
    """同 scheme + host + 端口：Turnstile 只校验 hostname，但合成页在该 origin 下运行、
    能读该 origin 的存储，所以按 origin 严核（C6）。``url_a``（合成页地址）另要求不带
    userinfo——站端本来就会剥掉，带着就是异常输入。

    这条同时挡住解析差异：Chrome 按 WHATWG 把 authority 里的 ``\\`` 当终结符，Python 的
    ``urlsplit`` 不会，``https://evil.example\\@site.example`` 两边看到的 host 不同——但任何
    这类构造都得带 ``@``，而 ``@`` 在这里一律拒绝。
    """
    try:
        a, b = urlsplit(url_a), urlsplit(url_b)
        a_port, b_port = a.port, b.port
    except ValueError:
        return False
    if "@" in a.netloc:
        return False

    def _port(scheme: str, port: int | None) -> int | None:
        return port or {"http": 80, "https": 443}.get((scheme or "").lower())

    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and _port(a.scheme, a_port) == _port(b.scheme, b_port)
    )


def plan_num(value: Any, lo: float, hi: float, *, integer: bool = False) -> float | int | None:
    """数值钳位；非数 / NaN / 超出 float 范围 → None（调用方按校验失败处理）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # JSON 里的超大整数：不让一个坏字段炸出自铸
        return None
    if number != number:
        return None
    number = min(max(number, lo), hi)
    return int(round(number)) if integer else float(number)


def validate_plan(plan: Any, url: str, kind: str = MINT_KIND_TURNSTILE) -> dict[str, Any] | None:
    """白名单校验 + 钳位线上 plan，返回与内置默认同形的 dict；任一项不合法 → None。

    严格项（不合法即整体回落）：``version`` 必须等于 1、sitekey / action / cData / pageData
    规则、枚举、language、``mint_url`` 与站点 URL 同 origin、``order`` 是两元素排列、
    ``enabled`` 是布尔。宽容项：未知 ``template`` → implicit；``exec.*`` 与 ``retryInterval``
    越界钳位（非数 → 整体回落）；``ttl_s`` 非法 → 默认。原始 ``html`` 只在
    ``CF_SELF_MINT_ALLOW_RAW_HTML`` 打开时保留，否则丢弃（结构化字段照用）。

    ``kind=cf_clearance``：sitekey 可空（整页质询没有 widget key）、忽略 template / html，
    且 ``mint_url`` 一律改成调用方给的那个 URL——质询只在那个路径上触发，不能让线上 plan
    把铸币标签页带到别处。
    """
    is_clearance = kind == MINT_KIND_CF_CLEARANCE
    # 不用 != 直接比：True == 1，version 塞个布尔就混过来了。白名单字段连 bool 都不收。
    if (not isinstance(plan, dict) or isinstance(plan.get("version"), bool)
            or plan.get("version") != MINT_PLAN_VERSION):
        return None
    widget, plan_exec = plan.get("widget"), plan.get("exec")
    if not isinstance(widget, dict) or not isinstance(plan_exec, dict):
        return None
    enabled = plan.get("enabled", True)
    if not isinstance(enabled, bool):
        return None
    sitekey = widget.get("sitekey")
    if not isinstance(sitekey, str) or not (sitekey == "" and is_clearance or PLAN_SITEKEY_RE.match(sitekey)):
        return None
    mint_url = plan.get("mint_url")
    if not isinstance(mint_url, str) or not same_origin(mint_url, url):
        return None
    if is_clearance:
        mint_url = url
    action = widget.get("action", "")
    if not isinstance(action, str) or not PLAN_ACTION_RE.match(action):
        return None
    clean_widget: dict[str, Any] = {"sitekey": sitekey, "action": action}
    for key in ("cData", "pageData"):
        value = widget.get(key, "")
        if not isinstance(value, str) or not PLAN_PRINTABLE_RE.match(value):
            return None
        clean_widget[key] = value
    for key, options in PLAN_WIDGET_ENUMS.items():
        value = widget.get(key, PLAN_WIDGET_DEFAULTS[key])
        if value not in options:
            return None
        clean_widget[key] = value
    language = widget.get("language", "auto")
    if not isinstance(language, str) or not PLAN_LANGUAGE_RE.match(language):
        return None
    clean_widget["language"] = language
    retry_interval = plan_num(widget.get("retryInterval", 8000), 1000.0, 60000.0, integer=True)
    if retry_interval is None:
        return None
    clean_widget["retryInterval"] = retry_interval

    clean_exec: dict[str, Any] = {}
    for key, (lo, hi) in PLAN_EXEC_RANGES.items():
        value = plan_num(plan_exec.get(key), lo, hi, integer=key == "max_clicks")
        if value is None:
            return None
        clean_exec[key] = value

    order = plan.get("order")
    if (not isinstance(order, list) or len(order) != 2
            or any(not isinstance(step, str) for step in order)
            or set(order) != {ORDER_SELF, ORDER_STATION}):
        return None
    template = plan.get("template", "implicit")
    if template not in PLAN_TEMPLATES:
        template = "implicit"
    ttl = plan_num(plan.get("ttl_s", 3600.0), 0.0, 86400.0)
    html = plan.get("html")
    html_len = _utf8_len(html) if isinstance(html, str) else None
    if is_clearance or not _cfg.CF_SELF_MINT_ALLOW_RAW_HTML or not html_len or html_len > MAX_HTML_BYTES:
        html = None
    clean: dict[str, Any] = {
        "version": MINT_PLAN_VERSION, "kind": kind, "enabled": enabled, "mint_url": mint_url,
        "template": template, "widget": clean_widget, "exec": clean_exec,
        "order": list(order), "ttl_s": float(ttl if ttl is not None else 3600.0),
        "source": "remote",
    }
    if html is not None:
        clean["html"] = html
    return clean


def render_mint_html(plan: dict[str, Any], url: str) -> str:
    """按 plan 渲染合成页：原始 html（仅在双开关下已由校验保留）或本地模板。

    所有插值都经 HTML / JS 转义——plan 里的字符串来自线上，不能裸拼。
    """
    html = plan.get("html")
    if isinstance(html, str) and html:
        return html
    widget, template = plan["widget"], plan.get("template", "implicit")
    parts = urlsplit(url)
    title = html_escape(parts.netloc)
    sitekey = html_escape(widget["sitekey"])
    if template == "explicit":
        options: dict[str, Any] = {"sitekey": widget["sitekey"]}
        for key in ("action", "cData", "pageData"):
            if widget.get(key):
                options[key] = widget[key]
        for key in ("size", "theme", "language", "appearance", "execution", "retry", "retryInterval"):
            value = widget.get(key, PLAN_WIDGET_DEFAULTS[key])
            if value != PLAN_WIDGET_DEFAULTS[key]:
                options[key] = value
        # 嵌进 <script>：把 "<" 转成 \u003c，杜绝 "</script>" 逃逸；callback 落到 window.__mintToken。
        options_js = json.dumps(options, ensure_ascii=True).replace("<", "\\u003c")
        return _fill(SELF_MINT_HTML_EXPLICIT, {"__TITLE__": title, "__OPTIONS__": options_js})
    # implicit：data-* 只在非默认时出现（默认 plan 与线上化之前的合成页逐字节相同）。
    extra = ""
    if widget.get("action"):
        extra += f' data-action="{html_escape(widget["action"])}"'
    if widget.get("cData"):
        extra += f' data-cdata="{html_escape(widget["cData"])}"'
    if widget.get("pageData"):
        extra += f' data-pagedata="{html_escape(widget["pageData"])}"'
    for key, attr in (("size", "data-size"), ("theme", "data-theme"), ("language", "data-language"),
                      ("appearance", "data-appearance"), ("execution", "data-execution"),
                      ("retry", "data-retry"), ("retryInterval", "data-retry-interval")):
        value = widget.get(key, PLAN_WIDGET_DEFAULTS[key])
        if value != PLAN_WIDGET_DEFAULTS[key]:
            extra += f' {attr}="{html_escape(value)}"'
    return _fill(SELF_MINT_HTML, {
        "__TITLE__": title, "__SITEKEY__": sitekey, "__EXTRA__": extra,
    })
