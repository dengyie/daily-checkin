import React from "react";
import { AlertBanner } from "./ui/AlertBanner";
import { UiIcon } from "./ui/UiIcon";

interface ErrorBoundaryState {
  error: Error | null;
}

export class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  ErrorBoundaryState
> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  render() {
    if (this.state.error) {
      return (
        <div className="flex min-h-screen items-center justify-center bg-zinc-50 px-4 dark:bg-zinc-950">
          <div className="w-full max-w-lg space-y-4 rounded-2xl border border-zinc-200 bg-white p-6 shadow-lg dark:border-zinc-800 dark:bg-zinc-900">
            <AlertBanner
              tone="danger"
              title="控制台渲染出现意外异常"
              description={this.state.error.message || "未知运行时错误"}
            />
            <button
              type="button"
              onClick={() => {
                this.setState({ error: null });
                window.location.reload();
              }}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-500"
            >
              <UiIcon name="refresh" size={14} />
              <span>重新加载页面</span>
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
