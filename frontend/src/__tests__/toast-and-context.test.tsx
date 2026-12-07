import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import ToastStack from "../components/ui/ToastStack";
import { getStoredPassword, setStoredPassword } from "../api/client";
import type { SystemState } from "../types/checkin";

function baseState(overrides: Partial<SystemState> = {}): SystemState {
  return {
    day: "2026-12-08",
    csrf: "csrf-live-1",
    dispatch: {
      mode: "remote",
      authority: "single_db",
      default_node: "mac",
      nodes: [{ name: "mac", online: true }],
    },
    tasks: [
      { name: "site-one", status: "pending", node: "mac" },
    ],
    credentials: [],
    runs: [],
    jobs: [],
    history: [],
    ...overrides,
  };
}

describe("ToastStack countdown & AppContext lifecycle/races", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    window.location.hash = "#overview";
  });

  afterEach(() => {
    vi.useRealTimers();
    setStoredPassword("");
  });

  it("pauses on hover and resumes smoothly without jumping progress bar back to 100%", async () => {
    const onDismiss = vi.fn();
    render(
      <ToastStack
        toasts={[{ id: "t1", message: "正在提交", type: "info" }]}
        duration={2000}
        onDismiss={onDismiss}
      />,
    );

    const toastEl = screen.getByRole("alert");
    const bar = toastEl.querySelector("span[aria-hidden='true']") as HTMLElement;
    expect(bar).not.toBeNull();
    expect(bar.style.width).toBe("100%");

    // Advance 1000ms (halfway): bar should be ~50%
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    const midWidth = parseFloat(bar.style.width);
    expect(midWidth).toBeLessThanOrEqual(55);
    expect(midWidth).toBeGreaterThanOrEqual(40);

    // Hover pauses timer
    fireEvent.mouseEnter(toastEl);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(onDismiss).not.toHaveBeenCalled();

    // Un-hover resumes countdown from remaining (~50%) instead of resetting to 100%
    fireEvent.mouseLeave(toastEl);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    const resumedWidth = parseFloat(bar.style.width);
    expect(resumedWidth).toBeLessThan(midWidth);

    // Remaining ~1000ms completes auto-dismiss
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(onDismiss).toHaveBeenCalledWith("t1");
  });

  it("keeps polling with backoff across 2+ consecutive API errors and recovers", async () => {
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        calls += 1;
        if (calls <= 3) {
          throw new Error("network blip");
        }
        return new Response(JSON.stringify(baseState()), { status: 200 });
      }),
    );

    render(<App />);

    // Initial attempt (#1 fail)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(calls).toBe(1);

    // 10s later -> attempt #2 fails (previously polling died permanently here!)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(calls).toBe(2);

    // 20s later -> attempt #3 fails
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20000);
    });
    expect(calls).toBe(3);

    // 30s later -> attempt #4 succeeds and unlocks/renders dashboard
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(calls).toBe(4);
    expect(screen.getByText("自动化签到中控总览")).toBeInTheDocument();
  });

  it("lockSession clears state/password/Ctrl+K and discards in-flight poll 200 responses", async () => {
    setStoredPassword("top-secret");

    let resolveSecondPoll!: (resp: Response) => void;
    let pollCount = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        pollCount += 1;
        if (pollCount === 1) {
          return Promise.resolve(
            new Response(JSON.stringify(baseState()), { status: 200 }),
          );
        }
        return new Promise<Response>((resolve) => {
          resolveSecondPoll = resolve;
        });
      }),
    );

    render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText("自动化签到中控总览")).toBeInTheDocument();

    // Trigger background poll #2 (in-flight)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(12000);
    });
    expect(pollCount).toBe(2);

    // Lock session while poll #2 is in-flight
    fireEvent.click(screen.getByRole("button", { name: /锁定控制台/ }));
    expect(getStoredPassword()).toBe("");
    expect(screen.getByText("Daily Check-in 中控台")).toBeInTheDocument();

    // Resolve stale in-flight poll #2 -> MUST NOT unlock session!
    await act(async () => {
      resolveSecondPoll(
        new Response(JSON.stringify(baseState()), { status: 200 }),
      );
      await Promise.resolve();
    });
    expect(screen.getByText("Daily Check-in 中控台")).toBeInTheDocument();

    // Ctrl+K while locked must not open CommandPalette
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(
      screen.queryByPlaceholderText(/搜索站点名称、视图或快捷命令/),
    ).toBeNull();
  });

  it("prevents double-click duplicate POSTs on toggleComplete and runSites, and ignores empty remote jobs", async () => {
    let resolveToggle!: (r: Response) => void;
    let togglePosts = 0;
    let runPosts = 0;
    const state = baseState();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/state")) {
          return new Response(JSON.stringify(state), { status: 200 });
        }
        if (url.endsWith("/api/tasks/complete")) {
          togglePosts += 1;
          return await new Promise<Response>((res) => {
            resolveToggle = res;
          });
        }
        if (url.endsWith("/api/run")) {
          runPosts += 1;
          return new Response(
            JSON.stringify({ ok: true, mode: "remote", jobs: [] }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    render(<App />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    fireEvent.click(screen.getAllByText("自动签到")[0]);

    const toggleBtn = screen.getByRole("button", { name: /标记完成/ });
    fireEvent.click(toggleBtn);
    fireEvent.click(toggleBtn);
    expect(togglePosts).toBe(1);

    await act(async () => {
      resolveToggle(
        new Response(
          JSON.stringify({
            ok: true,
            site: "site-one",
            day: "2026-12-08",
            status: "done",
            action: "mark_done",
            propagated: true,
          }),
          { status: 200 },
        ),
      );
      await Promise.resolve();
    });

    const runBtn = screen.getByRole("button", { name: /^执行$/ });
    await act(async () => {
      fireEvent.click(runBtn);
      await Promise.resolve();
    });
    expect(runPosts).toBe(1);
    expect(screen.getByText("当前没有可调度的待办站点")).toBeInTheDocument();
  });
});
