import React, { useMemo } from "react";
import { useApp } from "../context/AppContext";
import { AlertBanner } from "../components/ui/AlertBanner";
import { DataTable, type DataTableRow } from "../components/ui/DataTable";
import { PageHeader } from "../components/ui/PageHeader";
import ServiceStatusList, {
  type DevCheck,
  type DevService,
} from "../components/ui/ServiceStatusList";
import { StreamingProgressBar } from "../components/ui/StreamingProgressBar";
import { Tag } from "../components/ui/Tag";

export const QueueView: React.FC = () => {
  const { state, refreshing, refreshState } = useApp();

  const dispatch = state?.dispatch;
  const jobs = state?.jobs || [];
  const activeCount = useMemo(
    () =>
      jobs.filter((j) => j.status === "queued" || j.status === "running")
        .length,
    [jobs],
  );

  const services = useMemo<DevService[]>(() => {
    const nodes = dispatch?.nodes || [];
    if (!nodes.length) return [];
    return nodes.map((n) => ({
      name: `节点 ${n.name} · ${n.online ? "在线" : "离线"}`,
      command: n.name,
      status: n.online ? "running" : "failed",
      url: n.base_url || "easytier",
    }));
  }, [dispatch?.nodes]);

  const checks = useMemo<DevCheck[]>(
    () => [
      {
        label: "mode",
        passed: true,
        detail:
          dispatch?.mode === "remote"
            ? "remote · 作业由面板经 EasyTier 直推节点执行"
            : "local · 本地同机队列执行",
      },
      {
        label: "authority",
        passed: true,
        detail: `${dispatch?.authority || "single_db"} (Panel Authoritative DB)`,
      },
    ],
    [dispatch?.mode, dispatch?.authority],
  );

  const jobRows = useMemo<DataTableRow[]>(
    () =>
      jobs.map((j) => ({
        id: `#${j.id}`,
        kind: j.kind,
        node: j.node || "-",
        created_at: j.created_at || "-",
        status: j.status,
        exit_code: j.exit_code !== null && j.exit_code !== undefined ? String(j.exit_code) : "排队中",
        message: j.message || "-",
      })),
    [jobs],
  );

  return (
    <div className="space-y-6">
      <PageHeader
        title="调度节点与执行队列"
        statusText={activeCount > 0 ? `${activeCount} 个作业运行中` : "队列空闲"}
        description="监控 Mac / Windows 执行节点心跳、Single-DB 同步主权与实时推单队列"
        actions={[
          {
            label: refreshing ? "刷新中..." : "刷新队列",
            variant: "secondary",
            icon: "refresh",
          },
        ]}
        onAction={() => void refreshState(false)}
      />

      {activeCount > 0 ? (
        <StreamingProgressBar
          status="streaming"
          value={null}
          label={`正在推进 ${activeCount} 个异步执行作业...`}
        />
      ) : null}

      {dispatch?.mode === "remote" && dispatch.nodes?.length ? (
        <div className="space-y-3">
          <div className="flex flex-wrap gap-2">
            {dispatch.nodes.map((n) => (
              <Tag
                key={n.name}
                label={`节点 ${n.name} · ${n.online ? "在线" : "离线"}`}
                tone={n.online ? "emerald" : "rose"}
                size="md"
                icon="monitor"
              />
            ))}
          </div>
          <ServiceStatusList
            services={services}
            checks={checks}
            durationLabel={`总作业记录: ${jobs.length}`}
          />
        </div>
      ) : (
        <AlertBanner
          tone="info"
          title="本地队列模式"
          description="当前运行在 local 调度模式，所有作业均由本机直接处理。"
        />
      )}

      <DataTable
        columns={[
          { key: "id", label: "作业 ID" },
          { key: "kind", label: "类型" },
          { key: "node", label: "执行节点" },
          { key: "created_at", label: "创建时间" },
          { key: "status", label: "状态" },
          { key: "exit_code", label: "退出码", align: "right" },
          { key: "message", label: "摘要" },
        ]}
        rows={jobRows}
        emptyText="暂无作业队列记录"
      />
    </div>
  );
};
