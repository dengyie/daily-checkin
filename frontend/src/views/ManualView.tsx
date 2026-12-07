import React, { useEffect, useMemo, useState } from "react";
import { SiteTileCard } from "../components/SiteTileCard";
import { EmptyState } from "../components/ui/EmptyState";
import { PageHeader } from "../components/ui/PageHeader";
import { SearchInput } from "../components/ui/SearchInput";
import { StatCard } from "../components/ui/StatCard";
import StatusCountTabs from "../components/ui/StatusCountTabs";
import { useApp } from "../context/AppContext";
import {
  filterManualTasks,
  isDoneTask,
  isSafeHttpUrl,
} from "../lib/tasks";

export const ManualView: React.FC = () => {
  const {
    state,
    stats,
    openSiteDrawer,
    runSites,
    toggleComplete,
    showConfirm,
    pushToast,
    busyToggleSites,
    busyRunSites,
  } = useApp();

  const [statusFilter, setStatusFilter] = useState<"all" | "pending" | "done">(
    "all",
  );
  const [search, setSearch] = useState("");
  const [debounced, setDebounced] = useState("");

  useEffect(() => {
    const t = window.setTimeout(() => setDebounced(search), 120);
    return () => window.clearTimeout(t);
  }, [search]);

  const filtered = useMemo(
    () =>
      filterManualTasks(state?.tasks || [], {
        statusFilter,
        search: debounced,
      }),
    [state?.tasks, statusFilter, debounced],
  );

  const openUrlWithToast = (siteName: string, url: string) => {
    if (isSafeHttpUrl(url)) {
      window.open(url, "_blank", "noopener,noreferrer");
      pushToast(`已在新标签页打开「${siteName}」，完成后请点击「标记完成」`, "info");
    } else {
      pushToast(`站点「${siteName}」未配置入口 URL`, "error");
    }
  };

  const handleOpenAllPending = async () => {
    const pendingWithUrl = stats.manualTasks.filter(
      (t) => !isDoneTask(t) && isSafeHttpUrl(t.url),
    );
    if (!pendingWithUrl.length) {
      pushToast("当前暂无待办的人工签到站点（或站点未配置有效 URL）", "info");
      return;
    }
    const ok = await showConfirm({
      title: "一键打开人工签到",
      description: `确定在浏览器新标签页中一键打开全部 ${pendingWithUrl.length} 个待办人工签到站点？`,
      confirmText: "全部打开",
      cancelText: "取消",
      tone: "default",
    });
    if (!ok) return;
    pendingWithUrl.forEach((t) => {
      if (isSafeHttpUrl(t.url)) {
        window.open(t.url, "_blank", "noopener,noreferrer");
      }
    });
    pushToast(
      `已在新标签页打开 ${pendingWithUrl.length} 个待办站点，签到完成后请点击「标记完成」`,
      "success",
    );
  };

  return (
    <div className="space-y-5">
      <PageHeader
        title="手动签到专区"
        description="含 Turnstile / Geetest / 2FA 的站点由此集中管理，每日定时批次自动跳过"
        actions={[
          {
            label: "一键打开待办站点",
            variant: "primary",
            icon: "external-link",
          },
        ]}
        onAction={() => void handleOpenAllPending()}
      />

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <StatCard
          label="手动待办"
          value={stats.manualCounts.pending}
          icon="clock"
        />
        <StatCard
          label="手动已完成"
          value={stats.manualCounts.done}
          icon="check-circle"
        />
        <StatCard
          label="人工池完成率"
          value={`${stats.manualCounts.rate}%`}
          deltaLabel={`共 ${stats.manualCounts.all} 站`}
          icon="user"
        />
      </div>

      <div>
        <StatusCountTabs
          tabs={[
            { id: "all", label: "全部", count: stats.manualCounts.all },
            { id: "pending", label: "待办", count: stats.manualCounts.pending },
            { id: "done", label: "已完成", count: stats.manualCounts.done },
          ]}
          value={statusFilter}
          onChange={(id) => setStatusFilter(id as "all" | "pending" | "done")}
        />
        <div className="space-y-4 rounded-b-xl rounded-tr-xl border border-zinc-200 bg-white p-4 dark:border-zinc-800 dark:bg-zinc-900">
          <SearchInput
            value={search}
            onChange={setSearch}
            onClear={() => setSearch("")}
            placeholder="搜索手动站点名称、URL 或标签..."
            className="max-w-sm"
          />

          {stats.manualTasks.length === 0 ? (
            <EmptyState
              icon="user"
              title="暂无标记为「手动签到」的站点"
              description="可在站点详情Drawer的「资料与配置」中将任何站点的执行模式切换为手动签到。"
            />
          ) : filtered.length === 0 ? (
            <EmptyState
              icon="search"
              title="当前筛选条件下暂无人工站点"
              description="请尝试切换状态筛选或清空搜索关键词。"
            />
          ) : (
            <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
              {filtered.map((task) => (
                <SiteTileCard
                  key={task.name}
                  task={task}
                  onOpenDetail={(name) => openSiteDrawer(name)}
                  onRunSite={(name) => void runSites([name])}
                  onToggleComplete={(name) => void toggleComplete(name)}
                  onOpenUrl={openUrlWithToast}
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
