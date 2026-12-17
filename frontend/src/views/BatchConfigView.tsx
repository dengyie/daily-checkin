import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  fetchConfig,
  testAiChannel,
  testNotifyChannel,
  trackDispatchJob,
  updateConfig,
} from "../api/client";
import AgentModelFallbackList, {
  type FallbackEntry,
} from "../components/ui/AgentModelFallbackList";
import { PageHeader } from "../components/ui/PageHeader";
import { Tabs } from "../components/ui/Tabs";
import { ToggleSwitch } from "../components/ui/ToggleSwitch";
import { UiIcon } from "../components/ui/UiIcon";
import { useApp } from "../context/AppContext";
import { isTruthyConfig } from "../lib/tasks";
import type { SystemConfigs } from "../types/checkin";

const NUMERIC_CONFIG_BOUNDS: Record<string, [number, number, string]> = {
  batch_timeout_s: [60, 7200, "整批运行总超时"],
  site_timeout_s: [10, 600, "单站点执行超时"],
  sso_timeout_s: [5, 300, "OAuth / SSO 登录超时"],
  cf_wait_s: [5, 300, "Cloudflare 等待超时"],
  captcha_wait_s: [5, 300, "人机验证码等待"],
  connect_retries: [0, 10, "网络瞬断重试次数"],
  ai_auto_retry_max: [1, 10, "AI 自动重试上限"],
};

const DEFAULT_CONFIGS: SystemConfigs = {
  schedule_cron_time: "08:10",
  batch_timeout_s: "7200",
  site_timeout_s: "60",
  sso_timeout_s: "45",
  cf_wait_s: "80",
  captcha_wait_s: "40",
  connect_retries: "3",
  tg_notify_enabled: "false",
  tg_bot_token: "",
  tg_chat_id: "",
  tg_notify_policy: "all",
  ai_inspector_enabled: "false",
  ai_inspector_policy: "on_failure",
  ai_inspector_base_url: "",
  ai_inspector_api_key: "",
  ai_inspector_model: "gpt-4o-mini",
  ai_inspector_fallback_enabled: "false",
  ai_inspector_fallback_base_url: "",
  ai_inspector_fallback_api_key: "",
  ai_inspector_fallback_model: "gpt-4o-mini",
  ai_auto_retry_enabled: "true",
  ai_auto_retry_max: "3",
};

