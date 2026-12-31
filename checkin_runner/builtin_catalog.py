"""Auto-extracted Phase 1 module: checkin_runner.builtin_catalog."""
from __future__ import annotations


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
    _N("huan", "https://ai.huan666.de/profile"),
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
    # receler (Receler Studio / studio.receler.com): 2026-12-14 接入。自研
    # Next.js SPA(LinuxDO 登录),非 New API。签到藏在顶栏「积分 N」点击后的
    # 「积分与账号中心」弹层:未签「立即签到领 +20 积分」→ POST
    # /api/nova/studio/checkin (+20/天);已签「今日已签到」disabled=True。
    # 首签实证 2026-12-14 +20 (300→320, streak 1)。专用两步点击流程见
    # receler_checkin(同 xiebanle 骨架,弹层标题/按钮文案不同)。
    _B(
        "receler",
        "https://studio.receler.com/",
        signs=['button:has-text("立即签到")'],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
        ],
        kind="receler",
        prefer_catalog_url=True,
    ),
    # catvideo (CatVideo / video.ooyyh.x10.mx): 2026-12-15 接入。自研 AI 视频
    # 生成站(非 New API),LinuxDO OAuth。签到 = 首页 #signInBtn「🎲 签到
    # (1~50)」→ POST /api/sign-in;已签翻「✅ 已签到」disabled=True。游客页
    # 按钮不渲染(authenticated 后才填文案),已签判定锚 disabled 态。通用
    # browser 通道(CTA 在首页)。
    _B(
        "catvideo",
        "https://video.ooyyh.x10.mx/",
        signs=['#signInBtn:not([disabled])', 'button:has-text("签到")'],
        already=[
            '#signInBtn[disabled]',
            'text=今日已签到',
        ],
        kind="browser",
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
    # 2026-12-13 补 login_prep_selectors: 账密兜底(12-05 登记账密)从未真正
    # 触发——登录页默认停在「验证码登录」tab,密码框不可见,探测必 NO_BUTTON
    # (12-01/02/04/13 auth_required 全是这个根因)。先点「密码登录」tab 再探测。
    # 2026-12-18 改版: /membership 默认停在「会员套餐」tab,真实 .checkin-card /
    # button.ck-go「今日签到 +10 鱼币」收在「签到与加购」tab(URL 带 #checkin 直达)。
    _B(
        "minekuai",
        "https://minekuai.cn/membership#checkin",
        signs=[
            'button.ck-go:has-text("签到"):not(:has-text("已签到")):not([disabled]):not([aria-disabled="true"])',
            'button:has-text("今日签到"):not(:disabled):not([aria-disabled="true"])',
        ],
        already=[
            'button.ck-go:has-text("今日已签到")',
            'text=今天已签到',
        ],
        prefer_catalog_url=True,
        ready_rounds=20,
        kind="browser",
        login_prep_selectors=['button:text-is("密码登录")'],
        # 2026-12-29 sites.yaml 补显式 login_url 后同步内置目录（消除 catalog drift）
        login_url="https://minekuai.cn/login",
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
    _N("DGB公益站", "https://freeapi.dgbmc.top/profile"),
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
        # 2026-12-14 与 yaml 对齐(sites.yaml:601):安全验证弹窗 3 次重试 + 确认
        # 轮询超出批次默认 60s,回落路径同享 150s 预算,消 catalog 漂移。
        site_timeout_s=150,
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
    # site_timeout_s=480 对齐 yaml(消漂移):滑块墙日 slidex slider_cdp 求解耗时长
    # (客户端封顶 180s/次 > 站端 170s 硬预算;最坏两轮求解 380s+)。
    _B(
        "agentrouter",
        "https://agentrouter.org/",
        signs=['button:has-text("签到")', 'button:has-text("今日签到")', 'button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签', 'text=已经签到'],
        kind="agentrouter",
        site_timeout_s=480,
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
        signs=['button:has-text("立即签到")'],
        already=['text=今日已签到', 'text=签到成功', 'text=今日已签', 'text=已签到'],
        prefer_catalog_url=True,
        kind="mzlone",
    ),
    _N("cngov", "https://cngov.cc.cd/profile"),
    _N("快跑", "https://kuaipao.ai/console/personal"),
    _N("amnew", "https://api.amnew.dpdns.org/chat/settings/profile", prefer_catalog_url=True),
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
            '#checkinBtn:not([disabled])',
            'button[data-act="checkin"]:not([disabled])',
            '#mpCheckinBtn:not([disabled])',
            'button:has-text("立即签到")',
            'button:has-text("今日签到")',
        ],
        already=[
            '#checkinBtn[disabled]:has-text("今日已签到")',
            'button[data-act="checkin"][disabled]:has-text("已签到")',
            'text=今日已签到',
            'text=签到成功',
            'text=今日已签',
            'button:has-text("已签到")',
        ],
        # LinuxDO-OAuth 站：/app/ 控制台真按钮是 #checkinBtn[data-act="checkin"]；
        # 2026-12-17 改版后的未登录落地页 showcase 卡片含「独立签到」字样，禁用宽泛
        # button:has-text("签到") 避免未登录态误中落地页卡片而跳过 SSO。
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
    # azurekiln(newapi.azurekiln.com, AzureKilnAPI):标准 New API 默认前端,
    # LinuxDO OAuth 站(checkin_enabled=true/linuxdo_oauth=true),通用接法。
    # 2026-12-03 迁移: 签到卡 /profile → /wallet(/profile 只剩设置,CDP 取证)。
    # 2026-12-14 迁移域名: 站方 OAuth 回调/会话切到 .com(.cn 每次必 302
    # /sign-in,session cookie 落 .com),详见 sites.yaml 同日注释。
    _N("azurekiln", "https://newapi.azurekiln.com/wallet", prefer_catalog_url=True),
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
    # 先跑 PoW 再落账。2026-12-15 站方改版:入口迁 /quota「每日签到」卡,
    # 按钮实测为 button.btn(无 btn-primary)。保留在 builtin,避免 sites.yaml
    # 读不到时静默丢站。
    _B(
        "pigeonw-cf",
        "https://cloudflare.pigeonw.com/quota",
        signs=['button:has-text("签到领取")'],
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
    # birdman(birdman.us.ci / 社会你鸟人)—— 2026-11-27 接入,2026-12-07 迁移
    # birdman.ipv64.de → birdman.us.ci;2026-12-14 站方公告(03:45)签到搬独立
    # SPA「鸟人游乐场」https://birdman.us.ci/quest/ BIRD PLAY:签到 = Turnstile
    # token 解锁 form#checkin(随机 $1~$5,与小游戏共用待领取池),登录走
    # 「用公益站账号登录」复用公益站会话。专属 birdman_quest_checkin 按 kind 分发。
    # 2026-12-14 对齐 yaml(消 catalog 漂移):yaml 不带 signs → 通用默认扫描器。
    # d6cf50d 实弹:已签日 SPA 直接把 #checkin 卡从 DOM 拿掉,专用 '#checkin button'
    # 必 no_button;通用扫描器 + 已签文案轮询更稳。
    _B(
        "birdman", "https://birdman.us.ci/quest/",
        kind="birdman_quest",
        prefer_catalog_url=True,
    ),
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
    # api456(可萌中转站, api456.me)—— 2026-12-01 接入,mac 节点(2026-12-18 补登
    # 账密并指定 /sign-in 登录路由)。New API 变体(refresh-token 流:Bearer 由
    # 页面自取,UI 点击无需感知;全 OAuth 关闭仅账密+Turnstile 登录),签到入口
    # /profile「立即签到」。通用 newapi_profile。
    _N("api456", "https://api456.me/profile", prefer_catalog_url=True, login_url="https://api456.me/sign-in"),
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
    # ximupowers(ximu公益站 / ai.ximupowers.tech)—— 2026-12-09 接入,mac 节点。
    # 标准 New API(checkin_enabled=true, linuxdo_oauth=true, quota_per_unit=500000),
    # 签到入口 /profile「立即签到」。通用 newapi_profile(同 birdman/gy 先例)。
    _N("ximupowers", "https://ai.ximupowers.tech/profile", prefer_catalog_url=True),
    # anytoken(Anytoken / anytoken.us.ci)—— 2026-12-10 接入,mac 节点。
    # 标准 New API(rc.52, checkin_enabled=true, linuxdo_oauth=true,
    # turnstile_check=true 仅登录侧, quota_per_unit=500000),签到入口
    # /profile「立即签到」。通用 newapi_profile(同 birdman/ximupowers 先例)。
    _N("anytoken", "https://anytoken.us.ci/profile", prefer_catalog_url=True),
    # opsuse(七月公益 / opsuse.me)—— 2026-12-11 接入,mac 节点。
    # 标准 New API(checkin_enabled=true, linuxdo_oauth=true, turnstile_check=false,
    # quota_per_unit=500000),签到入口 /profile「立即签到」。
    # 通用 newapi_profile(同 birdman/ximupowers/anytoken 先例)。
    _N("opsuse", "https://opsuse.me/profile", prefer_catalog_url=True),
    # novalyte(Huan api / api.novalyte.cn)—— 2026-12-12 接入,mac 节点。
    # Sub2API 系自研网关变体(/api/status 404 非 New API,无 operations-ui
    # iframe,与 sub2api.0api.me 不同构):/custom/checkin.js 右下角浮窗
    # .s2c-check,未签「每日签到 ¥0.5–¥2」→ 已签「今日已签到」(disabled)。
    # 底层 GET /api/checkin/status + POST /api/checkin(409 ALREADY 幂等)要
    # Bearer(localStorage.auth_token)→ 禁 signin_api,纯 UI 通道页面自取
    # token(同 apifuli/apikey.casa 先例)。
    _B(
        "novalyte",
        "https://api.novalyte.cn/dashboard",
        signs=[
            'button:has-text("每日签到")',
            '.s2c-check:not([disabled])',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
        ],
        prefer_catalog_url=True,
    ),
    # lblb(天使API / api1.lblb.eu)—— 2026-12-13 接入,mac 节点(2026-12-18 补登
    # 账密并指定 /sign-in 登录入口)。标准 New API rc.52(checkin_enabled=true,
    # quota_per_unit=500000, turnstile_check=false):全 OAuth 关闭仅账密登录,
    # 通用 newapi_profile 零新代码,签到入口 /profile「立即签到」。
    _N("lblb", "https://api1.lblb.eu/profile", prefer_catalog_url=True, login_url="https://api1.lblb.eu/sign-in"),
    # nbapi(NBAPI / nbapi.moyuhut.top)—— 2026-12-18 接入,mac 节点(9222 已登录
    # @mangoqwq)。Sub2API 网关变体(/api/status 404 非 New API,LinuxDO Connect,
    # localStorage.auth_token Bearer JWT):/checkin 按钮「立即签到」→ POST
    # /api/v1/user/daily-checkin/claim → 翻「今日已签到」(disabled) + +{reward}。
    # API 要 Bearer(同 novalyte/gogo 先例)→ 禁 signin_api,纯 UI browser 通道。
    _B(
        "nbapi",
        "https://nbapi.moyuhut.top/checkin",
        signs=[
            'button:has-text("立即签到")',
        ],
        already=[
            'button:has-text("今日已签到")',
            'text=今日已签到',
        ],
        prefer_catalog_url=True,
    ),
    # bitwiseplus(位知公益站 / free.bitwiseplus.cc)—— 2026-12-18 接入,mac 节点。
    # 标准 New API v1.0.0-rc.47(checkin_enabled=true, linuxdo_oauth=true,
    # turnstile_check=false, quota_per_unit=500000),签到入口 /profile「立即签到」。
    # 通用 newapi_profile 通道(同 opsuse/ximupowers/anytoken 先例)。
    _N("bitwiseplus", "https://free.bitwiseplus.cc/profile", prefer_catalog_url=True),
    # tianji(天机 AI / api.tianji.cc.cd)—— 2026-12-18 接入,mac 节点。
    # New API rc.52(linuxdo_oauth=true, turnstile_check=false, checkin_enabled=false):
    # 独立静态游艺签到页 /games/,含每日双签:①主签 #gCheckin「立即签到」→ POST
    # /tianji-api/checkin;②二次签到 #gMemStart「灵韵记忆翻牌」→ POST /tianji-api/
    # challenge/start → 配对 6 对符号(6 步 ≤10 步获 +1.00)→ challenge/memory。
    _B(
        "tianji",
        "https://api.tianji.cc.cd/games/",
        signs=[
            '#gCheckin:has-text("立即签到"):not(:disabled)',
            '#gMemStart:has-text("开始今日记忆挑战"):not(:disabled)',
        ],
        already=[
            '#gCheckin[disabled]:has-text("今日已签到")',
            '#gMemStart[disabled]:has-text("今日挑战已完成")',
        ],
        prefer_catalog_url=True,
        ready_rounds=15,
        kind="tianji",
    ),
]



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
