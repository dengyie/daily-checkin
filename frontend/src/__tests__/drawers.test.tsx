import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import type { SystemState } from "../types/checkin";

function makeDrawerState(extra: Partial<SystemState> = {}): SystemState {
  return {
    day: "2026-12-08",
    csrf: "csrf-drawer",
    dispatch: {
      mode: "local",
      nodes: [{ name: "mac", online: true }],
    },
    tasks: [
      {
        site_id: 1,
        name: "site-a",
        url: "https://a.example.com",
        provider: "newapi",
        checkin_mode: "auto",
        tags: "api,vip",
        status: "FAIL",
        last_balance: 12.5,
        last_balance_text: "$12.50",
        last_balance_currency: "USD",
        site_health_status: "suppressed",
        site_health_reason: "cloudflare_turnstile_blocked",
        site_health_failures: 4,
      },
      {
        site_id: 2,
        name: "site-b",
        url: "https://b.example.com",
        provider: "auto",
        checkin_mode: "auto",
        tags: "forum",
        status: "pending",
      },
    ],
    credentials: [],
    runs: [
      {
        id: 700,
        day: "2026-12-08",
        source: "cron",
        started_at: "2026-12-08 08:10:00",
        exit_code: 1,
        items: [
          {
            site_name: "site-a",
            status: "OK",
            provider: "newapi",
            latency_ms: 320,
            evidence_json: JSON.stringify({
              identity: { user: "alice" },
              pre_state: "pending",
              action: "POST /api/user/checkin",
              transition: "pending -> done",
              post_state: { balance: "$12.50" },
              confirmation: { matched: "签到成功" },
              projection_status: "projected",
              attribution: "newapi_http",
            }),
          },
          {
            site_name: "site-b",
            status: "FAIL",
            provider: "auto",
            latency_ms: 910,
            reason: "",
            evidence_json: "{malformed-json",
          },
        ],
      },
    ],
    jobs: [],
    history: [
      { day: "2026-12-08", total: 2, done_count: 1, fail_count: 1, pending_count: 0 },
    ],
    ...extra,
  };
}

