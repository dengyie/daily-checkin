import type {
  AiInspection,
  AiInspectionRemediation,
  AiInspectionStructured,
  DispatchInfo,
  ParsedEvidence,
  TaskRow,
  TaskSortMode,
  TaskStatusFilter,
} from "../types/checkin";

export function parseTags(tags?: string | string[] | null): string[] {
  const rawList = Array.isArray(tags)
    ? tags
    : String(tags || "").split(",");
  const seen = new Set<string>();
  const result: string[] = [];
  for (const item of rawList) {
    const clean = item.trim().toLowerCase();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      result.push(clean);
    }
  }
  return result;
}

export function isManualTask(task: Pick<TaskRow, "checkin_mode" | "tags">): boolean {
  if (task.checkin_mode === "manual") return true;
  if (task.checkin_mode === "auto") return false;
  return parseTags(task.tags).includes("manual");
}

export function isDoneTask(task: Pick<TaskRow, "status">): boolean {
  return (
    task.status === "done" ||
    task.status === "OK" ||
    task.status === "ALREADY"
  );
}

export function isFailedTask(task: Pick<TaskRow, "status">): boolean {
  return task.status === "failed" || task.status === "FAIL";
}

export function isSuppressedTask(
  task: Pick<TaskRow, "site_health_status">,
): boolean {
  return task.site_health_status === "suppressed";
}

export function isPendingTask(
  task: Pick<TaskRow, "status" | "site_health_status">,
): boolean {
  // Pending count and list filter share the exact same boundary:
  // suppressed sites never inflate pending counts.
  return !isDoneTask(task) && !isFailedTask(task) && !isSuppressedTask(task);
}

export function hasBalance(
  task: Pick<TaskRow, "last_balance" | "last_balance_text">,
): boolean {
  return (
    (task.last_balance !== null &&
      task.last_balance !== undefined &&
      !Number.isNaN(Number(task.last_balance))) ||
    Boolean(task.last_balance_text && task.last_balance_text.trim() !== "")
  );
}

export function getRewardBadgeText(task: TaskRow): string {
  if (!isDoneTask(task)) return "";
  return (task.task_reward_text || task.last_reward_text || "").trim();
}

export function isSafeHttpUrl(url?: string | null): url is string {
  if (!url) return false;
  return url.startsWith("http://") || url.startsWith("https://");
}

export function categorizeSite(task: Pick<TaskRow, "tags" | "provider" | "name">): string {
  const tags = parseTags(task.tags);
  const meaningful = tags.find((t) => t !== "manual");
  if (meaningful) return meaningful.toUpperCase();
  const provider = (task.provider || "").trim();
  if (provider && provider !== "auto") return provider;
  return "AUTO";
}

export function getAllKnownTags(tasks: TaskRow[]): string[] {
  const tagSet = new Set<string>([
    "manual",
    "captcha",
    "cloudflare",
    "turnstile",
    "2fa",
    "vip",
    "cookie",
    "token",
    "ai",
    "forum",
    "proxy",
  ]);
  for (const task of tasks) {
    for (const tag of parseTags(task.tags)) {
      tagSet.add(tag);
    }
  }
  return Array.from(tagSet);
}

export function normalizeTagsForMode(
  tags: string | string[],
  checkinMode: string,
): string {
  const list = parseTags(tags);
  const filtered =
    checkinMode === "auto"
      ? list.filter((t) => t !== "manual")
      : list;
  return filtered.join(",");
}

export function buildCredentialPayload(input: {
  site: string;
  kind: string;
  account?: string;
  secret: string;
  label?: string;
}): {
  site: string;
  kind: string;
  secret: string;
  label: string;
} {
  const site = input.site.trim();
  const kind = input.kind.trim();
  const rawSecret = input.secret.trim();
  const account = (input.account || "").trim();
  let label = (input.label || "").trim();
  let secret = rawSecret;

  if (kind === "password") {
    if (!account) {
      throw new Error("请输入账号/用户名");
    }
    secret = JSON.stringify({ account, password: rawSecret });
    if (!label) label = account;
  }

  return { site, kind, secret, label };
}

export interface NodeSummary {
  name: string;
  total: number;
  pending: number;
  done: number;
}

