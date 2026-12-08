import { describe, expect, it } from "vitest";
import {
  buildCredentialPayload,
  categorizeSite,
  classifyFailureBucket,
  computeTaskStats,
  filterAndSortAutoTasks,
  filterManualTasks,
  getRewardBadgeText,
  inferToastType,
  isDoneTask,
  isFailedTask,
  isManualTask,
  isPendingTask,
  isSafeHttpUrl,
  isSuppressedTask,
  isTruthyConfig,
  normalizeTagsForMode,
  parseAiInspection,
  parseEvidence,
  resolveEffectiveNodeFilter,
} from "../lib/tasks";
import type { TaskRow } from "../types/checkin";

describe("domain task rules", () => {
  it("classifies manual vs auto tasks consistently", () => {
    expect(isManualTask({ checkin_mode: "manual", tags: "" })).toBe(true);
    expect(isManualTask({ checkin_mode: "auto", tags: "manual,vip" })).toBe(
      false,
    );
    expect(isManualTask({ checkin_mode: undefined, tags: "ai,manual" })).toBe(
      true,
    );
  });

  it("pending counts and list filter exclude suppressed sites identically", () => {
    const tasks: TaskRow[] = [
      { name: "site-pending", status: "pending" },
      {
        name: "site-suppressed",
        status: "pending",
        site_health_status: "suppressed",
      },
      { name: "site-done", status: "OK" },
      { name: "site-failed", status: "FAIL" },
    ];

    expect(isPendingTask(tasks[0])).toBe(true);
    expect(isPendingTask(tasks[1])).toBe(false);
    expect(isSuppressedTask(tasks[1])).toBe(true);
    expect(isDoneTask(tasks[2])).toBe(true);
    expect(isFailedTask(tasks[3])).toBe(true);

    const stats = computeTaskStats(tasks);
    expect(stats.counts.pending).toBe(1);
    expect(stats.counts.suppressed).toBe(1);

    const filteredPending = filterAndSortAutoTasks(tasks, {
      statusFilter: "pending",
      nodeFilter: "all",
      search: "",
      sort: "import_desc",
    });
    expect(filteredPending.map((t) => t.name)).toEqual(["site-pending"]);
  });

  it("aggregates multi-currency balances and sorts balance_desc / balance_asc", () => {
    const tasks: TaskRow[] = [
      {
        name: "usd-high",
        status: "OK",
        last_balance: 25.5,
        last_balance_text: "$25.50",
        last_balance_currency: "USD",
        task_reward_text: "+$0.50",
      },
      {
        name: "cny-mid",
        status: "pending",
        last_balance: 100,
        last_balance_text: "¥100.00",
        last_balance_currency: "CNY",
        last_reward_text: "+¥1.00",
      },
      {
        name: "pts-low",
        status: "ALREADY",
        last_balance: 400,
        last_balance_text: "400 积分",
        last_balance_currency: "POINTS",
      },
    ];

    const stats = computeTaskStats(tasks);
    expect(stats.totalUsd).toBeCloseTo(25.5);
    expect(stats.totalCny).toBeCloseTo(100);
    expect(stats.totalPoints).toBeCloseTo(400);
    expect(stats.counts.withBalance).toBe(3);

    // Reward badge only shown when done
    expect(getRewardBadgeText(tasks[0])).toBe("+$0.50");
    expect(getRewardBadgeText(tasks[1])).toBe("");

    const desc = filterAndSortAutoTasks(tasks, {
      statusFilter: "balance",
      nodeFilter: "all",
      search: "",
      sort: "balance_desc",
    });
    expect(desc.map((t) => t.name)).toEqual(["pts-low", "cny-mid", "usd-high"]);
  });

  it("strips manual tag when checkin_mode switches to auto", () => {
    expect(normalizeTagsForMode(["manual", "vip", "ai"], "auto")).toBe("vip,ai");
    expect(normalizeTagsForMode("manual,forum", "manual")).toBe("manual,forum");
  });

  it("serializes JSON secret and defaults label when credential kind is password", () => {
    const payload = buildCredentialPayload({
      site: "demo",
      kind: "password",
      account: "alice@example.com",
      secret: "s3cr3t",
    });
    expect(payload.label).toBe("alice@example.com");
    expect(JSON.parse(payload.secret)).toEqual({
      account: "alice@example.com",
      password: "s3cr3t",
    });
  });

  it("self-heals stale node filter back to all", () => {
    expect(
      resolveEffectiveNodeFilter("win-old", {
        mode: "remote",
        nodes: [{ name: "mac", online: true }],
      }),
    ).toBe("all");
    expect(
      resolveEffectiveNodeFilter("mac", {
        mode: "remote",
        nodes: [{ name: "mac", online: true }],
      }),
    ).toBe("mac");
  });

  it("uses dispatch.default_node fallback identically and avoids prefix collisions (win vs win-x)", () => {
    const dispatch = {
      mode: "remote" as const,
      default_node: "win",
      nodes: [
        { name: "win", online: true },
        { name: "win-x", online: true },
      ],
    };
    const tasks: TaskRow[] = [
      { name: "implicit-default", status: "pending" },
      { name: "explicit-win-x", status: "pending", node: "win-x" },
    ];

    const stats = computeTaskStats(tasks, dispatch);
    const winSummary = stats.nodeSummaries.find((s) => s.name === "win");
    const winXSummary = stats.nodeSummaries.find((s) => s.name === "win-x");
    expect(winSummary?.pending).toBe(1);
    expect(winXSummary?.pending).toBe(1);

    const filteredWin = filterAndSortAutoTasks(tasks, {
      statusFilter: "all",
      nodeFilter: "win",
      search: "",
      sort: "import_desc",
      dispatch,
    });
    expect(filteredWin.map((t) => t.name)).toEqual(["implicit-default"]);
  });

  it("handles boolean config normalization, safe URL checks, evidence/AI parsing, and failure buckets", () => {
    expect(isTruthyConfig("1", false)).toBe(true);
    expect(isTruthyConfig("yes", false)).toBe(true);
    expect(isTruthyConfig("0", true)).toBe(false);
    expect(isTruthyConfig("off", true)).toBe(false);
    expect(isTruthyConfig("", true)).toBe(true);

    expect(isSafeHttpUrl("https://example.com")).toBe(true);
    expect(isSafeHttpUrl("http://127.0.0.1:8765")).toBe(true);
    expect(isSafeHttpUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeHttpUrl("data:text/html,hi")).toBe(false);

    expect(categorizeSite({ name: "s1", tags: "manual,forum", provider: "discourse" })).toBe("FORUM");
    expect(categorizeSite({ name: "s2", tags: "manual", provider: "newapi" })).toBe("newapi");

    expect(classifyFailureBucket("Cloudflare Turnstile timeout")).toBe("Cloudflare / 人机验证");
    expect(classifyFailureBucket("HTTP 401 cookie expired")).toBe("登录态 / 凭据失效");
    expect(classifyFailureBucket("dead_url connect failed")).toBe("网络 / 域名不可达");
    expect(classifyFailureBucket("button selector not found")).toBe("页面结构 / 断言变更");
    expect(classifyFailureBucket("")).toBe("其他异常");

    expect(inferToastType("站点已成功删除")).toBe("success");
    expect(inferToastType("请求失败: HTTP 500")).toBe("error");
    expect(inferToastType("正在刷新数据...")).toBe("info");

    expect(parseEvidence("{broken")).toBeNull();
    expect(parseEvidence({ action: "click", confirmation: "ok" })).toEqual({
      action: "click",
      confirmation: "ok",
    });

    const parsedAi = parseAiInspection({
      structured_json: "{invalid",
      remediation_log: JSON.stringify([{ site_name: "a", action: "retry", status: "scheduled" }]),
    });
    expect(parsedAi.structured).toEqual({});
    expect(parsedAi.remediations).toHaveLength(1);

    const manualFiltered = filterManualTasks(
      [
        { name: "m1", checkin_mode: "manual", status: "pending", url: "https://m1.test" },
        { name: "m2", checkin_mode: "manual", status: "OK", url: "https://m2.test" },
        { name: "a1", checkin_mode: "auto", status: "pending" },
      ],
      { statusFilter: "done", search: "m2" },
    );
    expect(manualFiltered.map((t) => t.name)).toEqual(["m2"]);
  });

  it("supports all sort modes including alpha, status, health, and balance_asc", () => {
    const tasks: TaskRow[] = [
      { name: "z-site", site_id: 1, status: "OK", last_balance: 5, site_health_failures: 0 },
      { name: "a-site", site_id: 2, status: "pending", last_balance: 50, site_health_failures: 1 },
      {
        name: "m-site",
        site_id: 3,
        status: "FAIL",
        site_health_status: "suppressed",
        site_health_failures: 5,
      },
    ];
    expect(
      filterAndSortAutoTasks(tasks, {
        statusFilter: "all",
        nodeFilter: "all",
        search: "",
        sort: "alpha_asc",
      }).map((t) => t.name),
    ).toEqual(["a-site", "m-site", "z-site"]);

    expect(
      filterAndSortAutoTasks(tasks, {
        statusFilter: "all",
        nodeFilter: "all",
        search: "",
        sort: "health",
      }).map((t) => t.name),
    ).toEqual(["m-site", "a-site", "z-site"]);

    expect(
      filterAndSortAutoTasks(tasks, {
        statusFilter: "all",
        nodeFilter: "all",
        search: "",
        sort: "status",
      }).map((t) => t.name),
    ).toEqual(["a-site", "m-site", "z-site"]);

    expect(
      filterAndSortAutoTasks(tasks, {
        statusFilter: "all",
        nodeFilter: "all",
        search: "",
        sort: "balance_asc",
      }).map((t) => t.name),
    ).toEqual(["z-site", "a-site", "m-site"]);
  });

  it("keeps manual pending badge count in parity with filterManualTasks", () => {
    const tasks: TaskRow[] = [
      { name: "m-pending", checkin_mode: "manual", status: "pending" },
      {
        name: "m-suppressed",
        checkin_mode: "manual",
        status: "pending",
        site_health_status: "suppressed",
      },
      { name: "m-done", checkin_mode: "manual", status: "done" },
      { name: "auto-1", checkin_mode: "auto", status: "pending" },
    ];
    const stats = computeTaskStats(tasks);
    const pendingList = filterManualTasks(tasks, {
      statusFilter: "pending",
      search: "",
    });
    expect(stats.manualCounts.all).toBe(3);
    expect(stats.manualCounts.done).toBe(1);
    expect(stats.manualCounts.pending).toBe(pendingList.length);
    expect(stats.manualCounts.pending).toBe(2);
  });
});
