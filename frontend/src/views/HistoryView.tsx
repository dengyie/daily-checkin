import React, { useMemo, useState } from "react";
import { useApp } from "../context/AppContext";
import { DataTable, type DataTableRow } from "../components/ui/DataTable";
import { EmptyState } from "../components/ui/EmptyState";
import MetricLineChart from "../components/ui/MetricLineChart";
import { PageHeader } from "../components/ui/PageHeader";
import { StatCard } from "../components/ui/StatCard";
import { Tag } from "../components/ui/Tag";
import { UiIcon } from "../components/ui/UiIcon";

export const HistoryView: React.FC = () => {
  const { state, stats, openEvidenceDrawer } = useApp();
  const [chartRange, setChartRange] = useState("14d");
  const [expandedRunIds, setExpandedRunIds] = useState<Record<number, boolean>>(
    {},
  );

  const history = state?.history || [];
  const totalSuccessEver = useMemo(
    () => history.reduce((acc, h) => acc + (h.done_count || 0), 0),
    [history],
  );
  const totalTasksEver = useMemo(
    () => history.reduce((acc, h) => acc + (h.total || 0), 0),
    [history],
  );
  const avgRate = totalTasksEver
    ? Math.round((totalSuccessEver / totalTasksEver) * 100)
    : stats.successRate;

  const chrono = useMemo(() => {
    const raw = [...history].reverse();
    return chartRange === "7d" ? raw.slice(-7) : raw;
  }, [chartRange, history]);

  const dailyRows = useMemo<DataTableRow[]>(
    () =>
      history.map((h) => {
        const rate = h.total
          ? Math.round(((h.done_count || 0) / h.total) * 100)
          : 0;
        return {
          day: h.day,
          total: h.total,
          done: h.done_count || 0,
          fail: h.fail_count || 0,
          pending: h.pending_count || 0,
          rate: `${rate}%`,
        };
      }),
    [history],
  );

  const toggleExpand = (runId: number) => {
    setExpandedRunIds((prev) => ({
      ...prev,
      [runId]: !(prev[runId] ?? runId === state?.runs?.[0]?.id),
    }));
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="历史走势与批次账本"
        description="按日统计报表及可展开的完整批次动作追踪与执行证据快照"
      />

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="平均签到成功率"
          value={`${avgRate}%`}
          icon="trending-up"
        />
        <StatCard
          label="累计执行批次"
          value={
            state?.total_runs_count ?? (state?.runs || []).length
          }
          icon="layers"
        />
        <StatCard
          label="统计跨度"
          value={`${history.length || 1} 天`}
          icon="calendar"
        />
        <StatCard
          label="累计成功站点次"
          value={totalSuccessEver}
          icon="check-circle"
        />
      </div>

      {chrono.length ? (
        <MetricLineChart
          headline="历史签到成功率走势"
          value={`${avgRate}%`}
          deltaTone={avgRate >= 80 ? "up" : "flat"}
          ranges={["7d", "14d"]}
          defaultRange={chartRange}
          onRangeChange={setChartRange}
          labels={chrono.map((h) => (h.day ? h.day.slice(5) : "-"))}
          series={[
            {
              name: "已完成",
              color: "#10b981",
              values: chrono.map((h) => h.done_count || 0),
            },
            {
              name: "失败",
              color: "#f43f5e",
              values: chrono.map((h) => h.fail_count || 0),
            },
          ]}
          unit=" 站"
        />
      ) : null}

      <section className="space-y-3">
        <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
          按日汇总统计
        </h2>
        <DataTable
          columns={[
            { key: "day", label: "日期" },
            { key: "total", label: "总计", align: "right" },
            { key: "done", label: "成功", align: "right" },
            { key: "fail", label: "失败", align: "right" },
            { key: "pending", label: "待办", align: "right" },
            { key: "rate", label: "成功率", align: "right" },
          ]}
          rows={dailyRows}
          emptyText="暂无历史按日统计数据"
        />
      </section>

      <section className="space-y-3">
        <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
          最近执行批次明细（点击展开查看单站证据）
        </h2>
        {!(state?.runs || []).length ? (
          <EmptyState
            icon="clock"
            title="暂无历史批次记录"
            description="触发任意站点或全量执行后，批次记录与 Trace 证据会显示在此处。"
          />
        ) : (
          <div className="space-y-3">
            {(state?.runs || []).map((run, rIdx) => {
              const items = run.items || [];
              const okCount = items.filter(
                (i) => i.status === "OK" || i.status === "ALREADY",
              ).length;
              const failCount = items.length - okCount;
              const expanded =
                expandedRunIds[run.id] ?? rIdx === 0;

              return (
                <div
                  key={run.id}
                  className="overflow-hidden rounded-xl border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900"
                >
                  <button
                    type="button"
                    onClick={() => toggleExpand(run.id)}
                    className="flex w-full flex-wrap items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-zinc-50 dark:hover:bg-zinc-800/50"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <UiIcon
                        name={expanded ? "chevron-down" : "chevron-right"}
                        size={15}
                        className="text-zinc-400"
                      />
                      <span className="font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                        批次 #{run.id}
                      </span>
                      <Tag
                        label={`Exit ${run.exit_code ?? "-"}`}
                        tone={run.exit_code === 0 ? "emerald" : "rose"}
                        size="sm"
                      />
                      <span className="font-mono text-xs text-zinc-500">
                        {run.source || "manual"} · {run.started_at || "-"}
                      </span>
                    </div>
                    <div className="flex items-center gap-2 text-xs font-medium">
                      <span className="text-emerald-600 dark:text-emerald-400">
                        {okCount} 成功
                      </span>
                      <span className="text-zinc-300 dark:text-zinc-700">/</span>
                      <span className="text-rose-600 dark:text-rose-400">
                        {failCount} 失败
                      </span>
                    </div>
                  </button>

                  {expanded ? (
                    <div className="border-t border-zinc-200 p-3 dark:border-zinc-800">
                      <DataTable
                        columns={[
                          { key: "site", label: "站点名称" },
                          { key: "status", label: "状态" },
                          { key: "provider", label: "Provider" },
                          { key: "latency", label: "耗时", align: "right" },
                          { key: "summary", label: "结果摘要" },
                        ]}
                        rows={items.map((item, idx) => {
                          const ok = item.status === "OK" || item.status === "ALREADY";
                          const summaryFallback = ok
                            ? "打卡成功"
                            : item.status === "PENDING"
                              ? "待执行"
                              : `状态: ${item.status}`;
                          return {
                            _idx: idx,
                            site: item.site_name || item.site || "-",
                            status: item.status,
                            provider: item.provider || "auto",
                            latency: `${item.latency_ms ?? item.duration_ms ?? 0} ms`,
                            summary: item.reason || summaryFallback,
                          };
                        })}
                        actions={[
                          {
                            label: "查看证据",
                            icon: "arrow-right",
                            onClick: (row) => {
                              const idx = Number(row._idx ?? 0);
                              const targetItem = items[idx];
                              if (targetItem) {
                                openEvidenceDrawer({
                                  title: `批次 #${run.id} · ${targetItem.site_name || targetItem.site || "站点"}`,
                                  subtitle: `启动于: ${run.started_at || "-"}`,
                                  item: targetItem,
                                  run,
                                });
                              }
                            },
                          },
                        ]}
                        emptyText="该批次未记录单站明细"
                      />
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
};
