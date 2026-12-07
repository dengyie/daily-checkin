import React from "react";
import { ToastStack, type ToastItem } from "./ui/ToastStack";
import { useApp } from "../context/AppContext";

export const AppToasts: React.FC = () => {
  const { toasts, dismissToast } = useApp();

  const stickyToasts: ToastItem[] = toasts
    .filter((t) => t.type === "success" || t.type === "error")
    .map((t) => ({ id: t.id, message: t.message, type: t.type }));

  const transientToasts: ToastItem[] = toasts
    .filter((t) => t.type === "info" || t.type === "warning")
    .map((t) => ({ id: t.id, message: t.message, type: t.type }));

  return (
    <div
      className="fixed bottom-4 right-4 z-[60] flex max-w-sm flex-col gap-2 pointer-events-none"
      data-app-toasts
    >
      {transientToasts.length > 0 && (
        <div className="pointer-events-auto">
          <ToastStack
            toasts={transientToasts}
            duration={3500}
            onDismiss={(id) => dismissToast(id)}
            className="!static !z-auto"
          />
        </div>
      )}
      {stickyToasts.length > 0 && (
        <div className="pointer-events-auto">
          <ToastStack
            toasts={stickyToasts}
            duration={0}
            onDismiss={(id) => dismissToast(id)}
            className="!static !z-auto"
          />
        </div>
      )}
    </div>
  );
};