export interface TaskStats {
  autoTasks: TaskRow[];
  manualTasks: TaskRow[];
  totalAuto: number;
  counts: {
    all: number;
    pending: number;
    done: number;
    failed: number;
    suppressed: number;
    withBalance: number;
  };
  manualCounts: {
    all: number;
    pending: number;
    done: number;
    rate: number;
  };
  successRate: number;
  totalUsd: number;
  totalCny: number;
  totalPoints: number;
  balanceCoveragePct: number;
  withBalanceTotal: number;
  topBalanceSites: TaskRow[];
  nodeSummaries: NodeSummary[];
}

export function computeTaskStats(
  tasks: TaskRow[],
  dispatch?: DispatchInfo,
): TaskStats {
  const autoTasks = tasks.filter((t) => !isManualTask(t));
  const manualTasks = tasks.filter(isManualTask);

  const counts = {
    all: autoTasks.length,
    pending: 0,
    done: 0,
    failed: 0,
    suppressed: 0,
    withBalance: 0,
  };

  for (const task of autoTasks) {
    if (hasBalance(task)) counts.withBalance++;
    if (isSuppressedTask(task)) counts.suppressed++;
    if (isDoneTask(task)) counts.done++;
    else if (isFailedTask(task) && !isSuppressedTask(task)) counts.failed++;
    else if (isPendingTask(task)) counts.pending++;
  }

  let manualPending = 0;
  let manualDone = 0;
  for (const task of manualTasks) {
    if (isDoneTask(task)) manualDone++;
    else if (!isSuppressedTask(task)) manualPending++;
  }

  let totalUsd = 0;
  let totalCny = 0;
  let totalPoints = 0;
  let withBalanceTotal = 0;

  for (const task of tasks) {
    if (hasBalance(task)) withBalanceTotal++;
    if (task.last_balance !== null && task.last_balance !== undefined) {
      const amt = Number(task.last_balance);
      if (Number.isNaN(amt)) continue;
      const cur = (task.last_balance_currency || "").toUpperCase();
      const text = (task.last_balance_text || "").toLowerCase();
      if (
        cur === "CNY" ||
        text.includes("¥") ||
        text.includes("cny") ||
        text.includes("元")
      ) {
        totalCny += amt;
      } else if (
        cur === "POINTS" ||
        text.includes("积分") ||
        text.includes("point") ||
        text.includes("点")
      ) {
        totalPoints += amt;
      } else {
        totalUsd += amt;
      }
    }
  }

  const topBalanceSites = [...tasks]
    .filter(
      (t) =>
        t.last_balance !== null &&
        t.last_balance !== undefined &&
        !Number.isNaN(Number(t.last_balance)),
    )
    .sort((a, b) => Number(b.last_balance) - Number(a.last_balance))
    .slice(0, 6);

  const nodeSummaries: NodeSummary[] = [];
  if (dispatch?.mode === "remote" && dispatch.nodes?.length) {
    const defaultNode = dispatch.default_node || "mac";
    for (const node of dispatch.nodes) {
      if (!node.name) continue;
      const rows = autoTasks.filter(
        (t) => (t.node || defaultNode) === node.name,
      );
      nodeSummaries.push({
        name: node.name,
        total: rows.length,
        pending: rows.filter(isPendingTask).length,
        done: rows.filter(isDoneTask).length,
      });
    }
  }

  const totalAuto = autoTasks.length;
  const successRate = totalAuto ? Math.round((counts.done / totalAuto) * 100) : 0;
  const manualRate = manualTasks.length
    ? Math.round((manualDone / manualTasks.length) * 100)
    : 0;
  const balanceCoveragePct = tasks.length
    ? Math.round((withBalanceTotal / tasks.length) * 100)
    : 0;

  return {
    autoTasks,
    manualTasks,
    totalAuto,
    counts,
    manualCounts: {
      all: manualTasks.length,
      pending: manualPending,
      done: manualDone,
      rate: manualRate,
    },
    successRate,
    totalUsd,
    totalCny,
    totalPoints,
    balanceCoveragePct,
    withBalanceTotal,
    topBalanceSites,
    nodeSummaries,
  };
}

