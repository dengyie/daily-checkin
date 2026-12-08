import React, { useMemo } from "react";
import { CommandPalette, type CommandItem } from "./ui/CommandPalette";
import { useApp } from "../context/AppContext";
import { isDoneTask, isFailedTask, isSuppressedTask } from "../lib/tasks";
import type { ViewId } from "../types/checkin";

const VIEW_COMMANDS: Array<{ id: ViewId; label: string; hint: string; shortcut?: string }> = [
  { id: "overview", label: "总览仪表盘", hint: "KPI、14日趋势、资产汇总、AI 质检", shortcut: "1" },
  { id: "tasks", label: "自动签到站点", hint: "全部自动签到站点卡片与节点筛选", shortcut: "2" },
  { id: "manual", label: "手动签到专区", hint: "人机验证 / 人工打开打卡池", shortcut: "3" },
  { id: "history", label: "历史与账本", hint: "近14日走势、批次流水与执行证据", shortcut: "4" },
  { id: "queue", label: "执行队列与节点", hint: "Multi-node 在线状态与 Dispatch 作业", shortcut: "5" },
  { id: "health", label: "健康与熔断中心", hint: "失败原因归因与熔断站点管理", shortcut: "6" },
  { id: "site-manage", label: "新增站点", hint: "注册新签到站与配置标签", shortcut: "7" },
  { id: "credentials", label: "凭据保险箱", hint: "管理 Token / Cookie / Password 凭据", shortcut: "8" },
  { id: "batch-config", label: "调度与全局配置", hint: "Cron、超时、AI 双渠道容灾与 TG 通知", shortcut: "9" },
];

export const GlobalCommandPalette: React.FC = () => {
  const {
    state,
    commandOpen,
    setCommandOpen,
    confirmOpen,
    setActiveView,
    openSiteDrawer,
    runSites,
    refreshState,
    showConfirm,
  } = useApp();

  const items = useMemo<CommandItem[]>(() => {
    const viewItems: CommandItem[] = VIEW_COMMANDS.map((v) => ({
      id: `view:${v.id}`,
      label: v.label,
      hint: v.hint,
      group: "导航视图",
      icon: "layers",
      shortcut: v.shortcut,
    }));

    const actionItems: CommandItem[] = [
      {
        id: "action:run-all",
        label: "立即运行全部待办站点",
        hint: "触发自动签到批次",
        group: "快捷操作",
        icon: "zap",
      },
      {
        id: "action:refresh",
        label: "刷新控制台最新状态",
        hint: "同步 /api/state",
        group: "快捷操作",
        icon: "refresh",
      },
    ];

    const siteItems: CommandItem[] = (state?.tasks || []).map((t) => {
      const statusText = isSuppressedTask(t)
        ? "熔断"
        : isDoneTask(t)
          ? "已打卡"
          : isFailedTask(t)
            ? "失败"
            : "待办";
      const parts = [statusText];
      if (t.node) parts.push(t.node);
      if (t.last_balance_text) parts.push(t.last_balance_text);
      return {
        id: `site:${t.name}`,
        label: t.name,
        hint: parts.join(" · "),
        group: "站点快速跳转",
        icon: "globe",
      };
    });

    return [...actionItems, ...viewItems, ...siteItems];
  }, [state?.tasks]);

  const handleSelect = async (item: CommandItem) => {
    setCommandOpen(false);
    if (item.id.startsWith("view:")) {
      setActiveView(item.id.slice(5) as ViewId);
      return;
    }
    if (item.id === "action:refresh") {
      await refreshState(false);
      return;
    }
    if (item.id === "action:run-all") {
      const ok = await showConfirm({
        title: "批量自动签到确认",
        description: "确定立即触发全量待办站点的自动签到批次？",
        confirmText: "立即开始",
        cancelText: "取消",
        tone: "default",
      });
      if (ok) await runSites([]);
      return;
    }
    if (item.id.startsWith("site:")) {
      openSiteDrawer(item.id.slice(5), "config");
    }
  };

  return (
    <CommandPalette
      isOpen={commandOpen}
      escapeEnabled={!confirmOpen}
      onClose={() => setCommandOpen(false)}
      items={items}
      onSelect={(item) => {
        void handleSelect(item);
      }}
      placeholder="搜索站点名称、视图或快捷命令..."
    />
  );
};
