import React, { useState } from "react";
import { bindCredential, trackDispatchJob } from "../api/client";
import { useApp } from "../context/AppContext";
import { buildCredentialPayload } from "../lib/tasks";
import { EmptyState } from "../components/ui/EmptyState";
import { PageHeader } from "../components/ui/PageHeader";
import { Tag } from "../components/ui/Tag";
import { UiIcon } from "../components/ui/UiIcon";
import type { CredentialRow } from "../types/checkin";

export const CredentialsView: React.FC = () => {
  const { state, pushToast, refreshState, isSessionLocked, removeCredential } =
    useApp();
  const credentials = (state?.credentials || []).slice().sort((a, b) =>
    (a.site || "").localeCompare(b.site || ""),
  );

  const [site, setSite] = useState("");
  const [kind, setKind] = useState("token");
  const [account, setAccount] = useState("");
  const [secret, setSecret] = useState("");
  const [label, setLabel] = useState("");
  const [saving, setSaving] = useState(false);

  const resetForm = () => {
    setSite("");
    setAccount("");
    setSecret("");
    setLabel("");
  };

  const handleBind = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const payload = buildCredentialPayload({
        site,
        kind,
        account,
        secret,
        label,
      });
      const res = await bindCredential(payload);
      resetForm();
      await refreshState(true, true);
      if (res.queued && res.mode === "remote") {
        pushToast(
          `已发布凭据保存指令至节点 ${res.node || "mac"}（作业 #${res.job_id}）...`,
          "info",
        );
        const settled = await trackDispatchJob(
          res.job_id,
          () => refreshState(true, true),
          20000,
          { shouldStop: () => isSessionLocked() },
        );
        if (settled?.status === "done") {
          pushToast("凭据已保存到节点 Keychain", "success");
        } else if (settled) {
          pushToast(
            `节点保存凭据失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
            "error",
          );
        } else {
          pushToast(`作业 #${res.job_id} 仍在执行，凭据稍后生效`, "warning");
        }
      } else {
        pushToast("凭据已安全保存到 Keychain", "success");
      }
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "保存凭据失败", "error");
    } finally {
      setSaving(false);
    }
  };

  const credRows = (credentials: CredentialRow[]) =>
    credentials.map((cred) => (
      <tr key={cred.ref} className="border-t border-zinc-200 dark:border-zinc-800">
      <td className="px-3 py-2 font-mono text-[11px] text-zinc-700 dark:text-zinc-300">
          {cred.ref}
        </td>
        <td className="px-3 py-2">
          <Tag label={cred.kind} tone="indigo" size="sm" />
        </td>
        <td className="px-3 py-2 text-xs text-zinc-600 dark:text-zinc-300">
          {cred.label || "默认主账号"}
        </td>
        <td className="px-3 py-2 font-mono text-[11px] text-zinc-500 dark:text-zinc-400">
          {cred.updated_at || "-"}
        </td>
        <td className="px-3 py-2 text-right">
          <button
            type="button"
            onClick={() => void removeCredential(cred.ref, cred.site)}
            className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 px-2.5 py-1 text-[11px] font-medium text-zinc-700 hover:bg-rose-50 dark:border-zinc-700 dark:text-zinc-300 dark:hover:bg-rose-900/20"
          >
            <UiIcon name="trash" size={12} />
            删除
          </button>
        </td>
      </tr>
    ));

  return (
    <div className="space-y-5">
      <PageHeader
        title="凭据保险箱"
        description="集中管理签到站点在节点 Keychain 中的凭据绑定：新增 / 删除密码型、Token 型与 Cookie 型凭据"
        tabs={[{ label: "已绑定凭据", count: credentials.length }]}
      />

      {credentials.length === 0 ? (
        <EmptyState
          icon="lock"
          title="暂无凭据绑定"
          description="下方表单为站点绑定 Keychain 凭据，自动签到将据此读取密钥"
        />
      ) : (
        <div className="rounded-xl border border-zinc-200 dark:border-zinc-800 overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-zinc-200 dark:border-zinc-800 bg-zinc-50 dark:bg-zinc-900">
                <th className="px-3 py-2 font-medium text-zinc-500 dark:text-zinc-400">Keychain REF</th>
                <th className="px-3 py-2 font-medium text-zinc-500 dark:text-zinc-400">凭据类型</th>
                <th className="px-3 py-2 font-medium text-zinc-500 dark:text-zinc-400">备注标签</th>
                <th className="px-3 py-2 font-medium text-zinc-500 dark:text-zinc-400">最后更新</th>
                <th className="px-3 py-2 text-right font-medium text-zinc-500 dark:text-zinc-400">操作</th>
              </tr>
            </thead>
            <tbody>{credRows(credentials)}</tbody>
          </table>
        </div>
      )}

      <section className="space-y-3 rounded-xl border border-zinc-200 p-4 dark:border-zinc-800">
        <div className="text-xs font-semibold text-zinc-900 dark:text-zinc-100">
          绑定新凭据到系统 Keychain
        </div>
        <form onSubmit={(e) => void handleBind(e)} className="space-y-3">
          <div>
            <label
              htmlFor="cred-site"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              签到站名称 *
            </label>
            <input
              id="cred-site"
              type="text"
              value={site}
              onChange={(e) => setSite(e.target.value)}
              required
              placeholder="例如: alpha-api"
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
            />
          </div>

          <div>
            <label
              htmlFor="cred-kind"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              凭据类型
            </label>
            <select
              id="cred-kind"
              value={kind}
              onChange={(e) => setKind(e.target.value)}
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
            >
              <option value="token">API Token / Bearer</option>
              <option value="cookie">Cookie 字符串</option>
              <option value="password">账号密码组合 (Password)</option>
            </select>
          </div>

          {kind === "password" ? (
            <div id="cred-account-row">
              <label
                htmlFor="cred-account"
                className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
              >
                登录账号 / 邮箱 *
              </label>
              <input
                id="cred-account"
                type="text"
                value={account}
                onChange={(e) => setAccount(e.target.value)}
                required
                placeholder="输入登录账号..."
                className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
              />
            </div>
          ) : null}

          <div>
            <label
              htmlFor="cred-secret"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              {kind === "password"
                ? "登录密码 *"
                : kind === "cookie"
                  ? "Cookie 值 *"
                  : "Token 密钥 *"}
            </label>
            <input
              id="cred-secret"
              type="password"
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
              required
              placeholder="输入密钥内容..."
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
            />
          </div>

          <div>
            <label
              htmlFor="cred-label"
              className="mb-1 block text-xs text-zinc-600 dark:text-zinc-400"
            >
              备注标签 (可选)
            </label>
            <input
              id="cred-label"
              type="text"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder="例如: 主账号"
              className="w-full rounded-lg border border-zinc-200 bg-white px-3 py-2 text-xs text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
            />
          </div>

          <button
            type="submit"
            disabled={saving}
            className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
          >
            <UiIcon name="lock" size={13} />
            <span>{saving ? "正在保存..." : "保存并绑定凭据"}</span>
          </button>
        </form>
      </section>
    </div>
  );
};
