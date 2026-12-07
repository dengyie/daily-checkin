import React, { useMemo, useState } from "react";
import { useApp } from "../context/AppContext";
import { parseAiInspection } from "../lib/tasks";
import { AlertBanner } from "../components/ui/AlertBanner";
import { DataTable, type DataTableRow } from "../components/ui/DataTable";
import { EmptyState } from "../components/ui/EmptyState";
import MetricLineChart from "../components/ui/MetricLineChart";
import { PageHeader } from "../components/ui/PageHeader";
import ServiceStatusList, {
  type DevCheck,
  type DevService,
} from "../components/ui/ServiceStatusList";
import { StatCard } from "../components/ui/StatCard";
import { Tag } from "../components/ui/Tag";
import { UiIcon } from "../components/ui/UiIcon";

const CATEGORY_LABELS: Record<string, string> = {
  transient_flake: "偶发抖动",
  auth_expired: "凭据过期",
  upstream_disabled: "上游关停",
  upstream_offline: "服务离线",
  selector_drift: "页面改版",
  unknown: "未知归因",
};

export const OverviewView: React.FC = () => {
  const {
    state,
    stats,
    refreshing,
    apiOnline,
    refreshState,
    runSites,
    showConfirm,
    setActiveView,
    jumpToBalanceTasks,
    openSiteDrawer,
  } = useApp();

  const [chartRange, setChartRange] = useState("14d");

  const historyChrono = useMemo(() => {
    const raw = [...(state?.history || [])].reverse();
    return chartRange === "7d" ? raw.slice(-7) : raw;
  }, [chartRange, state?.history]);

  const doneTrend = useMemo(
    () => historyChrono.map((h) => h.done_count || 0),
    [historyChrono],
  );
  const failTrend = useMemo(
    () => historyChrono.map((h) => h.fail_count || 0),
    [historyChrono],
  );
  const rateTrend = useMemo(
    () =>
      historyChrono.map((h) =>
        h.total ? Math.round(((h.done_count || 0) / h.total) * 100) : 0,
      ),
    [historyChrono],
  );

  const chartLabels = useMemo(
    () => historyChrono.map((h) => (h.day ? h.day.slice(5) : "-")),
    [historyChrono],
  );

  const services = useMemo<DevService[]>(() => {
    const nodes = state?.dispatch?.nodes || [];
    if (!nodes.length) {
      return [
        {
          name: "Local Runner",
          command: "checkin-runner",
          status: apiOnline ? "running" : "failed",
          url: "127.0.0.1:8765",
        },
      ];
    }
    return nodes.map((n) => ({
      name: `Node · ${n.name}`,
      command: state?.dispatch?.default_node === n.name ? "primary" : "worker",
      status: n.online ? "running" : "stopped",
      url: n.base_url || "easytier-mesh",
    }));
  }, [apiOnline, state?.dispatch]);

  const serviceChecks = useMemo<DevCheck[]>(
    () => [
      {
        label: "dispatch-mode",
        passed: Boolean(state?.dispatch),
        detail: `${state?.dispatch?.mode || "local"} / ${state?.dispatch?.authority || "single_db"}`,
      },
      {
        label: "manual-pool",
        passed: true,
        detail: `${stats.manualCounts.done}/${stats.manualCounts.all} 手动站点已完成`,
      },
    ],
    [state?.dispatch, stats.manualCounts],
  );

  const aiParsed = useMemo(
    () => parseAiInspection(state?.ai_inspection),
    [state?.ai_inspection],
  );

  const recentRunRows = useMemo<DataTableRow[]>(
    () =>
      (state?.runs || []).slice(0, 5).map((r) => {
        const items = r.items || [];
        const okCount = items.filter(
          (i) => i.status === "OK" || i.status === "ALREADY",
        ).length;
        return {
          id: `#${r.id}`,
          source: r.source || "-",
          started_at: r.started_at || "-",
          exit: `exit ${r.exit_code ?? "-"}`,
          result: `${okCount} / ${items.length} 成功`,
        };
      }),
    [state?.runs],
  );

  const handleRunPending = async () => {
    const ok = await showConfirm({
      title: "批量自动签到确认",
      description: `确定立即触发全部 ${stats.counts.pending} 个待办自动站点的签到批次？`,
      confirmText: "立即执行",
      cancelText: "取消",
      tone: "default",
    });
    if (ok) await runSites([]);
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="自动化签到中控总览"
        statusText={
          apiOnline
            ? `Live · ${state?.day || "-"}`
            : "API 离线"
        }
        description={`自动签到池 ${stats.totalAuto} 站 · 手动池 ${stats.manualCounts.all} 站 · 凭据 ${state?.credentials?.length || 0} 条`}
        actions={[
          {
            label: refreshing ? "同步中..." : "刷新数据",
            variant: "secondary",
            icon: "refresh",
          },
          {
            label: "运行待办批次",
            variant: "primary",
            icon: "zap",
          },
        ]}
        onAction={(action) => {
          if (action.icon === "refresh") void refreshState(false);
          if (action.icon === "zap") void handleRunPending();
        }}
      />

      {/* 4 Core KPI Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="今日已完成"
          value={stats.counts.done}
          icon="check-circle"
          trend={doneTrend}
          deltaLabel={`共 ${stats.totalAuto} 个自动站`}
        />
        <StatCard
          label="待办任务 (不含熔断)"
          value={stats.counts.pending}
          icon="clock"
          deltaLabel={`手动待办 ${stats.manualCounts.pending} 站`}
        />
        <button
          type="button"
          onClick={() => setActiveView("health")}
          className="text-left focus:outline-none"
        >
          <StatCard
            label="今日失败 / 熔断"
            value={`${stats.counts.failed} / ${stats.counts.suppressed}`}
            icon="alert-triangle"
            trend={failTrend}
            deltaLabel="点击进入健康中心排查"
            className="h-full transition-colors hover:border-indigo-300 dark:hover:border-indigo-700"
          />
        </button>
        <StatCard
          label="今日成功率"
          value={`${stats.successRate}%`}
          icon="trending-up"
          trend={rateTrend}
          deltaLabel="近14日走势"
        />
      </div>

      {/* Main Analytics + Multi-node Status */}
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-3">
        <div className="xl:col-span-2">
          {historyChrono.length ? (
            <MetricLineChart
              headline="近 14 日自动化签到趋势"
              value={`${stats.successRate}%`}
              delta={`今日 ${stats.counts.done}/${stats.totalAuto}`}
              deltaTone={stats.successRate >= 80 ? "up" : stats.successRate >= 50 ? "flat" : "down"}
              ranges={["7d", "14d"]}
              defaultRange={chartRange}
              onRangeChange={setChartRange}
              labels={chartLabels}
              series={[
                { name: "已完成", color: "#10b981", values: doneTrend },
                { name: "失败", color: "#f43f5e", values: failTrend },
              ]}
              unit=" 站"
            />
          ) : (
            <EmptyState
              icon="trending-up"
              title="暂无历史走势数据"
              description="等待首次全量执行完成后生成多日趋势曲线。"
            />
          )}
        </div>

        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
              集群与执行节点状态
            </h2>
            <button
              type="button"
              onClick={() => setActiveView("queue")}
              className="text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
            >
              查看作业队列
            </button>
          </div>
          <ServiceStatusList
            services={services}
            checks={serviceChecks}
            durationLabel={`活跃队列: ${(state?.jobs || []).filter((j) => j.status === "queued" || j.status === "running").length} 项`}
            onServiceClick={() => setActiveView("queue")}
          />
        </div>
      </div>

      {/* Asset & Balance Overview */}
      <section className="space-y-4 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
              多币种账户资产概览
            </h2>
            <p className="text-xs text-zinc-500 dark:text-zinc-400">
              自动汇总每日采集的美元额度、人民币余额、积分点数及头部资产站点
            </p>
          </div>
          <button
            type="button"
            onClick={jumpToBalanceTasks}
            className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
          >
            <UiIcon name="credit-card" size={13} />
            <span>浏览全部含资产站点</span>
            <UiIcon name="arrow-right" size={12} />
          </button>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <StatCard
            label="美元资产聚合 (USD)"
            value={`$${stats.totalUsd.toFixed(2)}`}
            icon="credit-card"
          />
          <StatCard
            label="人民币余额汇总 (CNY)"
            value={`¥${stats.totalCny.toFixed(2)}`}
            icon="credit-card"
          />
          <StatCard
            label="积分与算力点数 (POINTS)"
            value={Math.round(stats.totalPoints)}
            icon="sparkles"
          />
          <StatCard
            label="资产采集覆盖率"
            value={`${stats.withBalanceTotal} / ${(state?.tasks || []).length}`}
            deltaLabel={`覆盖 ${stats.balanceCoveragePct}%`}
            icon="check-circle"
          />
        </div>

        {stats.topBalanceSites.length ? (
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
            {stats.topBalanceSites.map((s) => (
              <button
                key={s.name}
                type="button"
                onClick={() => openSiteDrawer(s.name, "balance")}
                className="flex items-center justify-between rounded-xl border border-zinc-200 bg-zinc-50/60 px-3.5 py-2.5 text-left transition-colors hover:border-indigo-300 hover:bg-white dark:border-zinc-800 dark:bg-zinc-950/60 dark:hover:border-indigo-700 dark:hover:bg-zinc-900"
              >
                <span className="truncate pr-3 text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                  {s.name}
                </span>
                <span className="shrink-0 rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-xs font-semibold text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300">
                  {s.last_balance_text ||
                    `$${Number(s.last_balance || 0).toFixed(2)}`}
                </span>
              </button>
            ))}
          </div>
        ) : (
          <EmptyState
            icon="credit-card"
            title="暂无已记录资产的站点"
            description="可通过自动化签到提取余额，或在站点详情页手动录入。"
          />
        )}
      </section>

      {/* AI Inspection Card + Recent Runs */}
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
        <section className="space-y-4 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <UiIcon name="sparkles" size={16} className="text-indigo-500" />
              <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                AI 质检与自愈报告
              </h2>
            </div>
            <button
              type="button"
              onClick={() => setActiveView("batch-config")}
              className="text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
            >
              配置模型链路
            </button>
          </div>

          {!state?.ai_inspection ? (
            <EmptyState
              icon="sparkles"
              title="今日尚未生成 AI 智能质检报告"
              description="每日批次运行完成后，若命中质检策略将自动分析失败归因与重试决策。"
            />
          ) : (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-2 text-xs text-zinc-500 dark:text-zinc-400">
                <Tag
                  label={state.ai_inspection.model || "LLM"}
                  tone="indigo"
                  size="sm"
                  icon="cpu"
                />
                {aiParsed.structured.channel_name ? (
                  <Tag
                    label={aiParsed.structured.channel_name}
                    tone="emerald"
                    size="sm"
                  />
                ) : null}
                <span className="font-mono">
                  {Number(state.ai_inspection.latency_ms || 0)}ms ·{" "}
                  {Number(state.ai_inspection.prompt_tokens || 0)} in /{" "}
                  {Number(state.ai_inspection.completion_tokens || 0)} out
                </span>
              </div>

              {aiParsed.structured.fallback_chain?.length ? (
                <AlertBanner
                  tone="warning"
                  title="触发容灾降级"
                  description={`主用渠道异常（${aiParsed.structured.fallback_chain.join("；")}），已自动切换备用渠道。`}
                />
              ) : null}

              {state.ai_inspection.summary ? (
                <p className="rounded-lg bg-zinc-50 p-3 text-xs leading-relaxed text-zinc-700 dark:bg-zinc-950/60 dark:text-zinc-300">
                  {state.ai_inspection.summary}
                </p>
              ) : null}

              {aiParsed.remediations.length ? (
                <div className="flex flex-wrap gap-1.5">
                  {aiParsed.remediations.map((rem, i) => (
                    <Tag
                      key={`${rem.site_name}-${i}`}
                      label={`${rem.site_name}: ${rem.action} (${rem.status})`}
                      tone={
                        rem.status === "success" || rem.status === "scheduled"
                          ? "emerald"
                          : "rose"
                      }
                      size="sm"
                    />
                  ))}
                </div>
              ) : null}

              {(
                aiParsed.structured.inspections ||
                aiParsed.structured.sites ||
                []
              ).length ? (
                <div className="space-y-2">
                  {(
                    aiParsed.structured.inspections ||
                    aiParsed.structured.sites ||
                    []
                  ).map((site, idx) => {
                    const siteName = site.site || site.site_name || "未知站点";
                    const cat = site.category || "unknown";
                    const confPct = Math.round(
                      (Number(site.confidence) || 0) * 100,
                    );
                    return (
                      <div
                        key={`${siteName}-${idx}`}
                        onClick={() => openSiteDrawer(siteName, "health")}
                        className="cursor-pointer rounded-xl border border-zinc-200 p-3 transition-colors hover:border-indigo-300 dark:border-zinc-800 dark:hover:border-indigo-700"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                            {siteName}
                          </span>
                          <div className="flex items-center gap-1.5">
                            <Tag
                              label={`${CATEGORY_LABELS[cat] || cat} · ${confPct}%`}
                              tone={
                                cat === "transient_flake" ? "amber" : "rose"
                              }
                              size="sm"
                            />
                            {site.can_auto_retry ? (
                              <Tag label="可自动重试" tone="sky" size="sm" />
                            ) : null}
                          </div>
                        </div>
                        <p className="mt-1.5 text-xs text-zinc-600 dark:text-zinc-300">
                          {site.root_cause || "-"}
                        </p>
                        {(site.suggested_action || site.recommended_action) ? (
                          <p className="mt-1 text-[11px] text-indigo-600 dark:text-indigo-400">
                            建议:{" "}
                            {site.suggested_action || site.recommended_action}
                          </p>
                        ) : null}
                      </div>
                    );
                  })}
                </div>
              ) : null}
            </div>
          )}
        </section>

        <section className="space-y-3 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
              最近 5 次执行批次
            </h2>
            <button
              type="button"
              onClick={() => setActiveView("history")}
              className="text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400"
            >
              全部历史明细
            </button>
          </div>
          <DataTable
            columns={[
              { key: "id", label: "批次" },
              { key: "source", label: "来源" },
              { key: "started_at", label: "启动时间" },
              { key: "exit", label: "退出码" },
              { key: "result", label: "结果", align: "right" },
            ]}
            rows={recentRunRows}
            actions={[
              {
                label: "查看历史",
                icon: "arrow-right",
                onClick: () => setActiveView("history"),
              },
            ]}
            emptyText="暂无运行历史记录"
          />
        </section>
      </div>
    </div>
  );
};