export const BatchConfigView: React.FC = () => {
  const { refreshState, pushToast, isSessionLocked } = useApp();
  const unmountedRef = useRef(false);

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
    };
  }, []);

  const [activeTab, setActiveTab] = useState("schedule");
  const [configs, setConfigs] = useState<SystemConfigs>(DEFAULT_CONFIGS);
  const [loadingCfg, setLoadingCfg] = useState(true);
  const [saving, setSaving] = useState(false);

  const [showPrimaryKey, setShowPrimaryKey] = useState(false);
  const [showFallbackKey, setShowFallbackKey] = useState(false);
  const [showTgToken, setShowTgToken] = useState(false);

  const [testingPrimary, setTestingPrimary] = useState(false);
  const [primaryTestMsg, setPrimaryTestMsg] = useState<{
    ok: boolean;
    text: string;
  } | null>(null);
  const [testingFallback, setTestingFallback] = useState(false);
  const [fallbackTestMsg, setFallbackTestMsg] = useState<{
    ok: boolean;
    text: string;
  } | null>(null);
  const [testingTg, setTestingTg] = useState(false);

  const loadConfigs = useCallback(async () => {
    setLoadingCfg(true);
    try {
      const res = await fetchConfig();
      if (res?.configs) {
        setConfigs({ ...DEFAULT_CONFIGS, ...res.configs });
      }
    } catch (err) {
      pushToast(
        `读取系统配置失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      setLoadingCfg(false);
    }
  }, [pushToast]);

  useEffect(() => {
    void loadConfigs();
  }, [loadConfigs]);

  const setField = (key: keyof SystemConfigs, val: string) => {
    setConfigs((prev) => ({ ...prev, [key]: val }));
  };

  const fallbackChain = useMemo<FallbackEntry[]>(() => {
    const list: FallbackEntry[] = [
      {
        id: "primary",
        model: configs.ai_inspector_model || "gpt-4o-mini",
        provider: configs.ai_inspector_base_url
          ? "Primary API"
          : "Primary (未配置)",
        health:
          configs.ai_inspector_base_url && configs.ai_inspector_api_key
            ? "healthy"
            : "degraded",
        condition: "主用质检渠道",
      },
    ];
    if (isTruthyConfig(configs.ai_inspector_fallback_enabled, false)) {
      list.push({
        id: "fallback",
        model: configs.ai_inspector_fallback_model || "gpt-4o-mini",
        provider: configs.ai_inspector_fallback_base_url
          ? "Fallback API"
          : "Fallback (未配置)",
        health:
          configs.ai_inspector_fallback_base_url &&
          configs.ai_inspector_fallback_api_key
            ? "healthy"
            : "down",
        condition: "主渠道报错 / 限流时自动接管",
      });
    }
    return list;
  }, [
    configs.ai_inspector_model,
    configs.ai_inspector_base_url,
    configs.ai_inspector_api_key,
    configs.ai_inspector_fallback_enabled,
    configs.ai_inspector_fallback_model,
    configs.ai_inspector_fallback_base_url,
    configs.ai_inspector_fallback_api_key,
  ]);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    for (const [key, [minV, maxV, label]] of Object.entries(
      NUMERIC_CONFIG_BOUNDS,
    )) {
      const raw = String(configs[key] ?? "").trim();
      const parsed = Number(raw);
      if (!raw || !Number.isInteger(parsed) || parsed < minV || parsed > maxV) {
        pushToast(`${label} 必须为 ${minV}–${maxV} 之间的整数`, "error");
        return;
      }
    }

    setSaving(true);
    try {
      const res = await updateConfig(configs);
      if (res.ok) {
        if (res.queued && res.mode === "remote") {
          pushToast(
            `已发布配置更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行...`,
            "info",
          );
          const settled = await trackDispatchJob(
            res.job_id,
            () => refreshState(true, true),
            20000,
            { shouldStop: () => unmountedRef.current || isSessionLocked() },
          );
          if (unmountedRef.current) return;
          if (settled?.status === "done") {
            pushToast("批次调度与全局配置已在节点生效！", "success");
            await loadConfigs();
          } else if (settled) {
            pushToast(
              `节点更新配置失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
              "error",
            );
          } else {
            pushToast(
              `作业 #${res.job_id} 仍在节点执行，当前修改保留，请稍后点击重置刷新确认。`,
              "warning",
            );
          }
        } else {
          if (unmountedRef.current) return;
          pushToast("批次调度与全局配置已成功保存！", "success");
          await loadConfigs();
        }
      }
    } catch (err) {
      if (unmountedRef.current) return;
      pushToast(
        `保存配置失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      if (!unmountedRef.current) {
        setSaving(false);
      }
    }
  };

  const handleTestPrimaryAi = async () => {
    const baseUrl = (configs.ai_inspector_base_url || "").trim();
    const apiKey = (configs.ai_inspector_api_key || "").trim();
    const model = (configs.ai_inspector_model || "gpt-4o-mini").trim();
    if (!baseUrl || !apiKey) {
      pushToast("请先填写主用 AI Base URL 与 API Key", "error");
      return;
    }
    setTestingPrimary(true);
    setPrimaryTestMsg(null);
    try {
      const res = await testAiChannel({
        ai_inspector_base_url: baseUrl,
        ai_inspector_api_key: apiKey,
        ai_inspector_model: model,
      });
      if (res.ok) {
        pushToast(`AI 模型连通性测试成功 (${res.latency_ms}ms)！`, "success");
        setPrimaryTestMsg({
          ok: true,
          text: `连通成功 (${res.latency_ms}ms) · 响应: "${res.sample_reply || "ok"}"`,
        });
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "连通失败";
      pushToast(`AI 连通性测试失败: ${msg}`, "error");
      setPrimaryTestMsg({ ok: false, text: `失败: ${msg}` });
    } finally {
      setTestingPrimary(false);
    }
  };

  const handleTestFallbackAi = async () => {
    const baseUrl = (configs.ai_inspector_fallback_base_url || "").trim();
    const apiKey = (configs.ai_inspector_fallback_api_key || "").trim();
    const model = (configs.ai_inspector_fallback_model || "gpt-4o-mini").trim();
    if (!baseUrl || !apiKey) {
      pushToast("请先填写备用渠道 Base URL 与 API Key", "error");
      return;
    }
    setTestingFallback(true);
    setFallbackTestMsg(null);
    try {
      const res = await testAiChannel({
        channel_name: "Fallback 备用渠道",
        base_url: baseUrl,
        api_key: apiKey,
        model,
      });
      if (res.ok) {
        pushToast(`备用渠道连通性测试成功 (${res.latency_ms}ms)！`, "success");
        setFallbackTestMsg({
          ok: true,
          text: `连通成功 (${res.latency_ms}ms) · 响应: "${res.sample_reply || "ok"}"`,
        });
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "连通失败";
      pushToast(`备用渠道测试失败: ${msg}`, "error");
      setFallbackTestMsg({ ok: false, text: `失败: ${msg}` });
    } finally {
      setTestingFallback(false);
    }
  };

  const handleTestTg = async () => {
    const token = (configs.tg_bot_token || "").trim();
    const chatId = (configs.tg_chat_id || "").trim();
    if (!token || !chatId) {
      pushToast("请先填写 TG Bot Token 与 Chat ID", "error");
      return;
    }
    setTestingTg(true);
    try {
      const res = await testNotifyChannel({
        tg_bot_token: token,
        tg_chat_id: chatId,
      });
      if (res.ok) {
        pushToast("Telegram 测试通知已成功送达！请前往 TG 查收", "success");
      }
    } catch (err) {
      pushToast(
        `测试推送失败: ${err instanceof Error ? err.message : "未知错误"}`,
        "error",
      );
    } finally {
      setTestingTg(false);
    }
  };

  return (
    <form onSubmit={(e) => void handleSave(e)} className="space-y-6">
      <PageHeader
        title="批次调度与全局配置"
        description="统一管理定时任务、超时预算、AI 质检双渠道容灾及 Telegram 推送通知"
        actions={[
          { label: "重置刷新", variant: "secondary", icon: "refresh" },
        ]}
        onAction={() => void loadConfigs()}
      />

      <Tabs
        tabs={[
          { id: "schedule", label: "调度与超时预算", icon: "clock" },
          { id: "ai", label: "AI 质检与容灾链路", icon: "sparkles" },
          { id: "notify", label: "Telegram 通知", icon: "bell" },
        ]}
        activeId={activeTab}
        onChange={setActiveTab}
        variant="pills"
      />

      {loadingCfg ? (
        <div className="flex items-center gap-2 rounded-xl border border-zinc-200 bg-white p-8 text-xs text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900">
          <UiIcon name="loader" size={16} className="animate-spin" />
          <span>正在加载数据库实时配置...</span>
        </div>
      ) : null}

      {/* Panel 1: Schedule & Timeouts */}
      {!loadingCfg && activeTab === "schedule" ? (
        <div className="grid grid-cols-1 gap-4 rounded-xl border border-zinc-200 bg-white p-6 sm:grid-cols-2 lg:grid-cols-3 dark:border-zinc-800 dark:bg-zinc-900">
          {[
            {
              key: "schedule_cron_time" as const,
              label: "每日自动签到时刻",
              placeholder: "08:10",
              hint: "仅作面板记录展示；实际调度仍以 macOS launchd / Windows 任务计划为准。",
            },
            {
              key: "batch_timeout_s" as const,
              label: "整批运行总超时 (秒)",
              placeholder: "7200",
            },
            {
              key: "site_timeout_s" as const,
              label: "单站点执行超时 (秒)",
              placeholder: "60",
            },
            {
              key: "sso_timeout_s" as const,
              label: "OAuth / SSO 登录超时 (秒)",
              placeholder: "45",
            },
            {
              key: "cf_wait_s" as const,
              label: "Cloudflare 等待超时 (秒)",
              placeholder: "80",
            },
            {
              key: "captcha_wait_s" as const,
              label: "人机验证码等待 (秒)",
              placeholder: "40",
            },
            {
              key: "connect_retries" as const,
              label: "网络瞬断重试次数",
              placeholder: "3",
            },
          ].map((field) => (
            <div key={field.key}>
              <label
                htmlFor={`cfg-${field.key}`}
                className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
              >
                {field.label}
              </label>
              <input
                id={`cfg-${field.key}`}
                type="text"
                value={configs[field.key] || ""}
                onChange={(e) => setField(field.key, e.target.value)}
                placeholder={field.placeholder}
                className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
              {"hint" in field && field.hint ? (
                <p className="mt-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                  {field.hint}
                </p>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      {/* Panel 2: AI Inspector & Fallback Chain */}
      {!loadingCfg && activeTab === "ai" ? (
        <div className="space-y-6">
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
            <div className="space-y-4 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
              <ToggleSwitch
                checked={isTruthyConfig(configs.ai_inspector_enabled, false)}
                onChange={(checked) =>
                  setField("ai_inspector_enabled", checked ? "true" : "false")
                }
                label="启用 AI 批次质检引擎"
                description="批次完成后自动调用大模型归因失败原因并提出修复建议。"
              />

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="cfg-ai-policy"
                    className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                  >
                    触发策略
                  </label>
                  <select
                    id="cfg-ai-policy"
                    value={configs.ai_inspector_policy}
                    onChange={(e) =>
                      setField("ai_inspector_policy", e.target.value)
                    }
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  >
                    <option value="on_failure">仅存在失败站点时触发</option>
                    <option value="always">每次全量批次后触发</option>
                  </select>
                </div>

                <div>
                  <label
                    htmlFor="cfg-ai-retry-max"
                    className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                  >
                    AI 自动重试上限
                  </label>
                  <input
                    id="cfg-ai-retry-max"
                    type="number"
                    min={1}
                    max={10}
                    value={configs.ai_auto_retry_max}
                    onChange={(e) =>
                      setField("ai_auto_retry_max", e.target.value)
                    }
                    className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  />
                </div>
              </div>

              <ToggleSwitch
                checked={isTruthyConfig(configs.ai_auto_retry_enabled, true)}
                onChange={(checked) =>
                  setField("ai_auto_retry_enabled", checked ? "true" : "false")
                }
                label="允许瞬态抖动自动重试"
                description="当 AI 判定为 transient_flake 时自动调度重签。"
              />
            </div>

            <AgentModelFallbackList
              title="AI 质检模型容灾链路"
              description="主用渠道不可用时自动无缝降级至备用渠道"
              entries={fallbackChain}
              primaryId="primary"
            />
          </div>

          <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
            {/* Primary Channel */}
            <div className="space-y-3 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
              <h3 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                主用模型渠道 (Primary)
              </h3>
              <div>
                <label
                  htmlFor="cfg-ai-url"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  Base URL
                </label>
                <input
                  id="cfg-ai-url"
                  type="text"
                  value={configs.ai_inspector_base_url}
                  onChange={(e) =>
                    setField("ai_inspector_base_url", e.target.value)
                  }
                  placeholder="https://api.openai.com/v1"
                  className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div>
                <label
                  htmlFor="cfg-ai-key"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  API Key
                </label>
                <div className="flex gap-2">
                  <input
                    id="cfg-ai-key"
                    type={showPrimaryKey ? "text" : "password"}
                    value={configs.ai_inspector_api_key}
                    onChange={(e) =>
                      setField("ai_inspector_api_key", e.target.value)
                    }
                    className="flex-1 rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  />
                  <button
                    type="button"
                    onClick={() => setShowPrimaryKey((v) => !v)}
                    aria-label="切换显示主用 Key"
                    className="rounded-lg border border-zinc-200 px-2.5 text-zinc-600 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
                  >
                    <UiIcon name="eye" size={14} />
                  </button>
                </div>
              </div>
              <div>
                <label
                  htmlFor="cfg-ai-model"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  Model 名称
                </label>
                <input
                  id="cfg-ai-model"
                  type="text"
                  value={configs.ai_inspector_model}
                  onChange={(e) =>
                    setField("ai_inspector_model", e.target.value)
                  }
                  className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div className="flex flex-wrap items-center gap-3 pt-1">
                <button
                  type="button"
                  disabled={testingPrimary}
                  onClick={() => void handleTestPrimaryAi()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
                >
                  <UiIcon
                    name={testingPrimary ? "loader" : "zap"}
                    size={13}
                    className={testingPrimary ? "animate-spin" : ""}
                  />
                  <span>{testingPrimary ? "测试中..." : "测试主用连通性"}</span>
                </button>
                {primaryTestMsg ? (
                  <span
                    className={`font-mono text-xs ${
                      primaryTestMsg.ok
                        ? "text-emerald-600 dark:text-emerald-400"
                        : "text-rose-600 dark:text-rose-400"
                    }`}
                  >
                    {primaryTestMsg.text}
                  </span>
                ) : null}
              </div>
            </div>

            {/* Fallback Channel */}
            <div className="space-y-3 rounded-xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
                  备用容灾渠道 (Fallback)
                </h3>
                <ToggleSwitch
                  size="sm"
                  checked={isTruthyConfig(configs.ai_inspector_fallback_enabled, false)}
                  onChange={(checked) =>
                    setField(
                      "ai_inspector_fallback_enabled",
                      checked ? "true" : "false",
                    )
                  }
                />
              </div>
              <div>
                <label
                  htmlFor="cfg-fb-url"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  Fallback Base URL
                </label>
                <input
                  id="cfg-fb-url"
                  type="text"
                  value={configs.ai_inspector_fallback_base_url}
                  onChange={(e) =>
                    setField("ai_inspector_fallback_base_url", e.target.value)
                  }
                  className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div>
                <label
                  htmlFor="cfg-fb-key"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  Fallback API Key
                </label>
                <div className="flex gap-2">
                  <input
                    id="cfg-fb-key"
                    type={showFallbackKey ? "text" : "password"}
                    value={configs.ai_inspector_fallback_api_key}
                    onChange={(e) =>
                      setField("ai_inspector_fallback_api_key", e.target.value)
                    }
                    className="flex-1 rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                  />
                  <button
                    type="button"
                    onClick={() => setShowFallbackKey((v) => !v)}
                    aria-label="切换显示备用 Key"
                    className="rounded-lg border border-zinc-200 px-2.5 text-zinc-600 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
                  >
                    <UiIcon name="eye" size={14} />
                  </button>
                </div>
              </div>
              <div>
                <label
                  htmlFor="cfg-fb-model"
                  className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
                >
                  Fallback Model 名称
                </label>
                <input
                  id="cfg-fb-model"
                  type="text"
                  value={configs.ai_inspector_fallback_model}
                  onChange={(e) =>
                    setField("ai_inspector_fallback_model", e.target.value)
                  }
                  className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
                />
              </div>
              <div className="flex flex-wrap items-center gap-3 pt-1">
                <button
                  type="button"
                  disabled={testingFallback}
                  onClick={() => void handleTestFallbackAi()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
                >
                  <UiIcon
                    name={testingFallback ? "loader" : "zap"}
                    size={13}
                    className={testingFallback ? "animate-spin" : ""}
                  />
                  <span>
                    {testingFallback ? "测试中..." : "测试备用连通性"}
                  </span>
                </button>
                {fallbackTestMsg ? (
                  <span
                    className={`font-mono text-xs ${
                      fallbackTestMsg.ok
                        ? "text-emerald-600 dark:text-emerald-400"
                        : "text-rose-600 dark:text-rose-400"
                    }`}
                  >
                    {fallbackTestMsg.text}
                  </span>
                ) : null}
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {/* Panel 3: Telegram Notification */}
      {!loadingCfg && activeTab === "notify" ? (
        <div className="max-w-2xl space-y-4 rounded-xl border border-zinc-200 bg-white p-6 dark:border-zinc-800 dark:bg-zinc-900">
          <ToggleSwitch
            checked={isTruthyConfig(configs.tg_notify_enabled, true)}
            onChange={(checked) =>
              setField("tg_notify_enabled", checked ? "true" : "false")
            }
            label="启用 Telegram Bot 通知推送"
            description="批次完成后向指定群组/私聊推送汇总简报及失败告警。"
          />

          <div>
            <label
              htmlFor="cfg-tg-policy"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              推送触发策略
            </label>
            <select
              id="cfg-tg-policy"
              value={configs.tg_notify_policy}
              onChange={(e) => setField("tg_notify_policy", e.target.value)}
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            >
              <option value="all">每次批次完成都推送</option>
              <option value="on_failure">仅存在失败时推送</option>
            </select>
          </div>

          <div>
            <label
              htmlFor="cfg-tg-token"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              TG Bot Token
            </label>
            <div className="flex gap-2">
              <input
                id="cfg-tg-token"
                type={showTgToken ? "text" : "password"}
                value={configs.tg_bot_token}
                onChange={(e) => setField("tg_bot_token", e.target.value)}
                className="flex-1 rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
              <button
                type="button"
                onClick={() => setShowTgToken((v) => !v)}
                aria-label="切换显示 Bot Token"
                className="rounded-lg border border-zinc-200 px-2.5 text-zinc-600 hover:bg-zinc-100 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-zinc-800"
              >
                <UiIcon name="eye" size={14} />
              </button>
            </div>
          </div>

          <div>
            <label
              htmlFor="cfg-tg-chat"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              TG Chat ID
            </label>
            <input
              id="cfg-tg-chat"
              type="text"
              value={configs.tg_chat_id}
              onChange={(e) => setField("tg_chat_id", e.target.value)}
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 font-mono text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
          </div>

          <button
            type="button"
            disabled={testingTg}
            onClick={() => void handleTestTg()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 px-3 py-2 text-xs font-medium text-zinc-700 hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:text-zinc-200 dark:hover:bg-zinc-800"
          >
            <UiIcon
              name={testingTg ? "loader" : "send"}
              size={13}
              className={testingTg ? "animate-spin" : ""}
            />
            <span>{testingTg ? "推送测试中..." : "发送 Telegram 测试消息"}</span>
          </button>
        </div>
      ) : null}

      <div className="flex items-center justify-end gap-3 border-t border-zinc-200 pt-4 dark:border-zinc-800">
        <button
          type="submit"
          disabled={saving || loadingCfg}
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-5 py-2.5 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
        >
          <UiIcon
            name={saving ? "loader" : "check"}
            size={14}
            className={saving ? "animate-spin" : ""}
          />
          <span>{saving ? "正在保存并下发..." : "保存全部配置"}</span>
        </button>
      </div>
    </form>
  );
};
