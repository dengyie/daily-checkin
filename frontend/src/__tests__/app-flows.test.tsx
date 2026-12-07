import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import type { SystemState } from "../types/checkin";

function makeMockState(overrides: Partial<SystemState> = {}): SystemState {
  return {
    schema_version: 9,
    day: "2026-12-07",
    csrf: "csrf-abc",
    dispatch: {
      mode: "remote",
      authority: "single_db",
      default_node: "mac",
      nodes: [
        { name: "mac", online: true, base_url: "http://100.64.0.1:8765" },
        { name: "win", online: false, base_url: "http://100.64.0.2:8765" },
      ],
    },
    tasks: [
      {
        site_id: 1,
        name: "alpha-api",
        url: "https://alpha.example.com",
        provider: "newapi",
        checkin_mode: "auto",
        tags: "api,vip",
        status: "pending",
        node: "mac",
        last_balance: 12.5,
        last_balance_text: "$12.50",
        last_balance_currency: "USD",
      },
      {
        site_id: 2,
        name: "beta-manual",
        url: "https://beta.example.com",
        provider: "browser",
        checkin_mode: "manual",
        tags: "manual,captcha",
        status: "pending",
        node: "win",
      },
    ],
    credentials: [
      {
        ref: "kc:alpha-api:token",
        site: "alpha-api",
        kind: "token",
        label: "main",
        updated_at: "2026-12-07 08:00:00",
      },
    ],
    runs: [
      {
        id: 42,
        day: "2026-12-07",
        source: "cron",
        started_at: "2026-12-07 08:10:00",
        exit_code: 0,
        items: [
          {
            site_name: "alpha-api",
            status: "OK",
            provider: "newapi",
            latency_ms: 420,
            evidence_json: JSON.stringify({
              trace: [{ name: "POST /api/user/checkin", status: "success", duration_ms: 180 }],
              attribution: "api_200",
            }),
          },
        ],
      },
    ],
    jobs: [
      {
        id: 101,
        kind: "run_sites",
        node: "mac",
        status: "done",
        created_at: "2026-12-07 08:10:00",
        exit_code: 0,
        message: "1/1 OK",
      },
    ],
    history: [
      { day: "2026-12-07", total: 2, done_count: 1, fail_count: 0, pending_count: 1 },
    ],
    ai_inspection: null,
    ...overrides,
  };
}

