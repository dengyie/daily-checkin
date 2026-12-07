import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import type { SystemConfigs, SystemState } from "../types/checkin";

function fullState(overrides: Partial<SystemState> = {}): SystemState {
  return {
    day: "2026-12-08",
    csrf: "csrf-views",
    dispatch: {
      mode: "local",
      nodes: [{ name: "mac", online: true }],
    },
    tasks: [
      {
        site_id: 1,
        name: "auto-ok",
        url: "https://auto.example.com",
        provider: "newapi",
        checkin_mode: "auto",
        tags: "api",
        status: "OK",
        last_balance: 30,
        last_balance_text: "$30.00",
        last_balance_currency: "USD",
        task_reward_text: "+$1.00",
      },
      {
        site_id: 2,
        name: "suppressed-cf",
        url: "https://cf.example.com",
        provider: "browser",
        checkin_mode: "auto",
        tags: "cloudflare",
        status: "FAIL",
        site_health_status: "suppressed",
        site_health_reason: "cloudflare challenge failed",
      },
      {
        site_id: 3,
        name: "failed-auth",
        url: "https://auth.example.com",
        provider: "newapi",
        checkin_mode: "auto",
        tags: "api",
        status: "FAIL",
        last_reason: "HTTP 401 unauthorized",
      },
      {
        site_id: 4,
        name: "manual-site",
        url: "https://manual.example.com",
        provider: "browser",
        checkin_mode: "manual",
        tags: "manual",
        status: "pending",
      },
    ],
    credentials: [],
    runs: [],
    jobs: [],
    history: [
      { day: "2026-12-08", total: 3, done_count: 1, fail_count: 2, pending_count: 0 },
    ],
    ai_inspection: {
      model: "gpt-4o-mini",
      latency_ms: 520,
      prompt_tokens: 100,
      completion_tokens: 50,
      summary: "1 个站触发授权失效",
      structured_json: JSON.stringify({
        fallback_chain: ["Primary timeout"],
        inspections: [
          {
            site: "failed-auth",
            category: "auth_expired",
            confidence: 0.92,
            root_cause: "Cookie 过期",
            suggested_action: "更新凭据",
          },
        ],
      }),
    },
    ...overrides,
  };
}

const SAMPLE_CONFIGS: SystemConfigs = {
  schedule_cron_time: "08:10",
  batch_timeout_s: "2400",
  site_timeout_s: "60",
  sso_timeout_s: "30",
  cf_wait_s: "30",
  captcha_wait_s: "30",
  connect_retries: "2",
  tg_notify_enabled: "1",
  tg_bot_token: "bot:tok",
  tg_chat_id: "12345",
  tg_notify_policy: "all",
  ai_inspector_enabled: "1",
  ai_inspector_policy: "on_failure",
  ai_inspector_base_url: "https://primary.example.com/v1",
  ai_inspector_api_key: "sk-1",
  ai_inspector_model: "gpt-4o-mini",
  ai_inspector_fallback_enabled: "0",
  ai_inspector_fallback_base_url: "https://fb.example.com/v1",
  ai_inspector_fallback_api_key: "sk-fb",
  ai_inspector_fallback_model: "deepseek-chat",
  ai_auto_retry_enabled: "1",
  ai_auto_retry_max: "3",
};

