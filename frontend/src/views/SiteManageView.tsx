import React, { useEffect, useMemo, useRef, useState } from "react";
import { createTask, trackDispatchJob } from "../api/client";
import { TagsPicker } from "../components/TagsPicker";
import { AlertBanner } from "../components/ui/AlertBanner";
import { PageHeader } from "../components/ui/PageHeader";
import { UiIcon } from "../components/ui/UiIcon";
import { useApp } from "../context/AppContext";
import {
  getAllKnownTags,
  isSafeHttpUrl,
  normalizeTagsForMode,
} from "../lib/tasks";

export const SiteManageView: React.FC = () => {
  const { state, refreshState, pushToast, setActiveView } = useApp();
  const knownTags = useMemo(
    () => getAllKnownTags(state?.tasks || []),
    [state?.tasks],
  );

  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [provider, setProvider] = useState("auto");
  const [checkinMode, setCheckinMode] = useState<"auto" | "manual">("auto");
  const [tags, setTags] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanName = name.trim();
    const cleanUrl = url.trim();
    if (!cleanName || !cleanUrl) {
      pushToast("请填写站点名称与目标 URL", "error");
      return;
    }
    if (!isSafeHttpUrl(cleanUrl)) {
      pushToast("签到入口 URL 必须以 http:// 或 https:// 开头", "error");
      return;
    }

    setSubmitting(true);
    try {
      const cleanTags = normalizeTagsForMode(tags, checkinMode);
      const res = await createTask({
        name: cleanName,
        url: cleanUrl,
        provider: provider.trim() || "auto",
        checkin_mode: checkinMode,
        tags: cleanTags,
      });

      setName("");
      setUrl("");
      setProvider("auto");
      setTags([]);

      await refreshState(true, true);

      let completed = true;
      if (res.queued && res.mode === "remote") {
        pushToast(
          `已发布新增站点指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行...`,
          "info",
        );
        const settled = await trackDispatchJob(
          res.job_id,
          () => refreshState(true, true),
          20000,
        );
        if (settled?.status === "done") {
          pushToast(`站点「${cleanName}」已在节点创建并同步至看板！`, "success");
        } else if (settled) {
          completed = false;
          pushToast(
            `节点创建站点失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
            "error",
          );
        } else {
          completed = false;
          pushToast(
            `作业 #${res.job_id} 仍在节点执行，站点稍后会出现在列表`,
            "warning",
          );
        }
      } else {
        pushToast(`站点「${cleanName}」已成功配置并保存到今日待办！`, "success");
      }

      if (mountedRef.current && completed) {
        setActiveView(checkinMode === "manual" ? "manual" : "tasks");
      }
    } catch (err) {
      pushToast(
        `保存失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      if (mountedRef.current) setSubmitting(false);
    }
  };

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <PageHeader
        title="新增签到站点"
        description="注册新的自动或手动签到站点，配置标签并同步至系统调度库"
      />

      <AlertBanner
        tone="info"
        title="签到模式说明"
        description="选择「自动签到」时将自动剥离 manual 标签；含强人机验证或需手工确认的站点请选择「手动签到」。"
      />

      <form
        onSubmit={(e) => void handleSubmit(e)}
        className="space-y-4 rounded-xl border border-zinc-200 bg-white p-6 dark:border-zinc-800 dark:bg-zinc-900"
      >
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="new-site-name"
              className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
            >
              站点名称 *
            </label>
            <input
              id="new-site-name"
              type="text"
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="例如: linuxdo / new-api-demo"
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>

          <div>
            <label
              htmlFor="new-site-provider"
              className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
            >
              自动化引擎 (Provider)
            </label>
            <input
              id="new-site-provider"
              type="text"
              value={provider}
              onChange={(e) => setProvider(e.target.value)}
              placeholder="auto / newapi / discourse / ..."
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>
        </div>

        <div>
          <label
            htmlFor="new-site-url"
            className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
          >
            签到入口 URL *
          </label>
          <input
            id="new-site-url"
            type="url"
            required
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://example.com/checkin"
            className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
          />
        </div>

        <div>
          <label
            htmlFor="new-site-checkin-mode"
            className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
          >
            签到模式
          </label>
          <select
            id="new-site-checkin-mode"
            value={checkinMode}
            onChange={(e) => {
              const mode = e.target.value as "auto" | "manual";
              setCheckinMode(mode);
              if (mode === "auto") {
                setTags((prev) => prev.filter((t) => t !== "manual"));
              }
            }}
            className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
          >
            <option value="auto">自动签到 (08:10 定时批次自动执行)</option>
            <option value="manual">手动签到 (专属人工池 · 自动批次跳过)</option>
          </select>
        </div>

        <div>
          <div className="mb-1.5 text-xs font-medium text-zinc-700 dark:text-zinc-300">
            站点标签 (Tags)
          </div>
          <TagsPicker knownTags={knownTags} value={tags} onChange={setTags} />
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-zinc-100 pt-4 dark:border-zinc-800">
          <button
            type="button"
            onClick={() => setActiveView("tasks")}
            className="rounded-lg border border-zinc-200 px-3.5 py-2 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
          >
            返回站点列表
          </button>
          <button
            type="submit"
            disabled={submitting}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            <UiIcon
              name={submitting ? "loader" : "plus"}
              size={13}
              className={submitting ? "animate-spin" : ""}
            />
            <span>{submitting ? "正在注册..." : "保存并注册站点"}</span>
          </button>
        </div>
      </form>
    </div>
  );
};