export function resolveEffectiveNodeFilter(
  currentNodeFilter: string,
  dispatch?: DispatchInfo,
): string {
  if (currentNodeFilter === "all") return "all";
  if (!dispatch || dispatch.mode !== "remote" || !dispatch.nodes?.length) {
    return "all";
  }
  const liveNames = dispatch.nodes.map((n) => n.name).filter(Boolean);
  return liveNames.includes(currentNodeFilter) ? currentNodeFilter : "all";
}

export function filterAndSortAutoTasks(
  tasks: TaskRow[],
  options: {
    statusFilter: TaskStatusFilter;
    nodeFilter: string;
    search: string;
    sort: TaskSortMode;
    dispatch?: DispatchInfo;
  },
): TaskRow[] {
  const { statusFilter, nodeFilter, search, sort, dispatch } = options;
  let list = tasks.filter((t) => !isManualTask(t));

  const effectiveNode = resolveEffectiveNodeFilter(nodeFilter, dispatch);
  if (effectiveNode !== "all" && dispatch?.mode === "remote") {
    const defaultNode = dispatch.default_node || "mac";
    list = list.filter((t) => (t.node || defaultNode) === effectiveNode);
  }

  if (statusFilter === "pending") {
    list = list.filter(isPendingTask);
  } else if (statusFilter === "done") {
    list = list.filter(isDoneTask);
  } else if (statusFilter === "failed") {
    list = list.filter((t) => isFailedTask(t) && !isSuppressedTask(t));
  } else if (statusFilter === "suppressed") {
    list = list.filter(isSuppressedTask);
  } else if (statusFilter === "balance") {
    list = list.filter(hasBalance);
  }

  const q = search.trim().toLowerCase();
  if (q) {
    list = list.filter(
      (t) =>
        (t.name && t.name.toLowerCase().includes(q)) ||
        (t.url && t.url.toLowerCase().includes(q)) ||
        (t.provider && t.provider.toLowerCase().includes(q)) ||
        categorizeSite(t).toLowerCase().includes(q) ||
        (t.last_balance_text && t.last_balance_text.toLowerCase().includes(q)) ||
        (t.last_reason && t.last_reason.toLowerCase().includes(q)),
    );
  }

  const sorted = [...list];
  sorted.sort((a, b) => {
    if (sort === "balance_desc") {
      const balA = a.last_balance != null ? Number(a.last_balance) : -Infinity;
      const balB = b.last_balance != null ? Number(b.last_balance) : -Infinity;
      if (balA !== balB) return balB - balA;
      return (a.name || "").localeCompare(b.name || "", "zh-CN", {
        numeric: true,
        sensitivity: "base",
      });
    }
    if (sort === "balance_asc") {
      const balA = a.last_balance != null ? Number(a.last_balance) : Infinity;
      const balB = b.last_balance != null ? Number(b.last_balance) : Infinity;
      if (balA !== balB) return balA - balB;
      return (a.name || "").localeCompare(b.name || "", "zh-CN", {
        numeric: true,
        sensitivity: "base",
      });
    }
    if (sort === "import_desc") {
      const timeA = a.site_created_at || "";
      const timeB = b.site_created_at || "";
      if (timeA && timeB && timeA !== timeB) return timeB.localeCompare(timeA);
      return (b.site_id || 0) - (a.site_id || 0);
    }
    if (sort === "import_asc") {
      const timeA = a.site_created_at || "";
      const timeB = b.site_created_at || "";
      if (timeA && timeB && timeA !== timeB) return timeA.localeCompare(timeB);
      return (a.site_id || 0) - (b.site_id || 0);
    }
    if (sort === "alpha_asc") {
      return (a.name || "").localeCompare(b.name || "", "zh-CN", {
        numeric: true,
        sensitivity: "base",
      });
    }
    if (sort === "alpha_desc") {
      return (b.name || "").localeCompare(a.name || "", "zh-CN", {
        numeric: true,
        sensitivity: "base",
      });
    }
    if (sort === "status") {
      const rank = (t: TaskRow) => {
        if (isPendingTask(t)) return 0;
        if (isFailedTask(t) && !isSuppressedTask(t)) return 1;
        if (isSuppressedTask(t)) return 2;
        return 3;
      };
      return rank(a) - rank(b);
    }
    if (sort === "health") {
      const suppA = isSuppressedTask(a) ? 1 : 0;
      const suppB = isSuppressedTask(b) ? 1 : 0;
      if (suppA !== suppB) return suppB - suppA;
      return (b.site_health_failures || 0) - (a.site_health_failures || 0);
    }
    return 0;
  });

  return sorted;
}

