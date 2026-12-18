"""Auto-extracted Phase 1 module: checkin_runner.catalog."""
from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from checkin_runner.config import (
    PMCAT_CTA_SELECTORS,
    PMCAT_DONE_SELECTORS,
)
from checkin_runner.models import (
    SiteAdapter,
    _A,
    _B,
    _N,
)
from checkin_runner.predicates import (
    is_agentrouter_site,
    is_arkengine_site,
    is_bohe_site,
    is_chatflows_name,
    is_chatflows_site,
    is_dygyz_name,
    is_dygyz_site,
    is_gorouter_site,
    is_huaweicloud_name,
    is_huaweicloud_site,
    is_ilovecat_name,
    is_ilovecat_site,
    is_jianzhile_name,
    is_jianzhile_site,
    is_justwoker_site,
    is_liuguang_name,
    is_liuguang_site,
    is_mzlone_site,
    is_nexa_site,
    is_sub2api_name,
    is_sub2api_site,
    is_tabitoken_site,
    is_ultrarouter_site,
    is_xmiaom_name,
    is_xmiaom_site,
)
from checkin_runner.builtin_catalog import (
    _BUILTIN_SITE_ADAPTERS,
)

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
            login_prep = entry.get("login_prep_selectors", base.login_prep_selectors)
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
                login_prep_selectors=list(login_prep or []),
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
    return _finalize_yaml_adapter_common(
        entry, name, url, kind, signs, already, rr, site_timeout
    )


def _build_yaml_kind_adapter(
    entry: dict,
    name: str,
    url: str,
    kind: str,
    signs: list[str] | None,
    already: list[str] | None,
    rr: int,
    site_timeout: float,
) -> SiteAdapter:
    """Instantiate a SiteAdapter for one explicit non-inherit sites.yaml entry."""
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
            # 2026-12-15:透传 yaml site_timeout_s(滑块墙日 slidex 求解耗时长,
            # 之前漏传导致 env 60s 批次默认在求解中途掐死站点)。
            site_timeout_s=site_timeout,
        )
    if kind == "birdman_quest":
        # birdman.us.ci 2026-12-14 签到搬 /quest/ 鸟人游乐场:Turnstile 解锁
        # form#checkin,专属流程按 kind 分发(同 agentrouter/tabitoken 先例)。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", False)),
            kind="birdman_quest",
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
            site_timeout_s=site_timeout,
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
    if kind == "receler":
        # studio.receler.com 专用 receler_checkin 流程:签到藏在顶栏「积分 N」
        # 点击后的「积分与账号中心」弹层内(同 xiebanle 骨架)。kind 必须透传,
        # 否则落 browser 默认扫首页 no_button。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            kind="receler",
        )
    if kind == "tianji":
        # api.tianji.cc.cd/games/ 专用 tianji_checkin 流程:主签 #gCheckin +
        # 二次签到 #gMemStart「灵韵记忆翻牌」。kind 必须透传,否则落 browser 只点主签。
        return _B(
            name, url,
            signs=list(signs) if signs is not None else None,
            already=list(already) if already is not None else None,
            ready_rounds=rr,
            prefer_catalog_url=bool(entry.get("prefer_catalog_url", True)),
            kind="tianji",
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
        login_prep_selectors=list(entry.get("login_prep_selectors") or []),
    )


def _finalize_yaml_adapter_common(
    entry: dict,
    name: str,
    url: str,
    kind: str,
    signs: list[str] | None,
    already: list[str] | None,
    rr: int,
    site_timeout: float,
) -> SiteAdapter:
    """Forward common optional overrides consistently across all adapter kinds."""
    adapter = _build_yaml_kind_adapter(
        entry, name, url, kind, signs, already, rr, site_timeout
    )
    overrides: dict[str, object] = {}
    if site_timeout > 0 and adapter.site_timeout_s <= 0.0:
        overrides["site_timeout_s"] = site_timeout
    login_url = str(entry.get("login_url", "") or "").strip()
    if login_url and not adapter.login_url:
        overrides["login_url"] = login_url
    return replace(adapter, **overrides) if overrides else adapter


def load_sites_from_yaml(path: Path | None = None) -> list[SiteAdapter]:
    """Load the site catalog from sites.yaml.

    Falls back to the built-in hardcoded list when the file is missing,
    PyYAML is not installed, or parsing fails — keeping production safe.
    """
    yaml_path = Path(
        path
        or os.environ.get(
            "DAILY_CHECKIN_SITES_YAML",
            str(Path(__file__).resolve().parents[1] / "sites.yaml"),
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



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
