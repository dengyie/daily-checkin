import React, { useMemo, useState } from "react";
import { SideDrawer } from "./ui/SideDrawer";
import { SideNav, type SideNavGroup } from "./ui/SideNav";
import { StatusIndicator } from "./ui/StatusIndicator";
import { ThemeToggle } from "./ui/ThemeToggle";
import { UiIcon, type UiIconName } from "./ui/UiIcon";
import { useApp } from "../context/AppContext";
import type { ViewId } from "../types/checkin";

const VIEW_LABELS: Record<ViewId, string> = {
  overview: "总览仪表盘",
  tasks: "自动签到",
  manual: "手动签到",
  history: "历史与账本",
  queue: "执行队列",
  health: "健康与熔断",
  "site-manage": "新增站点",
  credentials: "凭据保险箱",
  "batch-config": "调度与配置",
};

const MOBILE_TABS: Array<{ id: ViewId; label: string; icon: UiIconName }> = [
  { id: "overview", label: "总览", icon: "layers" },
  { id: "tasks", label: "自动", icon: "zap" },
  { id: "manual", label: "手动", icon: "user" },
  { id: "queue", label: "队列", icon: "cpu" },
];

export const AppShell: React.FC<{ children: React.ReactNode }> = ({
  children,
}) => {
  const {
    state,
    stats,
    refreshing,
    apiOnline,
    activeView,
    setActiveView,
    setCommandOpen,
    refreshState,
    runSites,
    showConfirm,
    lockSession,
  } = useApp();

  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const runningJobs = useMemo(
    () =>
      (state?.jobs || []).filter(
        (j) => j.status === "queued" || j.status === "running",
      ).length,
    [state?.jobs],
  );

  const navGroups = useMemo<SideNavGroup[]>(
    () => [
      {
        title: "运营监控",
        items: [
          { id: "overview", label: "总览仪表盘", icon: "layers" },
          {
            id: "tasks",
            label: "自动签到",
            icon: "zap",
            count: stats.counts.pending,
          },
          {
            id: "manual",
            label: "手动签到",
            icon: "user",
            count: stats.manualCounts.pending,
          },
        ],
      },
      {
        title: "观测与排障",
        items: [
          { id: "history", label: "历史与账本", icon: "clock" },
          {
            id: "queue",
            label: "执行队列",
            icon: "cpu",
            count: runningJobs,
          },
          {
            id: "health",
            label: "健康与熔断",
            icon: "alert-triangle",
            count: stats.counts.failed + stats.counts.suppressed,
          },
        ],
      },
      {
        title: "系统管理",
        items: [
          { id: "site-manage", label: "新增站点", icon: "plus" },
          {
            id: "credentials",
            label: "凭据保险箱",
            icon: "lock",
            count: state?.credentials?.length || 0,
          },
          { id: "batch-config", label: "调度与配置", icon: "sliders" },
        ],
      },
    ],
    [
      stats.counts.pending,
      stats.counts.failed,
      stats.counts.suppressed,
      stats.manualCounts.pending,
      runningJobs,
      state?.credentials?.length,
    ],
  );

  const nodeOnlineSummary = useMemo(() => {
    const nodes = state?.dispatch?.nodes || [];
    if (!nodes.length) return apiOnline ? "本地节点在线" : "连接中断";
    const onlineCount = nodes.filter((n) => n.online).length;
    return `${onlineCount}/${nodes.length} 节点在线`;
  }, [apiOnline, state?.dispatch?.nodes]);

  const handleGlobalRunAll = async () => {
    const ok = await showConfirm({
      title: "批量自动签到确认",
      description: "确定立即触发全量待办站点的自动签到批次？",
      confirmText: "立即开始",
      cancelText: "取消",
      tone: "default",
    });
    if (ok) await runSites([]);
  };

  return (
    <div className="flex min-h-screen bg-zinc-50 text-zinc-900 dark:bg-zinc-950 dark:text-zinc-100">
      {/* Desktop Sidebar */}
      <aside className="hidden lg:flex lg:w-64 lg:shrink-0 lg:flex-col lg:border-r lg:border-zinc-200 lg:bg-white dark:lg:border-zinc-800 dark:lg:bg-zinc-900">
        <div className="flex h-16 items-center gap-2.5 border-b border-zinc-200 px-5 dark:border-zinc-800">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-600 text-white shadow-xs">
            <UiIcon name="zap" size={16} />
          </div>
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold tracking-tight text-zinc-900 dark:text-zinc-50">
              Daily Check-in
            </div>
            <div className="truncate text-[11px] font-mono text-zinc-500 dark:text-zinc-400">
              {state?.day || "加载中..."}
            </div>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-3 py-4">
          <SideNav
            groups={navGroups}
            activeId={activeView}
            onNavigate={(id) => setActiveView(id as ViewId)}
          />
        </div>

        <div className="space-y-2 border-t border-zinc-200 p-4 dark:border-zinc-800">
          <div className="flex items-center justify-between gap-2">
            <StatusIndicator
              status={apiOnline ? (runningJobs > 0 ? "busy" : "online") : "error"}
              label={nodeOnlineSummary}
            />
            {state?.dispatch?.authority ? (
              <span className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300">
                {state.dispatch.authority}
              </span>
            ) : null}
          </div>
          <button
            type="button"
            onClick={lockSession}
            className="flex w-full items-center justify-center gap-1.5 rounded-lg border border-zinc-200 px-2.5 py-1.5 text-xs font-medium text-zinc-600 transition-colors hover:bg-zinc-100 hover:text-zinc-900 dark:border-zinc-800 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
          >
            <UiIcon name="lock" size={13} />
            <span>锁定控制台</span>
          </button>
        </div>
      </aside>

      {/* Mobile Navigation Drawer */}
      <SideDrawer
        isOpen={mobileNavOpen}
        onClose={() => setMobileNavOpen(false)}
        side="left"
        size="sm"
        title="Daily Check-in"
        description={state?.day || ""}
      >
        <SideNav
          groups={navGroups}
          activeId={activeView}
          onNavigate={(id) => {
            setActiveView(id as ViewId);
            setMobileNavOpen(false);
          }}
        />
      </SideDrawer>

      {/* Main Content Column */}
      <div className="flex min-w-0 flex-1 flex-col pb-16 lg:pb-0">
        {/* Sticky Header */}
        <header className="sticky top-0 z-30 flex h-16 shrink-0 items-center justify-between gap-3 border-b border-zinc-200 bg-white/90 px-4 backdrop-blur sm:px-6 dark:border-zinc-800 dark:bg-zinc-900/90">
          <div className="flex min-w-0 items-center gap-2.5">
            <button
              type="button"
              onClick={() => setMobileNavOpen(true)}
              aria-label="打开导航菜单"
              className="inline-flex h-9 w-9 items-center justify-center rounded-lg border border-zinc-200 text-zinc-600 hover:bg-zinc-100 lg:hidden dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
            >
              <UiIcon name="layers" size={17} />
            </button>
            <span className="truncate text-sm font-semibold text-zinc-800 dark:text-zinc-100 lg:hidden">
              {VIEW_LABELS[activeView]}
            </span>

            <button
              type="button"
              onClick={() => setCommandOpen(true)}
              className="hidden sm:inline-flex items-center gap-2 rounded-lg border border-zinc-200 bg-zinc-50 px-3 py-1.5 text-xs text-zinc-500 transition-colors hover:border-zinc-300 hover:bg-white dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-400 dark:hover:border-zinc-600"
            >
              <UiIcon name="search" size={14} />
              <span>快速搜索站点 / 命令...</span>
              <kbd className="rounded bg-zinc-200/80 px-1.5 py-0.5 font-mono text-[10px] text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
                Ctrl+K
              </kbd>
            </button>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setCommandOpen(true)}
              aria-label="打开命令面板"
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-zinc-200 text-zinc-600 hover:bg-zinc-100 sm:hidden dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
            >
              <UiIcon name="search" size={15} />
            </button>

            <ThemeToggle storageKey="daily-checkin-theme" className="hidden sm:inline-flex" />

            <button
              type="button"
              onClick={() => void refreshState(false)}
              disabled={refreshing}
              className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs font-medium text-zinc-700 transition-colors hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
            >
              <UiIcon
                name="refresh"
                size={13}
                className={refreshing ? "animate-spin" : ""}
              />
              <span className="hidden sm:inline">刷新</span>
            </button>

            <button
              type="button"
              onClick={() => void handleGlobalRunAll()}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-indigo-500"
            >
              <UiIcon name="zap" size={13} />
              <span>运行全部待办</span>
            </button>
          </div>
        </header>

        <main className="mx-auto w-full max-w-[1440px] flex-1 p-4 sm:p-6">
          {children}
        </main>
      </div>

      {/* Mobile Bottom Tab Bar */}
      <nav
        aria-label="移动端主导航"
        className="fixed inset-x-0 bottom-0 z-30 flex items-center justify-around border-t border-zinc-200 bg-white/95 py-1.5 backdrop-blur lg:hidden dark:border-zinc-800 dark:bg-zinc-900/95"
      >
        {MOBILE_TABS.map((tab) => {
          const isActive = activeView === tab.id;
          const badge =
            tab.id === "tasks"
              ? stats.counts.pending
              : tab.id === "manual"
                ? stats.manualCounts.pending
                : tab.id === "queue"
                  ? runningJobs
                  : 0;
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => setActiveView(tab.id)}
              aria-current={isActive ? "page" : undefined}
              className={`relative flex flex-1 flex-col items-center gap-0.5 py-1 text-[10px] font-medium transition-colors ${
                isActive
                  ? "text-indigo-600 dark:text-indigo-400"
                  : "text-zinc-500 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-100"
              }`}
            >
              <UiIcon name={tab.icon} size={16} />
              <span>{tab.label}</span>
              {badge > 0 ? (
                <span className="rounded-full bg-rose-500 px-1.5 text-[9px] font-bold leading-4 text-white">
                  {badge}
                </span>
              ) : null}
            </button>
          );
        })}
      </nav>
    </div>
  );
};