export function filterManualTasks(
  tasks: TaskRow[],
  options: { statusFilter: "all" | "pending" | "done"; search: string },
): TaskRow[] {
  let list = tasks.filter(isManualTask);
  if (options.statusFilter === "pending") {
    list = list.filter((t) => !isDoneTask(t));
  } else if (options.statusFilter === "done") {
    list = list.filter(isDoneTask);
  }

  const q = options.search.trim().toLowerCase();
  if (q) {
    list = list.filter(
      (t) =>
        (t.name && t.name.toLowerCase().includes(q)) ||
        (t.url && t.url.toLowerCase().includes(q)) ||
        (t.tags && t.tags.toLowerCase().includes(q)) ||
        (t.last_reason && t.last_reason.toLowerCase().includes(q)),
    );
  }
  return list;
}

export function parseEvidence(
  raw: string | Record<string, unknown> | null | undefined,
): ParsedEvidence | null {
  if (!raw) return null;
  if (typeof raw === "object") return raw as ParsedEvidence;
  try {
    return JSON.parse(raw) as ParsedEvidence;
  } catch {
    return null;
  }
}

export function parseAiInspection(inspection?: AiInspection | null): {
  structured: AiInspectionStructured;
  remediations: AiInspectionRemediation[];
} {
  let structured: AiInspectionStructured = {};
  if (inspection?.structured_json) {
    if (typeof inspection.structured_json === "string") {
      try {
        structured = JSON.parse(
          inspection.structured_json || "{}",
        ) as AiInspectionStructured;
      } catch {
        structured = {};
      }
    } else {
      structured = inspection.structured_json;
    }
  }

  let remediations: AiInspectionRemediation[] = [];
  if (inspection?.remediation_log) {
    if (typeof inspection.remediation_log === "string") {
      try {
        remediations = JSON.parse(
          inspection.remediation_log || "[]",
        ) as AiInspectionRemediation[];
      } catch {
        remediations = [];
      }
    } else {
      remediations = inspection.remediation_log;
    }
  }

  return { structured, remediations };
}

export function getTodayString(): string {
  const d = new Date();
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function classifyFailureBucket(reason?: string): string {
  const r = (reason || "").toLowerCase();
  if (!r) return "其他异常";
  if (r.includes("cloudflare") || r.includes("turnstile") || r.includes("waf") || r.includes("captcha")) {
    return "Cloudflare / 人机验证";
  }
  if (r.includes("auth") || r.includes("401") || r.includes("403") || r.includes("cookie") || r.includes("login")) {
    return "登录态 / 凭据失效";
  }
  if (r.includes("timeout") || r.includes("connect") || r.includes("dns") || r.includes("dead_url") || r.includes("net")) {
    return "网络 / 域名不可达";
  }
  if (r.includes("selector") || r.includes("assert") || r.includes("dom") || r.includes("button")) {
    return "页面结构 / 断言变更";
  }
  return "其他异常";
}

export function isTruthyConfig(
  val: string | boolean | undefined | null,
  defaultValue = false,
): boolean {
  if (val === undefined || val === null || val === "") return defaultValue;
  if (typeof val === "boolean") return val;
  const norm = String(val).trim().toLowerCase();
  if (norm === "true" || norm === "1" || norm === "yes" || norm === "on") {
    return true;
  }
  if (norm === "false" || norm === "0" || norm === "no" || norm === "off") {
    return false;
  }
  return defaultValue;
}

export function inferToastType(
  message: string,
  explicitType?: "success" | "error" | "warning" | "info",
): "success" | "error" | "warning" | "info" {
  if (explicitType) return explicitType;
  if (/成功|完成|已解锁|已保存|已记录|已入队/.test(message)) {
    return "success";
  }
  if (/失败|错误|请提供|未配置|HTTP/.test(message)) {
    return "error";
  }
  return "info";
}
