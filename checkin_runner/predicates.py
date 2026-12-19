"""Auto-extracted Phase 1 module: checkin_runner.predicates."""
from __future__ import annotations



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


def is_agentrouter_site(site_url: str) -> bool:
    """agentrouter.org 专属站判定."""
    u = (site_url or "").lower()
    return "agentrouter.org" in u


def is_tabitoken_site(site_url: str) -> bool:
    """tabitoken.com 专属站判定."""
    u = (site_url or "").lower()
    return "tabitoken.com" in u


def is_justwoker_site(site_url: str) -> bool:
    """api.justwoker.icu 专属站判定."""
    u = (site_url or "").lower()
    return "justwoker" in u


def is_gorouter_site(site_url: str) -> bool:
    """gorouter.app 专属站判定."""
    u = (site_url or "").lower()
    return "gorouter.app" in u


def is_mzlone_site(site_url: str) -> bool:
    """mzlone.top 专属站判定."""
    u = (site_url or "").lower()
    return "mzlone.top" in u


def is_llmroutes_site(site_url: str) -> bool:
    """llmroutes.cn 专属站判定."""
    u = (site_url or "").lower()
    return "llmroutes.cn" in u


def is_ultrarouter_site(site_url: str) -> bool:
    """ultrarouter.org 专属站判定."""
    u = (site_url or "").lower()
    return "ultrarouter.org" in u


def is_ultrarouter_name(name: str) -> bool:
    """按站点任务名判定(DB/sites.yaml name 可能是 'ultrarouter' 或带后缀)."""
    n = (name or "").strip().lower()
    return n.startswith("ultrarouter")


def is_abnt_site(site_url: str) -> bool:
    """判断是否为 api.abnt.it 的签到 URL。"""
    u = (site_url or "").lower()
    return "abnt.it" in u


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


def is_mengmaai_site(site_url: str) -> bool:
    """MengMa AI mengmaai.pro 专属站判定（Sub2API 系网关，二步签到）。"""
    return "mengmaai.pro" in (site_url or "").lower()


def is_cross_site(site_url: str) -> bool:
    """newapi-checkin.keungliang.dpdns.org 专属站判定."""
    u = (site_url or "").lower()
    return "keungliang" in u or "newapi-checkin" in u


def is_darkforger_site(site_url: str) -> bool:
    """welfare.darkforger.com 专属站判定."""
    u = (site_url or "").lower()
    return "darkforger.com" in u


def is_pool_site(site_url: str) -> bool:
    """pool.983698.xyz 专属站判定."""
    u = (site_url or "").lower()
    return "pool.983698.xyz" in u or "983698.xyz" in u


def is_xiebanle_site(site_url: str) -> bool:
    """xiebanle.xyz (Image Studio) 专属站判定."""
    u = (site_url or "").lower()
    return "xiebanle.xyz" in u


def is_switched_site(site_url: str) -> bool:
    """panel.switched.cloud (Cloud Tokens 每日 Claim) 专属站判定."""
    u = (site_url or "").lower()
    return "panel.switched.cloud" in u or "switched.cloud" in u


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


def is_nailao_site(site_url: str) -> bool:
    """nailao.biz 奶酪公益站判定."""
    return "nailao.biz" in (site_url or "").lower()


def is_nailao_name(name: str) -> bool:
    """nailao 站点名称判定."""
    return "nailao" in (name or "").lower()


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


def is_91token_site(site_url: str) -> bool:
    """91token.com(91Token 工厂)站判定 — 自研拼图滑块签到专用通道."""
    u = (site_url or "").lower()
    return "91token.com" in u


def is_91token_name(name: str) -> bool:
    """91token 站点名称判定."""
    return "91token" in (name or "").lower()


def is_howtofix_site(site_url: str) -> bool:
    """howtofix.id HowToFix 站判定."""
    return "howtofix.id" in (site_url or "").lower()


def is_howtofix_name(name: str) -> bool:
    """howtofix 站点名称判定."""
    return "howtofix" in (name or "").lower()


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


def is_xmiaom_site(site_url: str) -> bool:
    """咕嘎咕嘎 (ai.xmiaom.com) 专属站判定."""
    u = (site_url or "").lower()
    return "xmiaom.com" in u


def is_xmiaom_name(name: str) -> bool:
    """咕嘎咕嘎名称判定."""
    n = (name or "").lower()
    return "咕嘎" in n or "xmiaom" in n


