import React, { useState } from "react";
import { AlertBanner } from "./ui/AlertBanner";
import { ThemeToggle } from "./ui/ThemeToggle";
import { UiIcon } from "./ui/UiIcon";
import { useApp } from "../context/AppContext";

export const AuthGate: React.FC = () => {
  const { authError, unlockLoading, submitUnlock } = useApp();
  const [password, setPassword] = useState("");
  const [showPwd, setShowPwd] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const ok = await submitUnlock(password);
    if (ok) setPassword("");
  };

  return (
    <div className="relative flex min-h-screen items-center justify-center bg-zinc-50 px-4 py-12 dark:bg-zinc-950">
      <div className="absolute right-4 top-4">
        <ThemeToggle storageKey="daily-checkin-theme" />
      </div>

      <div className="w-full max-w-md rounded-2xl border border-zinc-200 bg-white p-7 shadow-xl dark:border-zinc-800 dark:bg-zinc-900">
        <div className="flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-sm">
            <UiIcon name="lock" size={20} />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-zinc-900 dark:text-zinc-50">
              Daily Check-in 中控台
            </h1>
            <p className="text-xs text-zinc-500 dark:text-zinc-400">
              请输入控制台访问密码以解锁实时状态与调度权限
            </p>
          </div>
        </div>

        {authError ? (
          <AlertBanner
            tone="danger"
            title={authError}
            className="mt-5"
          />
        ) : null}

        <form onSubmit={handleSubmit} className="mt-5 space-y-4">
          <div>
            <label
              htmlFor="auth-password-input"
              className="mb-1.5 block text-xs font-medium text-zinc-700 dark:text-zinc-300"
            >
              控制台访问密码
            </label>
            <div className="relative">
              <input
                id="auth-password-input"
                type={showPwd ? "text" : "password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="输入 X-DailyCheckin-Password..."
                autoFocus
                className="w-full rounded-xl border border-zinc-300 bg-white px-3.5 py-2.5 pr-10 text-sm text-zinc-900 placeholder:text-zinc-400 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-500/20 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
              />
              <button
                type="button"
                onClick={() => setShowPwd((v) => !v)}
                aria-label={showPwd ? "隐藏密码" : "显示密码"}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-md p-1 text-zinc-400 hover:text-zinc-600 dark:hover:text-zinc-200"
              >
                <UiIcon name="eye" size={16} />
              </button>
            </div>
          </div>

          <button
            type="submit"
            disabled={unlockLoading || !password.trim()}
            className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white transition-colors hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {unlockLoading ? (
              <UiIcon name="loader" size={16} className="animate-spin" />
            ) : (
              <UiIcon name="zap" size={16} />
            )}
            <span>{unlockLoading ? "正在验证..." : "解锁控制台"}</span>
          </button>
        </form>
      </div>
    </div>
  );
};
