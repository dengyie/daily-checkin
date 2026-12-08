import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  bindCredential,
  fetchBalanceHistory,
  saveSiteBalance,
  trackDispatchJob,
  updateSite,
} from "../api/client";
import { useApp } from "../context/AppContext";
import {
  buildCredentialPayload,
  categorizeSite,
  getAllKnownTags,
  getRewardBadgeText,
  isDoneTask,
  isFailedTask,
  isManualTask,
  isSafeHttpUrl,
  isSuppressedTask,
  normalizeTagsForMode,
  parseAiInspection,
  parseTags,
} from "../lib/tasks";
import type { BalanceHistoryRow } from "../types/checkin";
import { TagsPicker } from "./TagsPicker";
import { AlertBanner } from "./ui/AlertBanner";
import { DataTable } from "./ui/DataTable";
import { EmptyState } from "./ui/EmptyState";
import { SideDrawer } from "./ui/SideDrawer";
import { Tabs, type TabItem } from "./ui/Tabs";
import { Tag } from "./ui/Tag";
import { ToggleSwitch } from "./ui/ToggleSwitch";
import { UiIcon } from "./ui/UiIcon";

const SITE_TABS: TabItem[] = [
  { id: "config", label: "资料与配置", icon: "settings" },
  { id: "credentials", label: "凭据绑定", icon: "lock" },
  { id: "balance", label: "资产流水", icon: "credit-card" },
  { id: "health", label: "健康诊断", icon: "alert-triangle" },
  { id: "history", label: "运行历史", icon: "clock" },
];

