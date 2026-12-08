import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ApiError,
  deleteCredential,
  deleteSite,
  fetchState,
  registerAuthHandlers,
  setClientCsrf,
  setStoredPassword,
  toggleTaskComplete,
  trackDispatchJob,
  triggerRun,
  unlockWithPassword,
} from "../api/client";
import {
  computeTaskStats,
  getTodayString,
  inferToastType,
  isDoneTask,
  type TaskStats,
} from "../lib/tasks";
import type {
  AppToast,
  RunItem,
  RunRecord,
  SystemState,
  TaskSortMode,
  TaskStatusFilter,
  ViewId,
} from "../types/checkin";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";

const VALID_VIEWS = new Set<ViewId>([
  "overview",
  "tasks",
  "manual",
  "history",
  "queue",
  "health",
  "site-manage",
  "credentials",
  "batch-config",
]);

function parseHashView(): ViewId {
  if (typeof window === "undefined") return "overview";
  const raw = window.location.hash.replace(/^#\/?/, "") as ViewId;
  return VALID_VIEWS.has(raw) ? raw : "overview";
}

export interface ConfirmOptions {
  title: string;
  description: string;
  confirmText?: string;
  cancelText?: string;
  tone?: "danger" | "warning" | "default";
}

export interface SiteDrawerTarget {
  siteName: string;
  initialTab?: "config" | "credentials" | "balance" | "health" | "history";
}

export interface EvidenceDrawerTarget {
  title: string;
  subtitle: string;
  item: RunItem;
  run?: RunRecord;
}

interface AppContextValue {
  state: SystemState | null;
  stats: TaskStats;
  loading: boolean;
  refreshing: boolean;
  apiOnline: boolean;
  authLocked: boolean;
  authError: string;
  unlockLoading: boolean;
  activeView: ViewId;
  setActiveView: (view: ViewId) => void;
  tasksStatusFilter: TaskStatusFilter;
  setTasksStatusFilter: (filter: TaskStatusFilter) => void;
  tasksNodeFilter: string;
  setTasksNodeFilter: (node: string) => void;
  tasksSort: TaskSortMode;
  setTasksSort: (sort: TaskSortMode) => void;
  jumpToBalanceTasks: () => void;
  siteDrawer: SiteDrawerTarget | null;
  openSiteDrawer: (
    siteName: string,
    initialTab?: SiteDrawerTarget["initialTab"],
  ) => void;
  closeSiteDrawer: () => void;
  evidenceDrawer: EvidenceDrawerTarget | null;
  openEvidenceDrawer: (target: EvidenceDrawerTarget) => void;
  closeEvidenceDrawer: () => void;
  commandOpen: boolean;
  setCommandOpen: React.Dispatch<React.SetStateAction<boolean>>;
  confirmOpen: boolean;
  isSessionLocked: () => boolean;
  toasts: AppToast[];
  pushToast: (
    message: string,
    type?: "success" | "error" | "warning" | "info",
  ) => void;
  dismissToast: (id: string | number, force?: boolean) => void;
  showConfirm: (opts: ConfirmOptions) => Promise<boolean>;
  refreshState: (silent?: boolean, force?: boolean) => Promise<SystemState | null>;
  submitUnlock: (password: string) => Promise<boolean>;
  lockSession: () => void;
  runSites: (sites: string[]) => Promise<void>;
  toggleComplete: (siteName: string) => Promise<void>;
  removeSite: (siteName: string) => Promise<boolean>;
  removeCredential: (ref: string, label?: string) => Promise<boolean>;
  busyToggleSites: Set<string>;
  busyRunSites: Set<string>;
}

const AppContext = createContext<AppContextValue | null>(null);

export const AppProvider: React.FC<{ children: React.ReactNode }> = ({
  children,
}) => {
  const [state, setState] = useState<SystemState | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [apiOnline, setApiOnline] = useState(true);
  const [authLocked, setAuthLocked] = useState(false);
  const [authError, setAuthError] = useState("");
  const [unlockLoading, setUnlockLoading] = useState(false);
  const [activeView, setActiveViewState] = useState<ViewId>(parseHashView);
  const [pollTick, setPollTick] = useState(0);

  const [tasksStatusFilter, setTasksStatusFilter] =
    useState<TaskStatusFilter>("all");
  const [tasksNodeFilter, setTasksNodeFilter] = useState<string>("all");
  const [tasksSort, setTasksSort] = useState<TaskSortMode>("import_desc");

  const [siteDrawer, setSiteDrawer] = useState<SiteDrawerTarget | null>(null);
  const [evidenceDrawer, setEvidenceDrawer] =
    useState<EvidenceDrawerTarget | null>(null);
  const [commandOpen, setCommandOpen] = useState(false);

  const [toasts, setToasts] = useState<AppToast[]>([]);
  const toastCounterRef = useRef(0);

  const [confirmState, setConfirmState] = useState<{
    isOpen: boolean;
    options: ConfirmOptions;
  }>({
    isOpen: false,
    options: { title: "", description: "" },
  });
  const confirmResolverRef = useRef<((accepted: boolean) => void) | null>(null);

  const busyToggleRef = useRef<Set<string>>(new Set());
  const [busyToggleSites, setBusyToggleSites] = useState<Set<string>>(new Set());
  const busyRunRef = useRef<Set<string>>(new Set());
  const [busyRunSites, setBusyRunSites] = useState<Set<string>>(new Set());

  const pollTimerRef = useRef<number | null>(null);
  const inFlightPromiseRef = useRef<Promise<SystemState | null> | null>(null);
  const queuedForceRef = useRef<Promise<SystemState | null> | null>(null);
  const fetchSeqRef = useRef(0);
  const latestAppliedSeqRef = useRef(0);
  const sessionEpochRef = useRef(0);
  const consecutiveErrorsRef = useRef(0);
  const authLockedRef = useRef(authLocked);
  authLockedRef.current = authLocked;

  const pushToast = useCallback(
    (
      message: string,
      explicitType?: "success" | "error" | "warning" | "info",
    ) => {
      const type = inferToastType(message, explicitType);
      const id = `toast-${Date.now()}-${++toastCounterRef.current}`;
      const next: AppToast = {
        id,
        message,
        type,
        createdAt:
          typeof performance !== "undefined" ? performance.now() : Date.now(),
      };
      setToasts((prev) => [...prev.slice(-4), next]);
    },
    [],
  );

  const dismissToast = useCallback(
    (id: string | number, force = false) => {
      setToasts((prev) => {
        const target = prev.find((t) => t.id === id);
        if (!target) return prev;
        if (!force && (target.type === "success" || target.type === "error")) {
          const now =
            typeof performance !== "undefined" ? performance.now() : Date.now();
          if (now - target.createdAt < 800) {
            return prev;
          }
        }
        return prev.filter((t) => t.id !== id);
      });
    },
    [],
  );

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const enterAuthLock = useCallback(() => {
    sessionEpochRef.current += 1;
    authLockedRef.current = true;
    inFlightPromiseRef.current = null;
    queuedForceRef.current = null;
    clearPollTimer();
    setStoredPassword("");
    setClientCsrf("");
    setAuthLocked(true);
    setState(null);
    setSiteDrawer(null);
    setEvidenceDrawer(null);
    setCommandOpen(false);
    setConfirmState((prev) => ({ ...prev, isOpen: false }));
    if (confirmResolverRef.current) {
      const resolve = confirmResolverRef.current;
      confirmResolverRef.current = null;
      resolve(false);
    }
  }, [clearPollTimer]);

  const setActiveView = useCallback((view: ViewId) => {
    setActiveViewState(view);
    setEvidenceDrawer(null);
    setSiteDrawer(null);
    if (typeof window !== "undefined") {
      const desired = `#${view}`;
      if (window.location.hash !== desired) {
        window.history.replaceState(null, "", desired);
      }
    }
  }, []);

  const jumpToBalanceTasks = useCallback(() => {
    setTasksStatusFilter("balance");
    setTasksSort("balance_desc");
    setActiveView("tasks");
  }, [setActiveView]);

  const openSiteDrawer = useCallback(
    (siteName: string, initialTab: SiteDrawerTarget["initialTab"] = "config") => {
      setEvidenceDrawer(null);
      setSiteDrawer({ siteName, initialTab });
    },
    [],
  );

  const closeSiteDrawer = useCallback(() => {
    setSiteDrawer(null);
  }, []);

  const openEvidenceDrawer = useCallback((target: EvidenceDrawerTarget) => {
    setEvidenceDrawer(target);
  }, []);

  const closeEvidenceDrawer = useCallback(() => {
    setEvidenceDrawer(null);
  }, []);

  const showConfirm = useCallback((options: ConfirmOptions): Promise<boolean> => {
    if (confirmResolverRef.current) {
      confirmResolverRef.current(false);
      confirmResolverRef.current = null;
    }
    setConfirmState({ isOpen: true, options });
    return new Promise<boolean>((resolve) => {
      confirmResolverRef.current = resolve;
    });
  }, []);

  const handleConfirmDecision = useCallback((accepted: boolean) => {
    setConfirmState((prev) => ({ ...prev, isOpen: false }));
    if (confirmResolverRef.current) {
      const resolve = confirmResolverRef.current;
      confirmResolverRef.current = null;
      resolve(accepted);
    }
  }, []);

  const refreshState = useCallback(
    async (silent = false, force = false): Promise<SystemState | null> => {
      if (authLockedRef.current) {
        return null;
      }
      if (inFlightPromiseRef.current) {
        if (!force) {
          return await inFlightPromiseRef.current;
        }
        if (queuedForceRef.current) {
          return await queuedForceRef.current;
        }
        const queuedEpoch = sessionEpochRef.current;
        const followUp = inFlightPromiseRef.current.finally(() => {
          queuedForceRef.current = null;
        }).then(() => {
          if (authLockedRef.current || queuedEpoch !== sessionEpochRef.current) {
            return null;
          }
          return refreshState(silent, false);
        });
        queuedForceRef.current = followUp;
        return await followUp;
      }

      const seq = ++fetchSeqRef.current;
      const epoch = sessionEpochRef.current;
      if (!silent) setRefreshing(true);

      let exec: Promise<SystemState | null> | null = null;
      exec = (async (): Promise<SystemState | null> => {
        try {
          const data = await fetchState();
          if (epoch !== sessionEpochRef.current || authLockedRef.current) {
            return null;
          }
          if (seq >= latestAppliedSeqRef.current) {
            latestAppliedSeqRef.current = seq;
            consecutiveErrorsRef.current = 0;
            setState(data);
            setApiOnline(true);
            setAuthLocked(false);
            setAuthError("");
          }
          return data;
        } catch (err) {
          if (epoch !== sessionEpochRef.current) {
            return null;
          }
          if (err instanceof ApiError && err.status === 401) {
            enterAuthLock();
            return null;
          }
          consecutiveErrorsRef.current += 1;
          setApiOnline(false);
          return null;
        } finally {
          if (inFlightPromiseRef.current === exec) {
            inFlightPromiseRef.current = null;
          }
          if (epoch === sessionEpochRef.current) {
            setLoading(false);
            setRefreshing(false);
            if (!authLockedRef.current) {
              setPollTick((n) => n + 1);
            }
          }
        }
      })();

      inFlightPromiseRef.current = exec;
      return await exec;
    },
    [enterAuthLock],
  );

  const schedulePoll = useCallback(
    (delayMs: number) => {
      clearPollTimer();
      if (
        authLockedRef.current ||
        (typeof document !== "undefined" && document.hidden)
      ) {
        return;
      }
      pollTimerRef.current = window.setTimeout(() => {
        void refreshState(true);
      }, delayMs);
    },
    [clearPollTimer, refreshState],
  );

  useEffect(() => {
    registerAuthHandlers({
      onAuthLocked: () => {
        enterAuthLock();
      },
      onRefreshCsrf: async () => {
        const epoch = sessionEpochRef.current;
        const fresh = await fetchState();
        if (epoch === sessionEpochRef.current && !authLockedRef.current && fresh?.csrf) {
          setClientCsrf(fresh.csrf);
          setState(fresh);
          return fresh.csrf;
        }
        return "";
      },
    });
  }, [enterAuthLock]);

  // Initial load & global window listeners
  useEffect(() => {
    void refreshState(false, true);

    const onHashChange = () => {
      const next = parseHashView();
      setActiveViewState((curr) => (curr !== next ? next : curr));
    };
    const onVisibility = () => {
      if (document.hidden) {
        clearPollTimer();
      } else if (!authLockedRef.current) {
        void refreshState(true, true);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (authLockedRef.current) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCommandOpen((open) => !open);
      }
    };

    window.addEventListener("hashchange", onHashChange);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("keydown", onKeyDown);

    return () => {
      clearPollTimer();
      window.removeEventListener("hashchange", onHashChange);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [clearPollTimer, refreshState]);

  // Adaptive polling re-armed on every completed cycle via pollTick
  useEffect(() => {
    if (authLocked || (typeof document !== "undefined" && document.hidden)) {
      clearPollTimer();
      return;
    }
    const hasActiveJobs = Boolean(
      state?.jobs?.some((j) => j.status === "queued" || j.status === "running"),
    );
    const delay =
      consecutiveErrorsRef.current > 0
        ? Math.min(30000, 10000 * consecutiveErrorsRef.current)
        : hasActiveJobs
          ? 4000
          : 12000;
    schedulePoll(delay);
  }, [state, authLocked, apiOnline, pollTick, clearPollTimer, schedulePoll]);

  const submitUnlock = useCallback(
    async (password: string): Promise<boolean> => {
      const clean = password.trim();
      if (!clean) {
        setAuthError("请输入控制台访问密码");
        return false;
      }
      setUnlockLoading(true);
      setAuthError("");
      try {
        const data = await unlockWithPassword(clean);
        sessionEpochRef.current += 1;
        inFlightPromiseRef.current = null;
        queuedForceRef.current = null;
        latestAppliedSeqRef.current = ++fetchSeqRef.current;
        consecutiveErrorsRef.current = 0;
        authLockedRef.current = false;
        setState(data);
        setAuthLocked(false);
        setApiOnline(true);
        setAuthError("");
        setPollTick((n) => n + 1);
        pushToast("控制台已解锁", "success");
        return true;
      } catch (err) {
        if (err instanceof ApiError && err.status === 429) {
          setAuthError("尝试次数过多，请稍后再试");
        } else if (err instanceof ApiError && err.status === 401) {
          setAuthError("访问密码错误");
        } else {
          setAuthError("无法连接后端 API，请确认 8765 端口已启动");
        }
        return false;
      } finally {
        setUnlockLoading(false);
      }
    },
    [pushToast],
  );

  const lockSession = useCallback(() => {
    enterAuthLock();
    pushToast("已锁定控制台会话", "info");
  }, [enterAuthLock, pushToast]);

  const runSites = useCallback(
    async (sites: string[]) => {
      const keys = sites.length ? sites : ["__all__"];
      if (keys.some((k) => busyRunRef.current.has(k))) return;

      keys.forEach((k) => busyRunRef.current.add(k));
      setBusyRunSites(new Set(busyRunRef.current));
      try {
        const data = await triggerRun(sites);
        if (data.mode === "remote") {
          const jobs = Array.isArray(data.jobs)
            ? data.jobs
            : data.job_id != null
              ? [{ job_id: data.job_id, node: data.node || "mac" }]
              : [];
          if (!jobs.length) {
            pushToast("当前没有可调度的待办站点", "info");
          } else {
            const summary = jobs.map((j) => `#${j.job_id}→${j.node}`).join("、");
            pushToast(`作业 ${summary} 已直推对应节点执行...`, "success");
          }
        } else {
          pushToast(`作业 #${data.job_id ?? "-"} 已入队执行...`, "success");
        }
        schedulePoll(500);
      } catch (err) {
        pushToast(
          `触发失败：${err instanceof Error ? err.message : "未知错误"}`,
          "error",
        );
      } finally {
        keys.forEach((k) => busyRunRef.current.delete(k));
        setBusyRunSites(new Set(busyRunRef.current));
      }
    },
    [pushToast, schedulePoll],
  );

  const toggleComplete = useCallback(
    async (siteName: string) => {
      if (busyToggleRef.current.has(siteName)) return;
      busyToggleRef.current.add(siteName);
      setBusyToggleSites(new Set(busyToggleRef.current));

      const day = state?.day || getTodayString();
      const target = state?.tasks.find((t) => t.name === siteName);
      const wasDone = target ? isDoneTask(target) : false;
      pushToast(`正在确认并提交「${siteName}」打卡状态...`, "info");
      try {
        const res = await toggleTaskComplete(siteName, day);
        if (res.ok) {
          const reverted =
            res.status === "pending" ||
            res.action === "revert" ||
            (wasDone && res.status !== "done");
          pushToast(
            reverted
              ? `站点「${siteName}」已取消打卡，恢复为未打卡状态。`
              : `站点「${siteName}」已成功标记为完成！`,
            reverted ? "info" : "success",
          );
          if (res.propagated === false) {
            pushToast(
              `看板已记录，但同步到执行节点失败——下次 DB 同步可能回退，请联系维护者。`,
              "error",
            );
          }
          await refreshState(true, true);
        }
      } catch (err) {
        pushToast(
          `标记完成失败: ${err instanceof Error ? err.message : "未知错误"}`,
          "error",
        );
      } finally {
        busyToggleRef.current.delete(siteName);
        setBusyToggleSites(new Set(busyToggleRef.current));
      }
    },
    [pushToast, refreshState, state?.day, state?.tasks],
  );

  const removeSite = useCallback(
    async (siteName: string): Promise<boolean> => {
      const accepted = await showConfirm({
        title: "删除站点确认",
        description: `确定彻底删除站点「${siteName}」吗？此操作将清理今日待办任务、Keychain 凭据及健康记录，不可撤销。`,
        confirmText: "确认删除",
        cancelText: "取消",
        tone: "danger",
      });
      if (!accepted) return false;
      try {
        const res = await deleteSite(siteName);
        if (res.propagated === false) {
          pushToast(
            `看板已删除，但同步到执行节点失败——下次 DB 同步可能复活该站点，请联系维护者。`,
            "error",
          );
        }
        pushToast(`站点「${siteName}」已成功删除`, "success");
        setSiteDrawer(null);
        await refreshState(true, true);
        return true;
      } catch (err) {
        pushToast(
          `删除站点失败: ${err instanceof Error ? err.message : "未知错误"}`,
          "error",
        );
        return false;
      }
    },
    [pushToast, refreshState, showConfirm],
  );

  const removeCredential = useCallback(
    async (ref: string, label?: string): Promise<boolean> => {
      const accepted = await showConfirm({
        title: "删除凭据确认",
        description: `确认删除${label ? `「${label}」的` : "该"} Keychain 凭据（${ref}）？删除后自动签到将无法读取该密钥。`,
        confirmText: "确认删除",
        cancelText: "取消",
        tone: "danger",
      });
      if (!accepted) return false;
      try {
        const res = await deleteCredential(ref);
        await refreshState(true, true);
        if (res.queued && res.mode === "remote") {
          pushToast(
            `已发布凭据删除指令至节点 ${res.node || "mac"}（作业 #${res.job_id}）...`,
            "info",
          );
          const settled = await trackDispatchJob(
            res.job_id,
            () => refreshState(true, true),
            20000,
          );
          if (settled?.status === "done") {
            pushToast("凭据已从节点 Keychain 删除", "success");
          } else if (settled) {
            pushToast(
              `节点删除凭据失败（作业 #${res.job_id}）：${settled.message || settled.status}`,
              "error",
            );
          } else {
            pushToast(`作业 #${res.job_id} 仍在节点执行，请稍后刷新队列确认`, "warning");
          }
        } else {
          pushToast("凭据已安全删除", "success");
        }
        return true;
      } catch (err) {
        pushToast(
          `删除凭据失败: ${err instanceof Error ? err.message : "未知错误"}`,
          "error",
        );
        return false;
      }
    },
    [pushToast, refreshState, showConfirm],
  );

  const stats = useMemo(
    () => computeTaskStats(state?.tasks || [], state?.dispatch),
    [state?.tasks, state?.dispatch],
  );

  const isSessionLocked = useCallback(() => authLockedRef.current, []);

  const value = useMemo<AppContextValue>(
    () => ({
      state,
      stats,
      loading,
      refreshing,
      apiOnline,
      authLocked,
      authError,
      unlockLoading,
      activeView,
      setActiveView,
      tasksStatusFilter,
      setTasksStatusFilter,
      tasksNodeFilter,
      setTasksNodeFilter,
      tasksSort,
      setTasksSort,
      jumpToBalanceTasks,
      siteDrawer,
      openSiteDrawer,
      closeSiteDrawer,
      evidenceDrawer,
      openEvidenceDrawer,
      closeEvidenceDrawer,
      commandOpen,
      setCommandOpen,
      confirmOpen: confirmState.isOpen,
      isSessionLocked,
      toasts,
      pushToast,
      dismissToast,
      showConfirm,
      refreshState,
      submitUnlock,
      lockSession,
      runSites,
      toggleComplete,
      removeSite,
      removeCredential,
      busyToggleSites,
      busyRunSites,
    }),
    [
      state,
      stats,
      loading,
      refreshing,
      apiOnline,
      authLocked,
      authError,
      unlockLoading,
      activeView,
      setActiveView,
      tasksStatusFilter,
      tasksNodeFilter,
      tasksSort,
      jumpToBalanceTasks,
      siteDrawer,
      openSiteDrawer,
      closeSiteDrawer,
      evidenceDrawer,
      openEvidenceDrawer,
      closeEvidenceDrawer,
      commandOpen,
      confirmState.isOpen,
      isSessionLocked,
      toasts,
      pushToast,
      dismissToast,
      showConfirm,
      refreshState,
      submitUnlock,
      lockSession,
      runSites,
      toggleComplete,
      removeSite,
      removeCredential,
      busyToggleSites,
      busyRunSites,
    ],
  );

  return (
    <AppContext.Provider value={value}>
      {children}
      <ConfirmDialog
        isOpen={confirmState.isOpen}
        title={confirmState.options.title}
        description={confirmState.options.description}
        confirmText={confirmState.options.confirmText || "确认"}
        cancelText={confirmState.options.cancelText || "取消"}
        tone={confirmState.options.tone || "danger"}
        onConfirm={() => handleConfirmDecision(true)}
        onCancel={() => handleConfirmDecision(false)}
      />
    </AppContext.Provider>
  );
};

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) {
    throw new Error("useApp must be used inside AppProvider");
  }
  return ctx;
}