describe("frontend end-to-end UI flows", () => {
  beforeEach(() => {
    localStorage.clear();
    window.location.hash = "#overview";
  });

  it("renders AuthGate on 401 and unlocks after submitting password", async () => {
    const user = userEvent.setup();
    const state = makeMockState();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response("Unauthorized", { status: 401 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify(state), { status: 200 }),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    const pwdInput = await screen.findByPlaceholderText(
      /X-DailyCheckin-Password/i,
    );
    await user.type(pwdInput, "my-secret");
    await user.click(screen.getByRole("button", { name: /解锁控制台/ }));

    await screen.findByText("自动化签到中控总览");
    expect(localStorage.getItem("daily-checkin-password")).toBe("my-secret");
  });

  it("handles direct-write manual completion, propagation warnings, and remote run toast without Chrome 9222", async () => {
    const user = userEvent.setup();
    const state = makeMockState();

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/state")) {
        return new Response(JSON.stringify(state), { status: 200 });
      }
      if (url.endsWith("/api/tasks/complete")) {
        return new Response(
          JSON.stringify({
            ok: true,
            site: "alpha-api",
            day: "2026-12-07",
            status: "done",
            action: "mark_done",
            propagated: false,
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/api/run")) {
        expect(init?.method).toBe("POST");
        return new Response(
          JSON.stringify({
            ok: true,
            mode: "remote",
            job_id: 99,
            node: "mac",
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);
    await screen.findByText("自动化签到中控总览");

    // Navigate to 自动签到
    await user.click(screen.getAllByText("自动签到")[0]);
    await screen.findByText("alpha-api");

    // Click 标记完成 -> verify both success & propagated===false warning toast
    await user.click(screen.getByRole("button", { name: /标记完成/ }));
    await screen.findByText(/已成功标记为完成/);
    await screen.findByText(/同步到执行节点失败/);

    // Click 执行 -> verify remote dispatch toast and absence of hardcoded Chrome 9222
    await user.click(screen.getByRole("button", { name: /^执行$/ }));
    const toastText = await screen.findByText(/已直推对应节点执行/);
    expect(toastText.textContent).not.toContain("Chrome 9222");
  });

  it("renders Queue nodes with online/offline status and requires ConfirmDialog before deleting site", async () => {
    const user = userEvent.setup();
    const state = makeMockState();
    let deleteCalled = false;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(state), { status: 200 });
        }
        if (url.endsWith("/api/sites/delete")) {
          deleteCalled = true;
          return new Response(
            JSON.stringify({ ok: true, deleted_tasks: 1, propagated: true }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("自动化签到中控总览");

    // Queue view node status checks
    await user.click(screen.getAllByText("执行队列")[0]);
    expect((await screen.findAllByText(/节点 mac · 在线/)).length).toBeGreaterThan(0);
    expect((await screen.findAllByText(/节点 win · 离线/)).length).toBeGreaterThan(0);

    // Tasks view -> open detail drawer -> Danger Zone Delete -> ConfirmDialog
    await user.click(screen.getAllByText("自动签到")[0]);
    await user.click(await screen.findByText("alpha-api"));
    await user.click(
      await screen.findByRole("button", { name: /删除该签到站/ }),
    );
    expect(deleteCalled).toBe(false);

    await user.click(screen.getByRole("button", { name: /确认删除/ }));
    await waitFor(() => expect(deleteCalled).toBe(true));
    await screen.findByText(/已成功删除/);
  });

  it("toggles account row dynamically on CredentialsView and opens site via CommandPalette", async () => {
    const user = userEvent.setup();
    const state = makeMockState();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(state), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("自动化签到中控总览");

    await user.click(screen.getAllByText("凭据保险箱")[0]);
    expect(document.getElementById("cred-account-row")).toBeNull();

    await user.selectOptions(screen.getByLabelText("凭据类型"), "password");
    expect(document.getElementById("cred-account-row")).not.toBeNull();

    // Open CommandPalette with Ctrl+K and jump to alpha-api
    await user.keyboard("{Control>}k{/Control}");
    const paletteInput = await screen.findByPlaceholderText(
      /搜索站点名称、视图或快捷命令/,
    );
    await user.type(paletteInput, "alpha-api");
    await user.click(screen.getByText("alpha-api"));
    await screen.findByText("资料与配置");
  });

  it("keeps success/error result toasts sticky until dismissed after 800ms guard", async () => {
    const user = userEvent.setup();
    const state = makeMockState();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(state), { status: 200 });
        }
        if (url.endsWith("/api/tasks/complete")) {
          return new Response(
            JSON.stringify({
              ok: true,
              site: "alpha-api",
              day: "2026-12-07",
              status: "done",
              action: "mark_done",
              propagated: true,
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await screen.findByText("自动化签到中控总览");
    await user.click(screen.getAllByText("自动签到")[0]);
    await user.click(await screen.findByRole("button", { name: /标记完成/ }));

    const successToast = await screen.findByText(/已成功标记为完成/);
    // First dismiss any transient info toast cleanly so no timer ticks during waiting
    for (const btn of screen.queryAllByRole("button", { name: /Dismiss/i })) {
      if (!btn.closest("[role='alert']")?.textContent?.includes("已成功标记为完成")) {
        await user.click(btn);
      }
    }

    const alertEl = successToast.closest("[role='alert']") as HTMLElement;
    expect(alertEl).not.toBeNull();
    const dismissBtn = within(alertEl).getByRole("button", { name: /Dismiss/i });

    // Immediate misfire click within 800ms must keep the sticky toast visible
    await user.click(dismissBtn);
    expect(screen.getByText(/已成功标记为完成/)).toBeInTheDocument();

    // Wait >800ms then explicit dismiss removes the toast cleanly
    await new Promise((r) => setTimeout(r, 850));
    await user.click(dismissBtn);
    await waitFor(() =>
      expect(screen.queryByText(/已成功标记为完成/)).not.toBeInTheDocument(),
    );
  });
});
