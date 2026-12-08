import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  apiRequest,
  registerAuthHandlers,
  resolveApiBase,
  setClientCsrf,
  setStoredPassword,
  trackDispatchJob,
} from "../api/client";

describe("api client", () => {
  beforeEach(() => {
    setStoredPassword("secret-pass");
    setClientCsrf("csrf-token-1");
  });

  afterEach(() => {
    setStoredPassword("");
    setClientCsrf("");
  });

  it("resolves API base URLs across mangoqwq, example, and localhost", () => {
    expect(
      resolveApiBase({
        hostname: "check.mangoqwq.com",
        protocol: "https:",
        port: "",
      }),
    ).toBe("https://check-api.mangoqwq.com");

    expect(
      resolveApiBase({
        hostname: "check.mangoqwq.com",
        protocol: "http:",
        port: "8080",
      }),
    ).toBe("http://check.mangoqwq.com:8765");

    expect(
      resolveApiBase({
        hostname: "127.0.0.1",
        protocol: "http:",
        port: "5173",
      }),
    ).toBe("http://127.0.0.1:8765");
  });

  it("sends auth & CSRF headers and retries once on 403 csrf error", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: "csrf" }), { status: 403 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ ok: true }), { status: 200 }),
      );
    vi.stubGlobal("fetch", fetchMock);

    registerAuthHandlers({
      onRefreshCsrf: async () => "csrf-token-2",
    });

    const res = await apiRequest<{ ok: boolean }>("/api/tasks/complete", {
      method: "POST",
      body: { name: "demo", day: "2026-12-07" },
    });

    expect(res.ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstHeaders = fetchMock.mock.calls[0][1].headers as Record<
      string,
      string
    >;
    const secondHeaders = fetchMock.mock.calls[1][1].headers as Record<
      string,
      string
    >;
    expect(firstHeaders["X-DailyCheckin-Password"]).toBe("secret-pass");
    expect(firstHeaders["X-CSRF-Token"]).toBe("csrf-token-1");
    expect(secondHeaders["X-CSRF-Token"]).toBe("csrf-token-2");
  });

  it("triggers auth lock on 401 and friendly rate-limit text on 429", async () => {
    const onAuthLocked = vi.fn();
    registerAuthHandlers({ onAuthLocked });

    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(
          new Response(JSON.stringify({ error: "unauthorized" }), {
            status: 401,
          }),
        )
        .mockResolvedValueOnce(
          new Response(JSON.stringify({ error: "rate_limited" }), {
            status: 429,
          }),
        ),
    );

    await expect(apiRequest("/api/state", { method: "GET" })).rejects.toThrow(
      ApiError,
    );
    expect(onAuthLocked).toHaveBeenCalledTimes(1);

    await expect(apiRequest("/api/state", { method: "GET" })).rejects.toThrow(
      "尝试次数过多，请稍后再试",
    );
  });

  it("handles check.example.com, window.API_BASE override, AbortError timeouts, network errors, and 403 non-csrf", async () => {
    expect(
      resolveApiBase({
        hostname: "check.example.com",
        protocol: "https:",
        port: "",
      }),
    ).toBe("https://check-api.example.com");
    expect(resolveApiBase(undefined, "http://custom.local:9999")).toBe(
      "http://custom.local:9999",
    );

    const abortErr = new Error("Aborted");
    abortErr.name = "AbortError";
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockRejectedValueOnce(abortErr)
        .mockRejectedValueOnce(new Error("ECONNREFUSED"))
        .mockResolvedValueOnce(new Response("bad gateway", { status: 502 }))
        .mockResolvedValueOnce(
          new Response(JSON.stringify({ error: "forbidden" }), { status: 403 }),
        ),
    );

    await expect(apiRequest("/api/state", { method: "GET" })).rejects.toThrow(
      "请求超时，请检查后端连接",
    );
    await expect(apiRequest("/api/state", { method: "GET" })).rejects.toThrow(
      "ECONNREFUSED",
    );
    await expect(apiRequest("/api/state", { method: "GET" })).rejects.toThrow(
      "HTTP 502",
    );
    await expect(apiRequest("/api/run", { method: "POST", body: {} })).rejects.toThrow(
      "forbidden",
    );
  });

  it("tracks dispatch jobs to terminal state and handles timeout cleanly", async () => {
    let polls = 0;
    const settled = await trackDispatchJob(
      77,
      async () => {
        polls += 1;
        return {
          day: "2026-12-08",
          tasks: [],
          credentials: [],
          runs: [],
          history: [],
          jobs: [
            {
              id: 77,
              kind: "update_config",
              status: polls >= 2 ? "done" : "running",
            },
          ],
        };
      },
      5000,
    );
    expect(settled?.status).toBe("done");

    const missing = await trackDispatchJob(undefined, async () => null, 100);
    expect(missing).toBeNull();
  });

  it("ignores stale 401 after unlock, preserves retried 403 csrf business errors, and honors shouldStop", async () => {
    const onAuthLocked = vi.fn();
    registerAuthHandlers({
      onAuthLocked,
      onRefreshCsrf: async () => "fresh-csrf",
    });

    let resolveStaleReq!: (res: Response) => void;
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveStaleReq = resolve;
          }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: "csrf" }), { status: 403 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: "upstream_boom" }), { status: 500 }),
      );
    vi.stubGlobal("fetch", fetchMock);

    const staleReq = apiRequest("/api/state", { method: "GET" });
    setStoredPassword("unlocked-new-pass");
    resolveStaleReq(
      new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 }),
    );
    await expect(staleReq).rejects.toThrow(ApiError);
    expect(onAuthLocked).not.toHaveBeenCalled();

    // Retried POST fails with 500 from upstream; must rethrow "upstream_boom" (not "HTTP 403")
    await expect(
      apiRequest("/api/sites/update", { method: "POST", body: { name: "x" } }),
    ).rejects.toThrow("upstream_boom");

    let polls = 0;
    const stopped = await trackDispatchJob(
      88,
      async () => {
        polls += 1;
        return null;
      },
      5000,
      { shouldStop: () => true },
    );
    expect(stopped).toBeNull();
    expect(polls).toBe(0);
  });
});
