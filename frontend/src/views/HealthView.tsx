import React, { useMemo } from "react";
import { SiteTileCard } from "../components/SiteTileCard";
import { AlertBanner } from "../components/ui/AlertBanner";
import { EmptyState } from "../components/ui/EmptyState";
import { PageHeader } from "../components/ui/PageHeader";
import {
  SegmentBreakdownBars,
  type SegmentBreakdownItem,
} from "../components/ui/SegmentBreakdownBars";
import { useApp } from "../context/AppContext";
import {
  classifyFailureBucket,
  isFailedTask,
  isManualTask,
  isSafeHttpUrl,
  isSuppressedTask,
} from "../lib/tasks";

const BUCKET_TONES: Record<string, SegmentBreakdownItem["tone"]> = {
  "Cloudflare / 人机验证": "amber",
  "登录态 / 凭据失效": "rose",
  "网络 / 域名不可达": "indigo",
  "页面结构 / 断言变更": "sky",
  其他异常: "rose",
};

export const HealthView: React.FC = () => {
  const {
    state,
    openSiteDrawer,
    runSites,
    toggleComplete,
    showConfirm,
    pushToast,
    busyToggleSites,
    busyRunSites,
  } = useApp();

  const unhealthyTasks = useMemo(
    () =>
      (state?.tasks || []).filter(
        (t) => !isManualTask(t) && (isSuppressedTask(t) || isFailedTask(t)),
      ),
    [state?.tasks],
  );

  const breakdownItems = useMemo<SegmentBreakdownItem[]>(() => {
    const map = new Map<string, number>();
    for (const task of unhealthyTasks) {
      const bucket = classifyFailureBucket(
        task.last_reason || task.site_health_reason,
      );
      map.set(bucket, (map.get(bucket) || 0) + 1);
    }
    return Array.from(map.entries())
      .sort((a, b) => b[1] - a[1])
      .map(([label, value]) => ({
        label,
        value,
        unit: " 站",
        tone: BUCKET_TONES[label] || "rose",
      }));
  }, [unhealthyTasks]);

  const handleRetryAllFailed = async () => {
    const names = unhealthyTasks
      .filter((t) => !isSuppressedTask(t))
      .map((t) => t.name);
    if (!names.length) return;
    const ok = await showConfirm({
      title: "重试异常站点确认",
      description: `确定对当前 ${names.length} 个未熔断的失败站点重新发起签到执行？`,
      confirmText: "立即重试",
      cancelText: "取消",
      tone: "default",
    });
    if (ok) await runSites(names);
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title="健康状态与熔断中心"
        description="按异常类型归因失败原因，识别长期确定性失败熔断站点"
        actions={
          unhealthyTasks.some((t) => !isSuppressedTask(t))
            ? [
                {
                  label: "重试失败站点",
                  variant: "primary",
                  icon: "refresh",
                },
              ]
            : []
        }
        onAction={() => void handleRetryAllFailed()}
      />

      {unhealthyTasks.length === 0 ? (
        <AlertBanner
          tone="success"
          title="全站点健康状况良好"
          description="当前无失败或触发熔断抑制的站点。"
        />
      ) : (
        <AlertBanner
          tone="warning"
          title={`检测到 ${unhealthyTasks.length} 个异常 / 熔断站点`}
          description="连续确定性失败站点会自动触发熔断抑制以节省批量超时预算；可点击卡片查看详细诊断或切换至手动签到。"
        />
      )}

      {breakdownItems.length > 0 ? (
        <SegmentBreakdownBars
          headline={unhealthyTasks.length}
          headlineUnit="个异常站点"
          caption="失败原因聚类分布"
          items={breakdownItems}
        />
      ) : null}

      {unhealthyTasks.length === 0 ? (
        <EmptyState
          icon="check-circle"
          title="全部站点运行健康"
          description="没有任何异常需要干预。"
        />
      ) : (
        <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
          {unhealthyTasks.map((task) => (
            <SiteTileCard
              key={task.name}
              task={task}
              onOpenDetail={(name) => openSiteDrawer(name, "health")}
              onRunSite={(name) => void runSites([name])}
              onToggleComplete={(name) => void toggleComplete(name)}
              toggleBusy={busyToggleSites.has(task.name)}
              runBusy={busyRunSites.has(task.name)}
              onOpenUrl={(name, url) => {
                if (isSafeHttpUrl(url)) {
                  window.open(url, "_blank", "noopener,noreferrer");
                  pushToast(`已在新标签页打开「${name}」`, "info");
                }
              }}
            />
          ))}
        </div>
      )}
    </div>
  );
};
