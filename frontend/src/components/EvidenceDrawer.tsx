import React, { useMemo, useState } from "react";
import { AgentStepTimeline, type AgentStep } from "./ui/AgentStepTimeline";
import { AlertBanner } from "./ui/AlertBanner";
import { CodeBlock } from "./ui/CodeBlock";
import { EmptyState } from "./ui/EmptyState";
import { SideDrawer } from "./ui/SideDrawer";
import { Tabs, type TabItem } from "./ui/Tabs";
import { useApp } from "../context/AppContext";
import { parseEvidence } from "../lib/tasks";

const EVIDENCE_TABS: TabItem[] = [
  { id: "actions", label: "动作流水", icon: "terminal" },
  { id: "confirmation", label: "确认断言", icon: "check-circle" },
  { id: "attribution", label: "归因参数", icon: "sliders" },
  { id: "json", label: "Raw JSON", icon: "code" },
];

export const EvidenceDrawer: React.FC = () => {
  const { evidenceDrawer, closeEvidenceDrawer } = useApp();
  const [tab, setTab] = useState("actions");

  const item = evidenceDrawer?.item;
  const parsed = useMemo(() => parseEvidence(item?.evidence_json), [item?.evidence_json]);

  const timelineSteps = useMemo<AgentStep[]>(() => {
    const trace = parsed?.trace || [];
    return trace.map((step, idx) => {
      const rawStatus = String(step.status || (step.error ? "error" : "done")).toLowerCase();
      const status: AgentStep["status"] =
        rawStatus === "error" || rawStatus === "failed"
          ? "error"
          : rawStatus === "running"
            ? "running"
            : rawStatus === "pending"
              ? "pending"
              : "done";
      return {
        id: idx + 1,
        title: step.name || step.action || `Step ${idx + 1}`,
        description: step.detail || step.error,
        status,
        duration: step.duration_ms ? `${step.duration_ms}ms` : undefined,
      };
    });
  }, [parsed]);

  const rawJsonString = useMemo(() => {
    if (!item?.evidence_json) return "{}";
    if (typeof item.evidence_json === "string") {
      try {
        return JSON.stringify(JSON.parse(item.evidence_json), null, 2);
      } catch {
        return item.evidence_json;
      }
    }
    return JSON.stringify(item.evidence_json, null, 2);
  }, [item?.evidence_json]);

  const confirmationData =
    parsed?.confirmation ?? parsed?.post ?? parsed?.attribution ?? null;
  const isOk = item?.status === "OK" || item?.status === "ALREADY";

  return (
    <SideDrawer
      isOpen={Boolean(evidenceDrawer)}
      onClose={closeEvidenceDrawer}
      title={evidenceDrawer?.title || "执行证据详情"}
      description={evidenceDrawer?.subtitle || "自动化执行上下文与断言验证快照"}
      size="lg"
    >
      {item ? (
        <div className="space-y-4">
          <Tabs
            tabs={EVIDENCE_TABS}
            activeId={tab}
            onChange={setTab}
            variant="underline"
          />

          {tab === "actions" ? (
            timelineSteps.length ? (
              <AgentStepTimeline steps={timelineSteps} />
            ) : (
              <EmptyState
                icon="terminal"
                title="未记录细分步骤"
                description="本次执行由底层 Runner 快速完成或未上报 step trace。"
              />
            )
          ) : null}

          {tab === "confirmation" ? (
            <div className="space-y-4">
              {item.reason && !isOk ? (
                <AlertBanner
                  tone="danger"
                  title="异常 / 失败原因"
                  description={item.reason}
                />
              ) : (
                <AlertBanner
                  tone="success"
                  title={`签到断言通过（状态：${item.status}）`}
                  description="页面或接口返回明确成功判定。"
                />
              )}

              {confirmationData ? (
                <CodeBlock
                  code={JSON.stringify(confirmationData, null, 2)}
                  language="json"
                  filename="confirmation.json"
                  maxHeight="340px"
                />
              ) : null}
            </div>
          ) : null}

          {tab === "attribution" ? (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                <div className="text-[11px] text-zinc-500">执行耗时</div>
                <div className="mt-1 font-mono text-lg font-semibold text-zinc-900 dark:text-zinc-50">
                  {item.latency_ms ?? item.duration_ms ?? 0} ms
                </div>
              </div>
              <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                <div className="text-[11px] text-zinc-500">状态归因</div>
                <div className="mt-1 font-mono text-sm font-semibold text-zinc-900 dark:text-zinc-50">
                  {typeof parsed?.attribution === "string"
                    ? parsed.attribution
                    : item.provider || "runner"}
                </div>
              </div>
              <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                <div className="text-[11px] text-zinc-500">执行引擎 (Provider)</div>
                <div className="mt-1 font-mono text-sm text-zinc-800 dark:text-zinc-200">
                  {item.provider || "auto"}
                </div>
              </div>
              <div className="rounded-xl border border-zinc-200 p-3 dark:border-zinc-800">
                <div className="text-[11px] text-zinc-500">调度阶段 / 记录时间</div>
                <div className="mt-1 font-mono text-xs text-zinc-700 dark:text-zinc-300">
                  {item.stage || "-"} · {item.created_at || "-"}
                </div>
              </div>
            </div>
          ) : null}

          {tab === "json" ? (
            <CodeBlock
              code={rawJsonString}
              language="json"
              filename={`${item.site_name || item.site || "site"}-evidence.json`}
              showLineNumbers
              maxHeight="460px"
            />
          ) : null}
        </div>
      ) : null}
    </SideDrawer>
  );
};
