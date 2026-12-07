import React from "react";
import { Tag } from "./ui/Tag";
import { UiIcon } from "./ui/UiIcon";
import {
  categorizeSite,
  getRewardBadgeText,
  isDoneTask,
  isFailedTask,
  isManualTask,
  isSafeHttpUrl,
  isSuppressedTask,
} from "../lib/tasks";
import type { TaskRow } from "../types/checkin";

export interface SiteTileCardProps {
  task: TaskRow;
  onOpenDetail: (siteName: string) => void;
  onRunSite: (siteName: string) => void;
  onToggleComplete: (siteName: string) => void;
  onOpenUrl?: (siteName: string, url: string) => void;
  toggleBusy?: boolean;
  runBusy?: boolean;
}

export const SiteTileCard: React.FC<SiteTileCardProps> = ({
  task,
  onOpenDetail,
  onRunSite,
  onToggleComplete,
  onOpenUrl,
  toggleBusy = false,
  runBusy = false,
}) => {
  const done = isDoneTask(task);
  const failed = isFailedTask(task);
  const suppressed = isSuppressedTask(task);
  const manual = isManualTask(task);
  const safeUrl = isSafeHttpUrl(task.url) ? task.url : null;
  const category = categorizeSite(task);
  const rewardText = getRewardBadgeText(task);

  const statusMeta = suppressed
    ? {
        label: "熔断",
        pill: "bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300",
        dot: "bg-rose-500",
        accent: "border-l-rose-500",
      }
    : done
      ? {
          label: "已打卡",
          pill: "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300",
          dot: "bg-emerald-500",
          accent: "border-l-emerald-500",
        }
      : failed
        ? {
            label: "失败",
            pill: "bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300",
            dot: "bg-rose-500",
            accent: "border-l-rose-500",
          }
        : {
            label: "待办",
            pill: "bg-amber-50 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300",
            dot: "bg-amber-500",
            accent: "border-l-amber-500",
          };

  return (
    <article
      data-site-tile={task.name}
      onClick={() => onOpenDetail(task.name)}
      className={`group relative flex cursor-pointer flex-col justify-between rounded-xl border border-zinc-200 border-l-4 bg-white p-4 transition-all hover:border-indigo-300 hover:shadow-md dark:border-zinc-800 dark:bg-zinc-900 dark:hover:border-indigo-700 ${statusMeta.accent}`}
    >
      <div>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <h3 className="truncate text-sm font-semibold text-zinc-900 dark:text-zinc-50">
                {task.name}
              </h3>
              <Tag label={category} tone="neutral" size="sm" />
              {task.node ? (
                <Tag
                  label={task.node}
                  tone="sky"
                  size="sm"
                  icon="monitor"
                />
              ) : null}
              {manual ? (
                <Tag label="人工" tone="amber" size="sm" icon="user" />
              ) : null}
              {task.cross_node_conflict ? (
                <Tag
                  label="节点冲突"
                  tone="rose"
                  size="sm"
                  icon="alert-triangle"
                />
              ) : null}
            </div>

            {safeUrl ? (
              <a
                href={safeUrl}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(e) => e.stopPropagation()}
                className="mt-1 inline-flex max-w-full items-center gap-1 truncate text-[11px] text-zinc-500 hover:text-indigo-600 dark:text-zinc-400 dark:hover:text-indigo-400"
              >
                <span className="truncate">{safeUrl}</span>
                <UiIcon name="external-link" size={11} className="shrink-0" />
              </a>
            ) : (
              <div className="mt-1 text-[11px] text-zinc-400">无直接 URL</div>
            )}
          </div>

          <span
            className={`inline-flex shrink-0 items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium ${statusMeta.pill}`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${statusMeta.dot}`} />
            {statusMeta.label}
          </span>
        </div>

        {/* Balance & Reward row */}
        {(task.last_balance_text || rewardText) && (
          <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
            {rewardText ? (
              <span className="tile-reward-badge inline-flex items-center gap-1 rounded-md bg-emerald-50 px-2 py-0.5 font-mono text-[11px] font-medium text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                <UiIcon name="sparkles" size={11} />
                {rewardText}
              </span>
            ) : null}
            {task.last_balance_text ? (
              <span className="tile-balance-badge inline-flex items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-medium text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300">
                <UiIcon name="credit-card" size={11} />
                {task.last_balance_text}
              </span>
            ) : null}
          </div>
        )}

        {/* Metadata row */}
        <div className="mt-3 grid grid-cols-2 gap-2 rounded-lg bg-zinc-50 px-2.5 py-2 text-[11px] dark:bg-zinc-950/70">
          <div className="min-w-0">
            <div className="text-[10px] uppercase tracking-wide text-zinc-400">
              Provider
            </div>
            <div className="truncate font-mono text-zinc-700 dark:text-zinc-300">
              {task.provider || "auto"}
            </div>
          </div>
          <div className="min-w-0">
            <div className="text-[10px] uppercase tracking-wide text-zinc-400">
              凭据 Keychain
            </div>
            <div className="truncate font-mono text-zinc-700 dark:text-zinc-300">
              {task.credential_ref || "Profile / 免密"}
            </div>
          </div>
        </div>

        {/* Last Reason / Health Suppression Reason Alert */}
        {(task.last_reason || task.site_health_reason) && !done ? (
          <div className="mt-2.5 flex items-start gap-1.5 rounded-lg bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-800 dark:bg-amber-950/50 dark:text-amber-300">
            <UiIcon
              name="alert-triangle"
              size={13}
              className="mt-0.5 shrink-0 text-amber-500"
            />
            <span className="line-clamp-2 break-all">
              {task.last_reason || task.site_health_reason}
            </span>
          </div>
        ) : task.last_reason === "manual_confirmed" && done ? (
          <div className="mt-2.5 flex items-center gap-1.5 rounded-lg bg-emerald-50 px-2.5 py-1.5 text-[11px] text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300">
            <UiIcon name="check-circle" size={13} />
            <span>人工打卡已确认</span>
          </div>
        ) : null}
      </div>

      {/* Footer Actions */}
      <div
        className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-zinc-100 pt-2.5 dark:border-zinc-800"
        onClick={(e) => e.stopPropagation()}
      >
        <span className="text-[11px] text-zinc-400">
          来源: {task.source || "system"}
        </span>
        <div className="flex flex-wrap items-center gap-1.5">
          {manual && safeUrl ? (
            <button
              type="button"
              onClick={() => onOpenUrl?.(task.name, safeUrl)}
              className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 bg-white px-2.5 py-1 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200 dark:hover:bg-zinc-700"
            >
              <UiIcon name="globe" size={12} />
              <span>打开站点</span>
            </button>
          ) : null}

          <button
            type="button"
            disabled={toggleBusy}
            onClick={() => onToggleComplete(task.name)}
            className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
              done
                ? "border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:border-emerald-800/60 dark:bg-emerald-950/50 dark:text-emerald-300"
                : "border-zinc-200 bg-white text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200"
            }`}
          >
            <UiIcon
              name={toggleBusy ? "loader" : done ? "check-circle" : "check"}
              size={12}
              className={toggleBusy ? "animate-spin" : ""}
            />
            <span>{toggleBusy ? "提交中..." : done ? "已打卡" : "标记完成"}</span>
          </button>

          {!manual ? (
            <button
              type="button"
              disabled={runBusy}
              onClick={() => onRunSite(task.name)}
              className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <UiIcon
                name={runBusy ? "loader" : "zap"}
                size={12}
                className={runBusy ? "animate-spin" : ""}
              />
              <span>{runBusy ? "启动中..." : "执行"}</span>
            </button>
          ) : null}
        </div>
      </div>
    </article>
  );
};
