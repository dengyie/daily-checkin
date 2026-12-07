import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  apiRequest,
  registerAuthHandlers,
  resolveApiBase,
  setClientCsrf,
  setStoredPassword,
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
});