describe("SiteDetailDrawer & EvidenceDrawer contracts", () => {
  beforeEach(() => {
    localStorage.clear();
    window.location.hash = "#tasks";
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("preserves active tab & unsaved form edits across background polls and resets credentials on site switch", async () => {
    const user = userEvent.setup();
    const state = makeDrawerState();
    let fetchCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          fetchCount += 1;
          // Return fresh cloned state object every poll
          return new Response(JSON.stringify(makeDrawerState()), { status: 200 });
        }
        if (url.includes("/api/sites/balance/history")) {
          return new Response(
            JSON.stringify({
              history: [
                { day: "2026-12-08", amount: 12.5, raw_text: "$12.50", currency: "USD", source: "api" },
              ],
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("site-a");

    // Open Site A drawer, edit URL, then switch to 凭据绑定 and type a secret
    await user.click(screen.getByText("site-a"));
    const urlInput = (await screen.findByLabelText(/入口网址/)) as HTMLInputElement;
    await user.clear(urlInput);
    await user.type(urlInput, "https://edited.example.com");

    // Click Refresh in header -> background state poll returns a new task object reference
    await user.click(screen.getByRole("button", { name: /^刷新$/ }));
    await waitFor(() => expect(fetchCount).toBeGreaterThanOrEqual(2));

    // Tab MUST remain config and edited URL MUST NOT be wiped by poll!
    expect((screen.getByLabelText(/入口网址/) as HTMLInputElement).value).toBe(
      "https://edited.example.com",
    );

    // Switch to 凭据绑定 tab and enter a secret for site-a
    await user.click(screen.getByRole("tab", { name: /凭据绑定/ }));
    const secretInput = (await screen.findByLabelText(/Token 密钥/)) as HTMLInputElement;
    await user.type(secretInput, "site-a-secret-123");

    // Switch to 健康诊断 -> verifies site_health_reason fallback renders
    await user.click(screen.getByRole("tab", { name: /健康诊断/ }));
    expect((await screen.findAllByText("cloudflare_turnstile_blocked")).length).toBeGreaterThanOrEqual(2);

    // Close Site A drawer and open Site B -> Site A secret MUST NOT leak to Site B!
    await user.keyboard("{Escape}");
    await user.click(screen.getByText("site-b"));
    await user.click(await screen.findByRole("tab", { name: /凭据绑定/ }));
    const secretB = (await screen.findByLabelText(/Token 密钥/)) as HTMLInputElement;
    expect(secretB.value).toBe("");
  });

  it("keeps custom balance display text empty by default so numeric adjustment updates cleanly without stale raw_text", async () => {
    const user = userEvent.setup();
    let balanceBody: Record<string, unknown> | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(makeDrawerState()), { status: 200 });
        }
        if (url.includes("/api/sites/balance/history")) {
          return new Response(JSON.stringify({ history: [] }), { status: 200 });
        }
        if (url.endsWith("/api/sites/balance")) {
          balanceBody = JSON.parse(String(init?.body || "{}"));
          return new Response(
            JSON.stringify({ ok: true, balance: { raw_text: "$25.00" } }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await user.click(await screen.findByText("site-a"));
    await user.click(await screen.findByRole("tab", { name: /资产流水/ }));

    const amtInput = (await screen.findByLabelText(/资产数值/)) as HTMLInputElement;
    const rawInput = (await screen.findByLabelText(/展示文案/)) as HTMLInputElement;
    expect(rawInput.value).toBe("");
    expect(rawInput.placeholder).toBe("$12.50");

    await user.clear(amtInput);
    await user.type(amtInput, "25");
    await user.click(screen.getByRole("button", { name: /保存资产调整/ }));

    await waitFor(() => expect(balanceBody).not.toBeNull());
    expect(balanceBody).toMatchObject({
      name: "site-a",
      amount: "25",
      currency: "USD",
      raw_text: "",
    });
  });

  it("renders real backend EvidenceV1 timeline and shows danger banner on FAIL with empty reason", async () => {
    const user = userEvent.setup();
    window.location.hash = "#history";

    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(makeDrawerState()), { status: 200 })),
    );

    render(<App />);
    await screen.findByText("历史走势与批次账本");

    // Item 0 (site-a OK): opens EvidenceDrawer with real backend EvidenceV1 keys
    const viewButtons = await screen.findAllByRole("button", { name: "查看证据" });
    await user.click(viewButtons[0]);

    await screen.findByText(/账号身份识别/);
    await screen.findByText(/结果断言/);

    // Close and open Item 1 (site-b FAIL with empty reason & malformed JSON)
    await user.keyboard("{Escape}");
    await user.click(viewButtons[1]);

    // Switch to 确认断言 -> MUST render FAIL danger banner, NEVER green 签到断言通过
    await user.click(await screen.findByRole("tab", { name: /确认断言/ }));
    await screen.findByText(/异常 \/ 失败原因（状态：FAIL）/);
    await screen.findByText("未记录具体失败原因");
    expect(screen.queryByText(/签到断言通过/)).toBeNull();
  });

  it("respects Escape precedence (EvidenceDrawer before SiteDetailDrawer) and shows FAIL fallback in run history", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(makeDrawerState()), { status: 200 })),
    );

    render(<App />);
    await user.click(await screen.findByText("site-b"));
    await user.click(await screen.findByRole("tab", { name: /运行历史/ }));

    await screen.findByText(/状态: FAIL/);
    await user.click(await screen.findByRole("button", { name: /证据/ }));
    await screen.findByText(/执行证据详情|批次 #700 · site-b/);

    // First Escape closes only EvidenceDrawer; SiteDetailDrawer stays open
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("tab", { name: /动作流水/ })).toBeNull();
    });
    expect(screen.getByRole("tab", { name: /运行历史/ })).toBeTruthy();

    // Second Escape closes SiteDetailDrawer
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("tab", { name: /运行历史/ })).toBeNull();
    });
  });
});