export const SiteDetailDrawer: React.FC = () => {
  const {
    state,
    siteDrawer,
    closeSiteDrawer,
    openEvidenceDrawer,
    evidenceDrawer,
    commandOpen,
    confirmOpen,
    isSessionLocked,
    refreshState,
    pushToast,
    showConfirm,
    runSites,
    toggleComplete,
    removeSite,
    removeCredential,
    busyToggleSites,
    busyRunSites,
  } = useApp();

  const task = useMemo(
    () =>
      siteDrawer
        ? (state?.tasks || []).find((t) => t.name === siteDrawer.siteName) ||
          null
        : null,
    [siteDrawer, state?.tasks],
  );

  const cred = useMemo(
    () =>
      siteDrawer
        ? (state?.credentials || []).find(
            (c) => c.site === siteDrawer.siteName,
          ) || null
        : null,
    [siteDrawer, state?.credentials],
  );

  const knownTags = useMemo(
    () => getAllKnownTags(state?.tasks || []),
    [state?.tasks],
  );

  const [tab, setTab] = useState<string>("config");
  const [checkinMode, setCheckinMode] = useState<"auto" | "manual">("auto");
  const [tagsList, setTagsList] = useState<string[]>([]);
  const [urlVal, setUrlVal] = useState("");
  const [providerVal, setProviderVal] = useState("");
  const [enabledVal, setEnabledVal] = useState(true);
  const [savingConfigSite, setSavingConfigSite] = useState<string | null>(null);

  // Credential bind state
  const [credKind, setCredKind] = useState("token");
  const [credAccount, setCredAccount] = useState("");
  const [credSecret, setCredSecret] = useState("");
  const [credLabel, setCredLabel] = useState("");
  const [savingCredSite, setSavingCredSite] = useState<string | null>(null);

  // Balance form & ledger state
  const [balAmount, setBalAmount] = useState("");
  const [balCurrency, setBalCurrency] = useState("USD");
  const [balRawText, setBalRawText] = useState("");
  const [balDay, setBalDay] = useState("");
  const [savingBalanceSite, setSavingBalanceSite] = useState<string | null>(null);

  const savingConfig = Boolean(task && savingConfigSite === task.name);
  const savingCred = Boolean(task && savingCredSite === task.name);
  const savingBalance = Boolean(task && savingBalanceSite === task.name);
  const [balHistory, setBalHistory] = useState<BalanceHistoryRow[]>([]);
  const [balLoading, setBalLoading] = useState(false);
  const [balError, setBalError] = useState("");

  // Track which drawer target was initialized so 4s/12s polls NEVER reset tab or dirty form inputs
  const initializedRef = useRef<object | null>(null);
  const activeSiteRef = useRef<string | null>(null);
  activeSiteRef.current = siteDrawer?.siteName || null;

  useEffect(() => {
    if (!siteDrawer) {
      initializedRef.current = null;
      setCredKind("token");
      setCredAccount("");
      setCredSecret("");
      setCredLabel("");
      setBalHistory([]);
      setBalError("");
      return;
    }
    if (!task) return;
    if (initializedRef.current === siteDrawer) return;
    initializedRef.current = siteDrawer;

    setTab(siteDrawer.initialTab || "config");
    const manual = isManualTask(task);
    setCheckinMode(manual ? "manual" : "auto");
    setTagsList(parseTags(task.tags));
    setUrlVal(task.url || "");
    setProviderVal(task.provider || "auto");
    setEnabledVal(task.enabled !== false && task.enabled !== 0);

    // Reset credential draft whenever opening/switching sites (prevents cross-site secret leak)
    setCredKind("token");
    setCredAccount("");
    setCredSecret("");
    setCredLabel("");

    setBalAmount(
      task.last_balance != null ? String(Number(task.last_balance)) : "",
    );
    // Keep custom display text empty by default so numeric adjustments re-format cleanly
    setBalRawText("");
    setBalDay("");
    setBalHistory([]);
    setBalError("");
    if (task.last_balance_currency) {
      setBalCurrency(task.last_balance_currency);
    } else if (task.last_balance_text) {
      const lower = task.last_balance_text.toLowerCase();
      if (lower.includes("¥") || lower.includes("cny") || lower.includes("元")) {
        setBalCurrency("CNY");
      } else if (
        lower.includes("积分") ||
        lower.includes("point") ||
        lower.includes("点")
      ) {
        setBalCurrency("POINTS");
      } else {
        setBalCurrency("USD");
      }
    } else {
      setBalCurrency("USD");
    }
  }, [siteDrawer, task]);

  useEffect(() => {
    if (!siteDrawer || tab !== "balance") return;
    const siteName = siteDrawer.siteName;
    let active = true;
    setBalLoading(true);
    setBalError("");
    fetchBalanceHistory(siteName)
      .then((res) => {
        if (!active || activeSiteRef.current !== siteName) return;
        setBalHistory(res?.history || []);
      })
      .catch((err) => {
        if (!active || activeSiteRef.current !== siteName) return;
        setBalError(err instanceof Error ? err.message : "读取历史记录失败");
      })
      .finally(() => {
        if (active && activeSiteRef.current === siteName) {
          setBalLoading(false);
        }
      });
    return () => {
      active = false;
    };
  }, [siteDrawer, tab]);

  const siteRuns = useMemo(() => {
    if (!task) return [];
    const list: Array<{
      uid: string;
      runId: number;
      day: string;
      startedAt: string;
      run: NonNullable<NonNullable<typeof state>["runs"]>[number];
      item: NonNullable<NonNullable<typeof state>["runs"][number]["items"]>[number];
    }> = [];
    for (const run of state?.runs || []) {
      (run.items || []).forEach((item, idx) => {
        if ((item.site_name || item.site) === task.name) {
          list.push({
            uid: `${run.id}-${idx}`,
            runId: run.id,
            day: run.day || "-",
            startedAt: run.started_at || "-",
            run,
            item,
          });
        }
      });
    }
    return list;
  }, [state?.runs, task]);

  const aiFinding = useMemo(() => {
    if (!task || !state?.ai_inspection) return null;
    const { structured } = parseAiInspection(state.ai_inspection);
    const all = structured.inspections || structured.sites || [];
    return (
      all.find((f) => (f.site || f.site_name) === task.name) || null
    );
  }, [state?.ai_inspection, task]);

  const done = task ? isDoneTask(task) : false;
  const failed = task ? isFailedTask(task) : false;
  const suppressed = task ? isSuppressedTask(task) : false;
  const safeUrl = isSafeHttpUrl(task?.url) ? task?.url : null;
  const toggleBusy = task ? busyToggleSites.has(task.name) : false;
  const runBusy = task ? busyRunSites.has(task.name) : false;

  const handleSaveConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!task) return;
    const siteName = task.name;

    const cleanUrl = urlVal.trim();
    if (cleanUrl && !isSafeHttpUrl(cleanUrl)) {
      pushToast("入口网址必须以 http:// 或 https:// 开头", "error");
      return;
    }

    const wasEnabled = task.enabled !== false && task.enabled !== 0;
    if (wasEnabled && !enabledVal) {
      const confirmed = await showConfirm({
        title: "停用站点确认",
        description: `停用后「${siteName}」将从今日看板与每日自动签到中隐藏，确定停用？`,
        confirmText: "确认停用",
        cancelText: "取消",
        tone: "warning",
      });
      if (!confirmed) return;
    }

    setSavingConfigSite(siteName);
    try {
      const cleanTags = normalizeTagsForMode(tagsList, checkinMode);
      const res = await updateSite({
        name: siteName,
        url: cleanUrl,
        provider: providerVal.trim() || undefined,
        checkin_mode: checkinMode,
        tags: cleanTags,
        enabled: enabledVal,
      });
      if (res.queued && res.mode === "remote") {
        pushToast(
          `已发布配置更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}）...`,
          "info",
        );
        const settled = await trackDispatchJob(
          res.job_id,
          () => refreshState(true, true),
          20000,
          { shouldStop: () => isSessionLocked() },
        );
        if (settled?.status === "done") {
          pushToast(`站点「${siteName}」配置已在节点生效`, "success");
        } else if (settled) {
          pushToast(
            `节点更新失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
            "error",
          );
        } else {
          pushToast(`作业 #${res.job_id} 仍在节点执行，配置稍后生效`, "warning");
        }
      } else {
        pushToast(
          `站点「${siteName}」配置已更新为 ${checkinMode === "manual" ? "手动签到" : "自动签到"}`,
          "success",
        );
      }
      await refreshState(true, true);
      if (!enabledVal && activeSiteRef.current === siteName) {
        closeSiteDrawer();
      }
    } catch (err) {
      pushToast(
        `更新配置失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      setSavingConfigSite((curr) => (curr === siteName ? null : curr));
    }
  };

  const handleBindCred = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!task) return;
    const siteName = task.name;
    setSavingCredSite(siteName);
    try {
      const payload = buildCredentialPayload({
        site: siteName,
        kind: credKind,
        account: credAccount,
        secret: credSecret,
        label: credLabel,
      });
      const res = await bindCredential(payload);
      if (activeSiteRef.current === siteName) {
        setCredAccount("");
        setCredSecret("");
        setCredLabel("");
      }
      await refreshState(true, true);
      if (res.queued && res.mode === "remote") {
        pushToast(
          `已发布凭据保存指令至节点 ${res.node || "mac"}（作业 #${res.job_id}）...`,
          "info",
        );
        const settled = await trackDispatchJob(
          res.job_id,
          () => refreshState(true, true),
          20000,
          { shouldStop: () => isSessionLocked() },
        );
        if (settled?.status === "done") {
          pushToast("凭据已保存到节点 Keychain", "success");
        } else if (settled) {
          pushToast(
            `节点保存凭据失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
            "error",
          );
        } else {
          pushToast(`作业 #${res.job_id} 仍在执行，凭据稍后生效`, "warning");
        }
      } else {
        pushToast("凭据已安全保存到 Keychain", "success");
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "保存凭据失败", "error");
    } finally {
      setSavingCredSite((curr) => (curr === siteName ? null : curr));
    }
  };

  const handleSaveBalance = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!task) return;
    const siteName = task.name;
    setSavingBalanceSite(siteName);
    try {
      const res = await saveSiteBalance({
        name: siteName,
        amount: balAmount,
        currency: balCurrency,
        raw_text: balRawText.trim(),
        day: balDay.trim(),
      });
      if (res.queued && res.mode === "remote") {
        pushToast(
          `已发布资产更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}）...`,
          "info",
        );
        const settled = await trackDispatchJob(
          res.job_id,
          () => refreshState(true, true),
          20000,
          { shouldStop: () => isSessionLocked() },
        );
        if (settled?.status === "done") {
          pushToast(`站点「${siteName}」资产已在节点更新`, "success");
        } else if (settled) {
          pushToast(
            `节点更新资产失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
            "error",
          );
        } else {
          pushToast(`作业 #${res.job_id} 仍在执行，资产流水稍后刷新`, "warning");
        }
      } else {
        pushToast(
          `站点「${siteName}」资产已更新为 ${res.balance?.raw_text || balAmount}`,
          "success",
        );
      }
      await refreshState(true, true);
      if (activeSiteRef.current === siteName) {
        try {
          const refreshedHist = await fetchBalanceHistory(siteName);
          if (activeSiteRef.current === siteName) {
            setBalHistory(refreshedHist?.history || []);
          }
        } catch {
          // Non-fatal: balance write succeeded; avoid overriding success toast
        }
      }
    } catch (err) {
      pushToast(
        `更新资产失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      setSavingBalanceSite((curr) => (curr === siteName ? null : curr));
    }
  };

  const healthReasonText = task ? (task.last_reason || task.site_health_reason || "") : "";

  return (
    <SideDrawer
      isOpen={Boolean(siteDrawer && task)}
      escapeEnabled={!confirmOpen && !commandOpen && !evidenceDrawer}
      onClose={closeSiteDrawer}
      title={task?.name || "站点详情"}
      description={safeUrl || categorizeSite(task || { name: "" })}
      size="lg"
      footer={
        task ? (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={runBusy}
              onClick={() => void runSites([task.name])}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <UiIcon
                name={runBusy ? "loader" : "zap"}
                size={13}
                className={runBusy ? "animate-spin" : ""}
              />
              <span>{runBusy ? "启动中..." : "立即执行"}</span>
            </button>
            {safeUrl ? (
              <a
                href={safeUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200 dark:hover:bg-zinc-700"
              >
                <UiIcon name="globe" size={13} />
                <span>打开网页</span>
                <UiIcon name="external-link" size={11} />
              </a>
            ) : null}
            <button
              type="button"
              disabled={toggleBusy}
              onClick={() => void toggleComplete(task.name)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50 ${
                done
                  ? "border border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                  : "bg-emerald-600 text-white hover:bg-emerald-500"
              }`}
            >
              <UiIcon
                name={toggleBusy ? "loader" : "check"}
                size={13}
                className={toggleBusy ? "animate-spin" : ""}
              />
              <span>
                {toggleBusy
                  ? "提交中..."
                  : done
                    ? "取消打卡 (恢复待办)"
                    : "标记为已完成"}
              </span>
            </button>
          </div>
        ) : null
      }
    >
      {task ? (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            <Tag
              label={
                suppressed
                  ? "熔断"
                  : done
                    ? "已打卡"
                    : failed
                      ? "失败"
                      : "待办"
              }
              tone={
                suppressed
                  ? "rose"
                  : done
                    ? "emerald"
                    : failed
                      ? "rose"
                      : "amber"
              }
              size="sm"
            />
            {task.node ? (
              <Tag label={`节点: ${task.node}`} tone="sky" size="sm" icon="monitor" />
            ) : null}
            {getRewardBadgeText(task) ? (
              <Tag
                label={getRewardBadgeText(task)}
                tone="emerald"
                size="sm"
                icon="sparkles"
              />
            ) : null}
            {task.last_balance_text ? (
              <Tag
                label={task.last_balance_text}
                tone="indigo"
                size="sm"
                icon="credit-card"
              />
            ) : null}
          </div>

          <Tabs
            tabs={SITE_TABS}
            activeId={tab}
            onChange={setTab}
            variant="underline"
          />

          {/* 1. Config & Danger Zone */}
          {tab === "config" ? (
            <div className="space-y-5">
              <form
                onSubmit={(e) => void handleSaveConfig(e)}
                className="space-y-4 rounded-xl border border-zinc-200 bg-zinc-50/70 p-4 dark:border-zinc-800 dark:bg-zinc-950/50"
              >
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor="drawer-checkin-mode"
                      className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
                    >
                      签到模式
                    </label>
                    <select
                      id="drawer-checkin-mode"
                      value={checkinMode}
                      onChange={(e) => {
                        const mode = e.target.value as "auto" | "manual";
                        setCheckinMode(mode);
                        if (mode === "auto") {
                          setTagsList((prev) => prev.filter((t) => t !== "manual"));
                        }
                      }}
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    >
                      <option value="auto">自动签到 (08:10 定时批次)</option>
                      <option value="manual">手动签到 (人工池 · 自动跳过)</option>
                    </select>
                  </div>

                  <div>
                    <label
                      htmlFor="drawer-provider-input"
                      className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
                    >
                      执行引擎 (Provider)
                    </label>
                    <input
                      id="drawer-provider-input"
                      type="text"
                      value={providerVal}
                      onChange={(e) => setProviderVal(e.target.value)}
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    />
                  </div>
                </div>

                <div>
                  <label
                    htmlFor="drawer-url-input"
                    className="mb-1 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
                  >
                    入口网址 (Target URL)
                  </label>
                  <input
                    id="drawer-url-input"
                    type="text"
                    value={urlVal}
                    onChange={(e) => setUrlVal(e.target.value)}
                    placeholder="https://..."
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                  />
                </div>

                <div>
                  <div className="mb-1.5 text-xs font-medium text-zinc-700 dark:text-zinc-300">
                    标签 (Tags)
                  </div>
                  <TagsPicker
                    knownTags={knownTags}
                    value={tagsList}
                    onChange={setTagsList}
                  />
                </div>

                <ToggleSwitch
                  checked={enabledVal}
                  onChange={setEnabledVal}
                  label="启用站点参与每日签到"
                  description="停用后将不再纳入每日待办与自动批次。"
                />

                <button
                  type="submit"
                  disabled={savingConfig}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  <UiIcon name="check" size={13} />
                  <span>{savingConfig ? "正在保存..." : "保存站点配置"}</span>
                </button>
              </form>

              <div className="space-y-3 rounded-xl border border-rose-200 bg-rose-50/50 p-4 dark:border-rose-900/60 dark:bg-rose-950/20">
                <AlertBanner
                  tone="danger"
                  title="危险区域 (Danger Zone)"
                  description="彻底删除该站点及其在今日待办、Keychain 凭据箱与健康熔断库中的关联记录。"
                />
                <button
                  type="button"
                  onClick={() => void removeSite(task.name)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-rose-500"
                >
                  <UiIcon name="trash" size={13} />
                  <span>删除该签到站</span>
                </button>
              </div>
            </div>
          ) : null}

          {/* 2. Credentials */}
          {tab === "credentials" ? (
            cred ? (
              <div className="space-y-4 rounded-xl border border-zinc-200 p-4 dark:border-zinc-800">
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <div className="text-[11px] text-zinc-500">Keychain REF</div>
                    <div className="mt-1 font-mono text-xs text-zinc-900 dark:text-zinc-100">
                      {cred.ref}
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-zinc-500">凭据类型</div>
                    <div className="mt-1">
                      <Tag label={cred.kind} tone="indigo" size="sm" />
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-zinc-500">备注标签</div>
                    <div className="mt-1 text-xs text-zinc-800 dark:text-zinc-200">
                      {cred.label || "默认主账号"}
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-zinc-500">最后更新</div>
                    <div className="mt-1 font-mono text-xs text-zinc-600 dark:text-zinc-400">
                      {cred.updated_at || "-"}
                    </div>
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => void removeCredential(cred.ref, task.name)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
                >
                  <UiIcon name="trash" size={13} />
                  <span>删除该凭据</span>
                </button>
              </div>
            ) : (
              <form
                onSubmit={(e) => void handleBindCred(e)}
                className="space-y-3 rounded-xl border border-zinc-200 p-4 dark:border-zinc-800"
              >
                <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                  绑定新凭据到系统 Keychain
                </div>
                <div>
                  <label
                    htmlFor="drawer-cred-kind"
                    className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                  >
                    凭据类型
                  </label>
                  <select
                    id="drawer-cred-kind"
                    value={credKind}
                    onChange={(e) => setCredKind(e.target.value)}
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                  >
                    <option value="token">API Token / Bearer</option>
                    <option value="cookie">Cookie 字符串</option>
                    <option value="password">账号密码组合 (Password)</option>
                  </select>
                </div>

                {credKind === "password" ? (
                  <div>
                    <label
                      htmlFor="drawer-cred-account"
                      className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                    >
                      登录账号 / 邮箱 *
                    </label>
                    <input
                      id="drawer-cred-account"
                      type="text"
                      value={credAccount}
                      onChange={(e) => setCredAccount(e.target.value)}
                      required
                      placeholder="输入登录账号..."
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    />
                  </div>
                ) : null}

                <div>
                  <label
                    htmlFor="drawer-cred-secret"
                    className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                  >
                    {credKind === "password"
                      ? "登录密码 *"
                      : credKind === "cookie"
                        ? "Cookie 值 *"
                        : "Token 密钥 *"}
                  </label>
                  <input
                    id="drawer-cred-secret"
                    type="password"
                    value={credSecret}
                    onChange={(e) => setCredSecret(e.target.value)}
                    required
                    placeholder="输入密钥内容..."
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                  />
                </div>

                <div>
                  <label
                    htmlFor="drawer-cred-label"
                    className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                  >
                    备注标签 (可选)
                  </label>
                  <input
                    id="drawer-cred-label"
                    type="text"
                    value={credLabel}
                    onChange={(e) => setCredLabel(e.target.value)}
                    placeholder="例如: 主账号"
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                  />
                </div>

                <button
                  type="submit"
                  disabled={savingCred}
                  className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  <UiIcon name="lock" size={13} />
                  <span>{savingCred ? "正在保存..." : "保存并绑定凭据"}</span>
                </button>
              </form>
            )
          ) : null}

          {/* 3. Balance & Ledger */}
          {tab === "balance" ? (
            <div className="space-y-4">
              <form
                onSubmit={(e) => void handleSaveBalance(e)}
                className="space-y-3 rounded-xl border border-zinc-200 p-4 dark:border-zinc-800"
              >
                <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                  手动录入与调整账户资产
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor="drawer-bal-amount"
                      className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                    >
                      资产数值 *
                    </label>
                    <input
                      id="drawer-bal-amount"
                      type="number"
                      step="any"
                      value={balAmount}
                      onChange={(e) => setBalAmount(e.target.value)}
                      required
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="drawer-bal-currency"
                      className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                    >
                      币种 / 单位
                    </label>
                    <select
                      id="drawer-bal-currency"
                      value={balCurrency}
                      onChange={(e) => setBalCurrency(e.target.value)}
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    >
                      <option value="USD">USD ($ 美元)</option>
                      <option value="CNY">CNY (¥ 人民币)</option>
                      <option value="POINTS">POINTS (积分 / 算力点)</option>
                      <option value="OTHER">其他自定义</option>
                    </select>
                  </div>
                  <div>
                    <label
                      htmlFor="drawer-bal-raw"
                      className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                    >
                      展示文案 (可选，留空自动格式化)
                    </label>
                    <input
                      id="drawer-bal-raw"
                      type="text"
                      value={balRawText}
                      onChange={(e) => setBalRawText(e.target.value)}
                      placeholder={task.last_balance_text || "留空则按币种自动生成"}
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="drawer-bal-day"
                      className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                    >
                      日期 (可选，默认今日)
                    </label>
                    <input
                      id="drawer-bal-day"
                      type="text"
                      value={balDay}
                      onChange={(e) => setBalDay(e.target.value)}
                      placeholder="YYYY-MM-DD"
                      className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                    />
                  </div>
                </div>
                <button
                  type="submit"
                  disabled={savingBalance}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  <UiIcon name="credit-card" size={13} />
                  <span>{savingBalance ? "正在保存..." : "保存资产调整"}</span>
                </button>
              </form>

              {balError ? (
                <AlertBanner tone="danger" title={balError} />
              ) : balLoading ? (
                <div className="flex items-center gap-2 py-6 text-xs text-zinc-500">
                  <UiIcon name="loader" size={14} className="animate-spin" />
                  <span>正在加载资产流水...</span>
                </div>
              ) : (
                <DataTable
                  columns={[
                    { key: "day", label: "日期" },
                    { key: "raw_text", label: "快照" },
                    { key: "reward_text", label: "签到收益" },
                    { key: "amount", label: "数值", align: "right" },
                    { key: "currency", label: "币种" },
                    { key: "source", label: "来源" },
                  ]}
                  rows={balHistory.map((h) => ({
                    day: h.day || "-",
                    raw_text: h.raw_text || "-",
                    reward_text: h.reward_text || "-",
                    amount:
                      h.amount != null ? Number(h.amount).toFixed(2) : "-",
                    currency: h.currency || "USD",
                    source:
                      h.source === "manual"
                        ? "手动"
                        : h.source === "dom"
                          ? "页面解析"
                          : "接口",
                  }))}
                  emptyText="暂无该站点的资产变动记录"
                />
              )}
            </div>
          ) : null}

          {/* 4. Health & AI Diagnosis */}
          {tab === "health" ? (
            <div className="space-y-4">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                  <div className="text-[11px] text-zinc-500">熔断状态</div>
                  <div className="mt-1 text-sm font-semibold">
                    {suppressed ? (
                      <span className="text-rose-600 dark:text-rose-400">
                        确定性连续失败已熔断
                      </span>
                    ) : (
                      <span className="text-emerald-600 dark:text-emerald-400">
                        健康活跃 (Active)
                      </span>
                    )}
                  </div>
                </div>
                <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                  <div className="text-[11px] text-zinc-500">连续失败次数</div>
                  <div className="mt-1 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                    {task.site_health_failures || 0} 次
                  </div>
                </div>
              </div>

              {healthReasonText && !done ? (
                <AlertBanner
                  tone="warning"
                  title="最新归因"
                  description={healthReasonText}
                  actionText="重试执行"
                  onAction={() => void runSites([task.name])}
                />
              ) : null}

              {aiFinding ? (
                <div className="rounded-xl border border-indigo-200 bg-indigo-50/50 p-4 dark:border-indigo-900/60 dark:bg-indigo-950/30">
                  <div className="flex items-center gap-2 text-xs font-semibold text-indigo-800 dark:text-indigo-200">
                    <UiIcon name="sparkles" size={14} />
                    <span>
                      AI 质检诊断 ({aiFinding.category || "unknown"} · 置信度{" "}
                      {Math.round((Number(aiFinding.confidence) || 0) * 100)}%)
                    </span>
                  </div>
                  <p className="mt-2 text-xs text-zinc-700 dark:text-zinc-300">
                    <strong>根因：</strong>
                    {aiFinding.root_cause || "-"}
                  </p>
                  {(aiFinding.suggested_action ||
                    aiFinding.recommended_action) ? (
                    <p className="mt-1 text-xs text-zinc-700 dark:text-zinc-300">
                      <strong>建议：</strong>
                      {aiFinding.suggested_action ||
                        aiFinding.recommended_action}
                    </p>
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : null}

          {/* 5. History Runs */}
          {tab === "history" ? (
            siteRuns.length ? (
              <div className="space-y-2">
                {siteRuns.map((entry) => {
                  const ok =
                    entry.item.status === "OK" ||
                    entry.item.status === "ALREADY";
                  return (
                    <div
                      key={entry.uid}
                      className="flex items-center justify-between gap-3 rounded-xl border border-zinc-200 bg-white px-3.5 py-2.5 dark:border-zinc-800 dark:bg-zinc-900"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                            批次 #{entry.runId}
                          </span>
                          <Tag
                            label={entry.item.status}
                            tone={ok ? "emerald" : "rose"}
                            size="sm"
                          />
                          <span className="font-mono text-[11px] text-zinc-500">
                            {entry.day}
                          </span>
                        </div>
                        <div className="mt-1 truncate text-[11px] text-zinc-500">
                          {entry.item.reason ||
                            (ok
                              ? "签到完成"
                              : entry.item.status === "PENDING"
                                ? "待执行"
                                : `状态: ${entry.item.status}`)}{" "}
                          · {entry.item.latency_ms ?? entry.item.duration_ms ?? 0}{" "}
                          ms
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() =>
                          openEvidenceDrawer({
                            title: `批次 #${entry.runId} · ${task.name}`,
                            subtitle: `状态 ${entry.item.status} · 启动于 ${entry.startedAt}`,
                            item: entry.item,
                            run: entry.run,
                          })
                        }
                        className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-200 px-2.5 py-1 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
                      >
                        <span>证据</span>
                        <UiIcon name="arrow-right" size={12} />
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <EmptyState
                icon="clock"
                title="暂无运行记录"
                description="该站点尚未出现在最近的执行批次历史中。"
              />
            )
          ) : null}
        </div>
      ) : null}
    </SideDrawer>
  );
};
