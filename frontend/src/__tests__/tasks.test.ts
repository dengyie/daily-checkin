import { describe, expect, it } from "vitest";
import {
  buildCredentialPayload,
  computeTaskStats,
  filterAndSortAutoTasks,
  getRewardBadgeText,
  isDoneTask,
  isFailedTask,
  isManualTask,
  isPendingTask,
  isSuppressedTask,
  normalizeTagsForMode,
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
});
