import React from "react";
import { AppShell } from "./components/AppShell";
import { AppToasts } from "./components/AppToasts";
import { AuthGate } from "./components/AuthGate";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { EvidenceDrawer } from "./components/EvidenceDrawer";
import { GlobalCommandPalette } from "./components/GlobalCommandPalette";
import { SiteDetailDrawer } from "./components/SiteDetailDrawer";
import { UiIcon } from "./components/ui/UiIcon";
import { AppProvider, useApp } from "./context/AppContext";
import { BatchConfigView } from "./views/BatchConfigView";
import { CredentialsView } from "./views/CredentialsView";
import { HealthView } from "./views/HealthView";
import { HistoryView } from "./views/HistoryView";
import { ManualView } from "./views/ManualView";
import { OverviewView } from "./views/OverviewView";
import { QueueView } from "./views/QueueView";
import { SiteManageView } from "./views/SiteManageView";
import { TasksView } from "./views/TasksView";

const MainContent: React.FC = () => {
  const { authLocked, loading, state, activeView } = useApp();

  if (authLocked) {
    return (
      <>
        <AuthGate />
        <AppToasts />
      </>
    );
  }

  if (loading && !state) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-zinc-50 text-sm text-zinc-500 dark:bg-zinc-950 dark:text-zinc-400">
        <div className="flex items-center gap-2.5">
          <UiIcon name="loader" size={18} className="animate-spin text-indigo-500" />
          <span>正在加载 Daily Check-in 控制台...</span>
        </div>
      </div>
    );
  }

  return (
    <>
      <AppShell>
        {activeView === "overview" ? <OverviewView /> : null}
        {activeView === "tasks" ? <TasksView /> : null}
        {activeView === "manual" ? <ManualView /> : null}
        {activeView === "history" ? <HistoryView /> : null}
        {activeView === "queue" ? <QueueView /> : null}
        {activeView === "health" ? <HealthView /> : null}
        {activeView === "site-manage" ? <SiteManageView /> : null}
        {activeView === "credentials" ? <CredentialsView /> : null}
        {activeView === "batch-config" ? <BatchConfigView /> : null}
      </AppShell>

      <SiteDetailDrawer />
      <EvidenceDrawer />
      <GlobalCommandPalette />
      <AppToasts />
    </>
  );
};

export const App: React.FC = () => (
  <ErrorBoundary>
    <AppProvider>
      <MainContent />
    </AppProvider>
  </ErrorBoundary>
);

export default App;