def is_jianzhile_site(site_url: str) -> bool:
    """简直了 (jianzhile.vip) 专属站判定."""
    u = (site_url or "").lower()
    return "jianzhile.vip" in u


def is_jianzhile_name(name: str) -> bool:
    """简直了名称判定."""
    n = (name or "").lower()
    return "简直了" in n or "jianzhile" in n


def is_glados_site(site_url: str) -> bool:
    """glados.rocks 专属站判定."""
    u = (site_url or "").lower()
    return "glados.rocks" in u or "glados.network" in u or "glados.space" in u


def is_glados_name(name: str) -> bool:
    """glados 站点名称判定."""
    return "glados" in (name or "").lower()


def is_pmcat_site(site_url: str) -> bool:
    """plan.pmcat.top 专属站判定.

    只认 plan 子域:dygyz.pmcat.top / pap.pmcat.top 是同家族但完全不同的站
    (dygyz 的 is_dygyz_site 用宽匹配 "pmcat.top"),宽匹配会把它们误路由进
    pmcat_checkin。裸域 pmcat.top 同样不认 —— 站点只在 plan 子域提供签到。
    """
    u = (site_url or "").lower()
    host = u.split("://", 1)[-1].split("/", 1)[0].split("#", 1)[0]
    return host == "plan.pmcat.top"


def is_yunzhi_site(site_url: str) -> bool:
    """云智手机(yunzhi.play.cn / yunzhi.new-gm.cn / act.new-gm.cn)站判定."""
    u = (site_url or "").lower()
    return "yunzhi.play.cn" in u or "yunzhi.new-gm.cn" in u or "act.new-gm.cn" in u


def is_yunzhi_name(name: str) -> bool:
    """yunzhi 站点名称判定."""
    n = (name or "").lower()
    return "yunzhi" in n or "云智" in n


# ===================== ilovecat (靴貓公益站 每日摸猫 + 猫咪占卜 专属流程) =====================
def is_ilovecat_site(site_url: str) -> bool:
    """靴貓公益站 (api.ilovecat520.me) 专属站判定."""
    u = (site_url or "").lower()
    return "ilovecat520.me" in u or "ilovecat" in u


def is_ilovecat_name(name: str) -> bool:
    """ilovecat 站点名称判定."""
    n = (name or "").lower()
    return "靴貓" in n or "ilovecat" in n or "摸猫" in n


def is_fengwind_site(site_url: str) -> bool:
    """api-welfalre.fengwind.com 专属站判定."""
    u = (site_url or "").lower()
    return "fengwind" in u or "api-welfalre" in u


def is_lucky_flip_site(site_url: str) -> bool:
    """lucky0625 福利小站:签到成功后再翻一张四叶草卡片."""
    u = (site_url or "").lower()
    return "lucky0625" in u or "fuli.lucky0625" in u


def is_pipiwangcom_site(site_url: str) -> bool:
    """皮皮智绘 img.pipiwangcom.com / pipiwangcom.com 专属站判定。"""
    return "pipiwangcom.com" in (site_url or "").lower()


def is_novalyte_site(site_url: str) -> bool:
    """novalyte (Huan api / api.novalyte.cn) 专属站判定。"""
    return "api.novalyte.cn" in (site_url or "").lower()


def is_amnew_site(site_url: str) -> bool:
    """amnew (api.amnew.dpdns.org) 专属站判定。

    2026-12-15 站方整体改版为 Semi Design 新前端(/chat 路径),
    签到卡迁到 /chat/settings/profile 的「福利与邀请」tab;默认
    停在「账户与安全」tab 时签到卡不可见 → 恒 no_button。
    """
    return "amnew.dpdns.org" in (site_url or "").lower()


def is_catvideo_site(site_url: str) -> bool:
    """catvideo (video.ooyyh.x10.mx) 专属站判定。

    2026-12-16 实证: 签到卡 #signInBtn 位于左侧栏「我的 · Profile」tab 内,
    首屏停在「创作 · Create」tab 时不可见 → 恒 no_button。
    """
    return "ooyyh.x10.mx" in (site_url or "").lower()


def is_leileihog_site(site_url: str) -> bool:
    """一梦五千年 fapi.leileihog.top 专属站判定。

    用户 2026-11-07 明确要求:本站登录只用用户名/密码,禁止 LinuxDO SSO。
    凡是命中本站的 SSO 路径都要让位给账密登录。
    """
    return "leileihog.top" in (site_url or "").lower()



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
