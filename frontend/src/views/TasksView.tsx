import React, { useEffect, useMemo, useState } from "react";
import { SiteTileCard } from "../components/SiteTileCard";
import { DataTable, type DataTableRow } from "../components/ui/DataTable";
import { NoResultsState } from "../components/ui/NoResultsState";
import { PageHeader } from "../components/ui/PageHeader";
import { SearchInput } from "../components/ui/SearchInput";
import StatusCountTabs, { type StatusCountTab } from "../components/ui/StatusCountTabs";
import { UiIcon } from "../components/ui/UiIcon";
import { useApp } from "../context/AppContext";
import {
  categorizeSite,
  filterAndSortAutoTasks,
  getRewardBadgeText,
  isDoneTask,
  isFailedTask,
  isPendingTask,
  isSuppressedTask,
  resolveEffectiveNodeFilter,
} from "../lib/tasks";
import type { TaskSortMode, TaskStatusFilter } from "../types/checkin";

export const TasksView: React.FC = () => {
  const {
    state,
    stats,
    tasksStatusFilter,
    setTasksStatusFilter,
    tasksNodeFilter,
    setTasksNodeFilter,
    tasksSort,
    setTasksSort,
    openSiteDrawer,
    runSites,
    toggleComplete,
    setActiveView,
    showConfirm,
    busyToggleSites,
    busyRunSites,
  } = useApp();

  const [searchInput, setSearchInput] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [viewMode, setViewMode] = useState<"grid" | "table">("grid");

  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedSearch(searchInput), 120);
    return () => window.clearTimeout(t);
  }, [searchInput]);

  // Self-heal stale node filter if remote node set changed
  const effectiveNode = useMemo(
    () => resolveEffectiveNodeFilter(tasksNodeFilter, state?.dispatch),
    [tasksNodeFilter, state?.dispatch],
  );

  useEffect(() => {
    if (effectiveNode !== tasksNodeFilter) {
      setTasksNodeFilter(effectiveNode);
    }
  }, [effectiveNode, tasksNodeFilter, setTasksNodeFilter]);

  // Reset conditional status filter if matching count drops to zero
  useEffect(() => {
    if (tasksStatusFilter === "suppressed" && stats.counts.suppressed === 0) {
      setTasksStatusFilter("all");
    } else if (tasksStatusFilter === "balance" && stats.counts.withBalance === 0) {
      setTasksStatusFilter("all");
    }
  }, [
    tasksStatusFilter,
    stats.counts.suppressed,
    stats.counts.withBalance,
    setTasksStatusFilter,
  ]);

  const filteredTasks = useMemo(
    () =>
      filterAndSortAutoTasks(state?.tasks || [], {
        statusFilter: tasksStatusFilter,
        nodeFilter: effectiveNode,
        search: debouncedSearch,
        sort: tasksSort,
        dispatch: state?.dispatch,
      }),
    [
      state?.tasks,
      state?.dispatch,
      tasksStatusFilter,
      effectiveNode,
      debouncedSearch,
      tasksSort,
    ],
  );

  const statusTabs = useMemo<StatusCountTab[]>(() => {
    const list: StatusCountTab[] = [
      { id: "all", label: "全部", count: stats.counts.all },
      { id: "pending", label: "待办", count: stats.counts.pending },
      { id: "done", label: "已完成", count: stats.counts.done },
      { id: "failed", label: "失败", count: stats.counts.failed },
    ];
    if (stats.counts.suppressed > 0) {
      list.push({ id: "suppressed", label: "熔断", count: stats.counts.suppressed });
    }
    if (stats.counts.withBalance > 0) {
      list.push({ id: "balance", label: "含资产", count: stats.counts.withBalance });
    }
    return list;
  }, [stats.counts]);

  const tableRows = useMemo<DataTableRow[]>(
    () =>
      filteredTasks.map((t) => ({
        name: t.name,
        node: t.node || "-",
        category: categorizeSite(t),
        status: isSuppressedTask(t)
          ? "熔断"
          : isDoneTask(t)
            ? "已打卡"
            : isFailedTask(t)
              ? "失败"
              : "待办",
        balance: t.last_balance_text || "-",
        reward: getRewardBadgeText(t) || "-",
      })),
    [filteredTasks],
  );

  const clearAllFilters = () => {
    setTasksStatusFilter("all");
    setTasksNodeFilter("all");
    setSearchInput("");
    setDebouncedSearch("");
  };

  const handleRunFilteredPending = async () => {
    const pendingNames = filteredTasks
      .filter(isPendingTask)
      .map((t) => t.name);
    if (!pendingNames.length) return;
    const ok = await showConfirm({
      title: "运行筛选待办确认",
      description: `确定立即运行当前筛选结果中的 ${pendingNames.length} 个待办站点？`,
      confirmText: "立即执行",
      cancelText: "取消",
      tone: "default",
    });
    if (ok) await runSites(pendingNames);
  };

  return (
    <div className="space-y-5">
      <PageHeader
        title="自动签到站点池"
        description={`当前展示 ${filteredTasks.length} / ${stats.totalAuto} 个自动站点`}
        actions={[
          { label: "新增站点", variant: "secondary", icon: "plus" },
          ...(filteredTasks.some(isPendingTask)
            ? [
                {
                  label: `执行当前待办 (${filteredTasks.filter(isPendingTask).length})`,
                  variant: "primary" as const,
                  icon: "zap" as const,
                },
              ]
            : []),
        ]}
        onAction={(a) => {
          if (a.icon === "plus") setActiveView("site-manage");
          if (a.icon === "zap") void handleRunFilteredPending();
        }}
      />

      {/* Docked Status Tabs + Toolbar Card */}
      <div>
        <StatusCountTabs
          tabs={statusTabs}
          value={tasksStatusFilter}
          onChange={(id) => setTasksStatusFilter(id as TaskStatusFilter)}
        />

        <div className="space-y-4 rounded-b-xl rounded-tr-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900">
          {/* Toolbar: Search + Node filter + Sort + View toggle */}
          <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
            <div className="flex flex-1 flex-wrap items-center gap-2">
              <SearchInput
                value={searchInput}
                onChange={setSearchInput}
                onClear={() => setSearchInput("")}
                placeholder="搜索站点名、URL、Provider、余额或异常原因..."
                className="w-full sm:w-80"
              />

              {stats.nodeSummaries.length > 0 ? (
                <div
                  className="flex flex-wrap items-center gap-1.5"
                  role="group"
                  aria-label="节点筛选"
                >
                  <button
                    type="button"
                    onClick={() => setTasksNodeFilter("all")}
                    className={`rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors ${
                      effectiveNode === "all"
                        ? "bg-indigo-600 text-white"
                        : "bg-zinc-100 text-zinc-700 hover:bg-zinc-200 dark:bg-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-700"
                    }`}
                  >
                    全部节点 ({stats.totalAuto})
                  </button>
                  {stats.nodeSummaries.map((ns) => (
                    <button
                      key={ns.name}
                      type="button"
                      onClick={() => setTasksNodeFilter(ns.name)}
                      className={`rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors ${
                        effectiveNode === ns.name
                          ? "bg-indigo-600 text-white"
                          : "bg-zinc-100 text-zinc-700 hover:bg-zinc-200 dark:bg-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-700"
                      }`}
                    >
                      {ns.name} ({ns.total} ·{" "}
                      {ns.pending ? `待签${ns.pending}` : "全签"})
                    </button>
                  ))}
                </div>
              ) : null}
            </div>

            <div className="flex items-center gap-2">
              <label htmlFor="tasks-sort-select" className="sr-only">
                排序方式
              </label>
              <select
                id="tasks-sort-select"
                value={tasksSort}
                onChange={(e) => setTasksSort(e.target.value as TaskSortMode)}
                className="rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
              >
                <option value="import_desc">最新录入优先</option>
                <option value="import_asc">最早录入优先</option>
                <option value="alpha_asc">名称 A → Z</option>
                <option value="alpha_desc">名称 Z → A</option>
                <option value="status">待办/异常优先</option>
                <option value="health">熔断/失败次数优先</option>
                <option value="balance_desc">账户余额降序</option>
                <option value="balance_asc">账户余额升序</option>
              </select>

              <div className="inline-flex rounded-lg border border-zinc-200 p-0.5 dark:border-zinc-700">
                <button
                  type="button"
                  onClick={() => setViewMode("grid")}
                  aria-label="卡片网格视图"
                  className={`rounded-md p-1.5 ${
                    viewMode === "grid"
                      ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900"
                      : "text-zinc-500 hover:text-zinc-800 dark:text-zinc-400"
                  }`}
                >
                  <UiIcon name="layers" size={14} />
                </button>
                <button
                  type="button"
                  onClick={() => setViewMode("table")}
                  aria-label="紧凑表格视图"
                  className={`rounded-md p-1.5 ${
                    viewMode === "table"
                      ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900"
                      : "text-zinc-500 hover:text-zinc-800 dark:text-zinc-400"
                  }`}
                >
                  <UiIcon name="sliders" size={14} />
                </button>
              </div>
            </div>
          </div>

          {/* Site Cards / Table */}
          {filteredTasks.length === 0 ? (
            <NoResultsState
              query={debouncedSearch || tasksStatusFilter}
              clearLabel="重置筛选条件"
              onClearFilters={clearAllFilters}
            />
          ) : viewMode === "table" ? (
            <DataTable
              columns={[
                { key: "name", label: "站点" },
                { key: "node", label: "节点" },
                { key: "category", label: "分类" },
                { key: "status", label: "状态" },
                { key: "balance", label: "余额", align: "right" },
                { key: "reward", label: "今日奖励", align: "right" },
              ]}
              rows={tableRows}
              actions={[
                {
                  label: "详情",
                  icon: "sliders",
                  onClick: (row) => openSiteDrawer(String(row.name)),
                },
                {
                  label: "执行",
                  icon: "zap",
                  onClick: (row) => void runSites([String(row.name)]),
                },
              ]}
            />
          ) : (
            <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
              {filteredTasks.map((task) => (
                <SiteTileCard
                  key={task.name}
                  task={task}
                  onOpenDetail={(name) => openSiteDrawer(name)}
                  onRunSite={(name) => void runSites([name])}
                  onToggleComplete={(name) => void toggleComplete(name)}
                  toggleBusy={busyToggleSites.has(task.name)}
                  runBusy={busyRunSites.has(task.name)}
                />
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