describe("All Views functional coverage", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("BatchConfigView handles truthy '1'/'0', fallback list live sync, AI/TG tests & numeric validation", async () => {
    const user = userEvent.setup();
    window.location.hash = "#batch-config";
    let savedConfigs: Record<string, unknown> | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(fullState()), { status: 200 });
        }
        if (url.endsWith("/api/config")) {
          return new Response(
            JSON.stringify({ ok: true, configs: SAMPLE_CONFIGS }),
            { status: 200 },
          );
        }
        if (url.endsWith("/api/ai/test")) {
          return new Response(
            JSON.stringify({ ok: true, latency_ms: 88, sample_reply: "pong" }),
            { status: 200 },
          );
        }
        if (url.endsWith("/api/notify/test")) {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        if (url.endsWith("/api/config/update")) {
          savedConfigs = JSON.parse(String(init?.body || "{}"));
          return new Response(
            JSON.stringify({ ok: true, configs: SAMPLE_CONFIGS }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("批次调度与全局配置");

    // Switch to AI tab: "1"/"0" env strings must map to true / false accurately!
    await user.click(screen.getByRole("tab", { name: /AI 质检与容灾链路/ }));
    const retryInput = (await screen.findByLabelText("AI 自动重试上限")) as HTMLInputElement;
    expect(retryInput.min).toBe("1");

    // Initially fallback=0 -> deepseek-chat is not in fallback list
    expect(screen.queryByText("deepseek-chat")).toBeNull();

    // Toggle Fallback ON -> AgentModelFallbackList dynamically updates to show deepseek-chat!
    const switches = screen.getAllByRole("switch");
    // 0: ai_inspector_enabled ('1' -> true), 1: ai_auto_retry_enabled ('1' -> true), 2: fallback ('0' -> false)
    expect(switches[0]).toHaveAttribute("aria-checked", "true");
    expect(switches[2]).toHaveAttribute("aria-checked", "false");
    await user.click(switches[2]);
    await screen.findByText("deepseek-chat");

    // Test Primary AI connectivity
    await user.click(screen.getByRole("button", { name: /测试主用连通性/ }));
    await screen.findByText(/连通成功 \(88ms\)/);

    // Switch to TG tab & test push
    await user.click(screen.getByRole("tab", { name: /Telegram 通知/ }));
    await user.click(await screen.findByRole("button", { name: /发送 Telegram 测试消息/ }));
    await screen.findByText(/Telegram 测试通知已成功送达/);

    // Save config
    await user.click(screen.getByRole("button", { name: /保存全部配置/ }));
    await waitFor(() => expect(savedConfigs).not.toBeNull());
  });

  it("SiteManageView validates http(s) URL, strips manual tag in auto mode, and creates site", async () => {
    const user = userEvent.setup();
    window.location.hash = "#site-manage";
    let taskPayload: Record<string, unknown> | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(fullState()), { status: 200 });
        }
        if (url.endsWith("/api/tasks")) {
          taskPayload = JSON.parse(String(init?.body || "{}"));
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("新增签到站点");

    await user.type(screen.getByLabelText(/站点名称/), "new-site");
    await user.type(screen.getByLabelText(/签到入口 URL/), "https://new.example.com");
    await user.click(screen.getByRole("button", { name: "manual" }));
    await user.click(screen.getByRole("button", { name: "vip" }));
    // In auto mode, submitting strips manual tag automatically
    await user.click(screen.getByRole("button", { name: /保存并注册站点/ }));

    await waitFor(() => expect(taskPayload).not.toBeNull());
    expect(taskPayload).toMatchObject({
      name: "new-site",
      url: "https://new.example.com",
      checkin_mode: "auto",
      tags: "vip",
    });
  });

  it("HealthView clusters failure & suppression reasons and ManualView bulk-opens via ConfirmDialog", async () => {
    const user = userEvent.setup();
    window.location.hash = "#health";
    const openSpy = vi.fn();
    vi.stubGlobal("open", openSpy);

    let runPayload: Record<string, unknown> | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(fullState()), { status: 200 });
        }
        if (url.endsWith("/api/run")) {
          runPayload = JSON.parse(String(init?.body || "{}"));
          return new Response(JSON.stringify({ ok: true, job_id: 55 }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("健康状态与熔断中心");
    await screen.findByText("Cloudflare / 人机验证");
    await screen.findByText("登录态 / 凭据失效");
    await screen.findByText("cloudflare challenge failed");

    // Retry failed excludes suppressed site!
    await user.click(screen.getByRole("button", { name: /重试失败站点/ }));
    await user.click(await screen.findByRole("button", { name: /立即重试/ }));
    await waitFor(() => expect(runPayload).toEqual({ sites: ["failed-auth"] }));

    // ManualView bulk open confirm
    await user.click(screen.getAllByText("手动签到")[0]);
    await screen.findByText("手动签到专区");
    await user.click(screen.getByRole("button", { name: /一键打开待办站点/ }));
    await user.click(await screen.findByRole("button", { name: /全部打开/ }));
    expect(openSpy).toHaveBeenCalledWith(
      "https://manual.example.com",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("OverviewView shows StatCard deltaLabel subtitles & AI fallback banner and jumps cleanly", async () => {
    const user = userEvent.setup();
    window.location.hash = "#overview";

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(fullState()), { status: 200 })),
    );

    render(<App />);
    await screen.findByText("自动化签到中控总览");
    // StatCard deltaLabel subtitles must render cleanly even without numeric delta!
    expect(screen.getByText(/共 3 个自动站/)).toBeInTheDocument();
    expect(screen.getByText(/触发容灾降级/)).toBeInTheDocument();

    // Click top balance CTA -> jumps to TasksView filtered to含资产
    await user.click(screen.getByRole("button", { name: /浏览全部含资产站点/ }));
    await screen.findByText("自动签到站点池");
    expect(screen.getByText("auto-ok")).toBeInTheDocument();
  });
});
